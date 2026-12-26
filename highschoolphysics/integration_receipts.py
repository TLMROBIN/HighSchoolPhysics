"""Versioned visibility evidence. Never update scores, answers or submission dates."""

import json
from datetime import datetime, timezone, timedelta

from . import learning
from .integration_identity import resolve, user_key
from .integration_protocol import require, validate, jcs
from .question_content import snapshot_content

SOURCES = {
    "trial": ("student_bank_trials", "from student_bank_trials a join student_bank_trials t on t.id=a.id"),
    "personal_redo": (
        "student_personal_redos",
        """from student_personal_redos a
    join student_personal_wrongs p on p.id=a.wrong_id and a.student_id=p.student_id
    join student_bank_trials t on t.id=p.trial_id and t.student_id=p.student_id""",
    ),
    "exam_redo": (
        "redo_attempts",
        """from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id
    and a.student_id=w.student_id join student_responses r on r.id=w.response_id
    join question_version_snapshots t on t.id=r.snapshot_id""",
    ),
}


def evidence(c, kind, where, params):
    extra = "t.id snapshot_id" if kind == "exam_redo" else "t.revision_id,t.child_key"
    for r in c.execute(
        f"""select a.id,a.student_id,a.submitted_at,t.question_id,t.question_version,{extra},
            u.school_id,b.purpose {SOURCES[kind][1]} join users u on u.id=a.student_id
            join integration_base_purpose b on b.kind=? and b.record_id=a.id where {where}""",
        (kind, *params),
    ):
        if kind == "exam_redo":
            binding = snapshot_content(c, r["snapshot_id"], r["school_id"]) or {}
            rev, child = binding.get("revision_id"), binding.get("child_key", "")
        else:
            rev, child = r["revision_id"], r["child_key"]
        yield dict(r), ("rev:" + rev if rev else "q:" + str(r["question_version"])), child


def effective(c, kind, row, version, child):
    purpose = row["purpose"]
    if purpose == "verify":
        dt = learning.instant(row["submitted_at"])
        stamp = int((dt - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1))
        uid = user_key({"school_id": row["school_id"], "id": row["student_id"]})
        day = str(dt.astimezone(learning.TZ).date())
        if c.execute(
            """select 1 from integration_shown where user_key=? and question_id=? and version=?
               and child_key=? and day=? and json_extract(receipt_json,'$.latest_ms')<? limit 1""",
            (uid, row["question_id"], version, child, day, stamp),
        ).fetchone():
            purpose = "learn"
    c.execute("update " + SOURCES[kind][0] + " set purpose=? where id=?", (purpose, row["id"]))
    return purpose


def record(c, kind, rid, purpose):
    c.execute("insert into integration_base_purpose values(?,?,?)", (kind, rid, purpose))
    return effective(c, kind, *next(evidence(c, kind, "a.id=?", (rid,))))


def receive(c, p):
    validate("Receipt", p)
    user = resolve(c, p["identity"])
    uid = user_key(user)
    event = p["event_id"]
    row = c.execute("select * from integration_shown where event_id=?", (event,)).fetchone()
    if row:
        previous = json.loads(row["receipt_json"])
        require(
            row["user_key"] == uid
            and all(
                previous[k] == p[k] for k in ("identity", "question_id", "version", "child_key", "hint_id")
            ),
            "idempotency_conflict",
        )
        if row["revision"] >= p["revision"]:
            require(row["revision"] != p["revision"] or row["receipt_json"] == jcs(p), "idempotency_conflict")
            return dict(event_id=event, revision=row["revision"], applied=False)
    if p["latest_ms"] is not None:
        require(p["earliest_ms"] <= p["latest_ms"] <= p["received_ms"])
        if p["day"]:
            for bound in ("earliest_ms", "latest_ms"):
                require(
                    p[bound] < 253402214400000
                    and str(datetime.fromtimestamp(p[bound] // 1000, learning.TZ).date()) == p["day"]
                )
    c.execute(
        """insert into integration_shown(event_id,revision,user_key,hint_id,question_id,version,child_key,
        day,receipt_json,received_ms) values(?,?,?,?,?,?,?,?,?,?) on conflict(event_id) do update set
        revision=excluded.revision,day=excluded.day,receipt_json=excluded.receipt_json,received_ms=excluded.received_ms""",
        (
            event,
            p["revision"],
            uid,
            p["hint_id"],
            p["question_id"],
            p["version"],
            p["child_key"],
            p["day"],
            jcs(p),
            p["received_ms"],
        ),
    )
    for kind in SOURCES:
        for record_row, v, child in evidence(
            c, kind, "a.student_id=? and t.question_id=?", (user["id"], p["question_id"])
        ):
            if (v, child) == (p["version"], p["child_key"]):
                effective(c, kind, record_row, v, child)
    # Progress is derived on read. daily.plan re-fills uncompleted slots on the next visit.
    return dict(event_id=event, revision=p["revision"], applied=True)
