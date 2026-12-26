"""Public index and private, owner-checked handoff projections."""

import base64
import io
import json
import re
import unicodedata
from collections import OrderedDict
from copy import deepcopy
from functools import lru_cache
from threading import Lock

from PIL import Image

from . import self_practice as sp, student_learning as sl, question_difficulty
from .integration_protocol import Error, require, validate, jcs, sha, env
from .question_content import snapshot_content


def text(s):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s))


def safe(s):
    require(
        not re.search(r"<[!/?a-zA-Z][^>]*>|(?:https?:|javascript:|data:|//)|\]\((?!asset:)", s, re.I),
        "resource_withdrawn",
    )
    return s


def _tokens():
    for m in sp.MANIFEST:
        for name in [m["name"], *m["aliases"]]:
            token = re.sub(r"^(?:第[一二三四五六七八九十\d]+章|\d+[.．、]?)", "", text(name))
            if token in ("实验", "问题", "物理") or not 2 <= len(token) <= 48:
                continue
            yield m["stable_code"], token


_TOKENS = tuple(_tokens())
_BODY_TERM = re.compile("|".join(re.escape(token) for _, token in _TOKENS))


@lru_cache(maxsize=256)
def _code_terms(codes):
    return tuple(dict.fromkeys(token for code, token in _TOKENS if code in codes))[:12]


def terms(codes, body):
    body = text(body)
    if not _BODY_TERM.search(body):
        return list(_code_terms(tuple(codes)))
    return list(dict.fromkeys(token for code, token in _TOKENS if code in codes or token in body))[:12]


def preview(stem, child=""):
    def line(s):
        s = re.sub(r"!\[[^\]]*\]\(asset:[^)]*\)", "[含图]", s)
        return re.sub(r"[\s\x00-\x1f\x7f-\x9f]+", " ", s).strip()

    common = line(stem)
    if not child:
        return common[:1200].rstrip()
    # Reserve room for the requested child even with a long common stem.
    return (common[:600].rstrip() + " " + line(child)[:600]).strip()[:1200].rstrip()


def projection(q, codes):
    doc, u = sp.fields(q)
    stem = safe(doc["stem_md"])
    child = safe(u["stem_md"]) if q["child_key"] else ""
    require(
        not re.search(r"【(?:答案|解析)】|(?:参考答案|正确答案|故选|答案[:：])", stem + child),
        "resource_withdrawn",
    )
    card = validate(
        "QCard",
        dict(
            question_id=q["question_id"],
            version=sp.version(q),
            group_id=q["group_id"],
            child_key=q["child_key"],
            child_label=u.get("label", "") if child else "",
            preview=preview(stem, child),
            codes=codes[:3],
            band=q["band"],
            question_type=q["question_type"],
        ),
    )
    names = [m["name"] for m in sp.MANIFEST if m["stable_code"] in codes[:3]]
    return dict(
        card=card, index_text="\n".join([stem, child, *names])[:24000], terms=terms(codes, stem + child)
    )


_projections = OrderedDict()
_projection_lock = Lock()


def _project(scope, q, codes, stamps):
    # Only public projections are retained. Eligibility and asset hashes are always checked first.
    key = scope, sha(jcs(q)), tuple(stamps)
    with _projection_lock:
        item = _projections.get(key)
        if item is not None:
            _projections.move_to_end(key)
            return deepcopy(item)
    item = projection(q, codes)
    with _projection_lock:
        _projections[key] = deepcopy(item)
        if len(_projections) > 512:
            _projections.popitem(last=False)
    return item


def _ranked_ids(c, school, ids, codes, stats, query, fallback):
    """Rank by the same stems and live bands as projection, before reading any image bytes."""
    keywords = set(query["terms"])
    rows = c.execute(
        """select q.id,q.difficulty,q.stem,b.child_key,case when ? then r.document_json end document_json,
                  exists(select 1 from exam_assets where question_id=q.id and school_id=q.school_id) has_assets
           from questions q left join question_content_bindings b on b.question_id=q.id
           left join question_content_groups g on g.id=b.group_id and g.school_id=q.school_id
           left join question_content_revisions r on r.id=g.current_revision_id and r.group_id=g.id
           where q.school_id=? and q.review_status='confirmed' and q.id in (select value from json_each(?))""",
        (bool(keywords), school, jcs(ids)),
    )
    scores = []
    for row in rows:
        qid = row["id"]
        hits = 0
        if keywords:
            try:
                if row["child_key"] is None:
                    body = sp.native_stem(c, school, qid, row["stem"]) if row["has_assets"] else row["stem"]
                else:
                    doc, unit = sp.fields(row)
                    body = doc["stem_md"] + (unit["stem_md"] if row["child_key"] else "")
                hits = len(keywords.intersection(terms(codes[qid], body)))
            except (Error, KeyError, AttributeError, TypeError, ValueError):
                continue
        if not fallback or hits:
            band = sp.band(stats[qid], row["difficulty"])[0]
            scores.append((codes[qid][0] != query["codes"][0], -hits, sp.ORDER.index(band), qid))
    return [score[-1] for score in sorted(scores)]


def catalogue(repo, school, allowed, ids=None, *, wanted=None, query=None, fallback=False):
    c = repo.conn
    if wanted is not None:
        if not wanted:
            return
        nodes = [allowed[k]["id"] for k in wanted]
        ids = [row[0] for row in c.execute(
            """select distinct question_id from question_tags
               where school_id=? and tag_type='knowledge' and enabled=1 and trim(confirmed_by)!=''
               and tag_id in (select value from json_each(?)) order by question_id""",
            (school, jcs(nodes)),
        )]
    stamps = {}
    codes = sp.tags(c, school, allowed, ids, stamps=stamps)
    # A fourth tag can contribute terms, but cannot match the three-code public card.
    if wanted is not None:
        codes = {qid: keys for qid, keys in codes.items() if not wanted.isdisjoint(keys[:3])}
    if not codes:
        return
    scope, protected, _, _ = sp.protected_versions(c, school)
    seal = sp.StudentSeal(c, school)
    ids = [qid for qid in codes if qid not in protected]
    stats = question_difficulty.statistics(c, ids)
    if query:
        ids = _ranked_ids(c, school, ids, codes, stats, query, fallback)
    for qid in ids:
        q = sp.eligible_question(repo, school, qid, stat=stats[qid], seal=seal, stamps=stamps[qid])
        if q:
            try:
                yield _project(scope, q, codes[qid], stamps[qid])
            except Error:
                continue


def _read_current(c, read):
    if c.in_transaction:
        return read()
    # Discard a read snapshot if a concurrent writer could have withdrawn a result.
    for _ in range(3):
        with c:
            c.execute("begin")
            version = c.execute("pragma data_version").fetchone()[0]
            result = read()
        if c.execute("pragma data_version").fetchone()[0] == version:
            return result
    raise Error("unavailable")


def search(repo, p, peer):
    return _read_current(repo.conn, lambda: _search(repo, p, peer))


def _first_three(cards):
    out = {}
    for card in cards:
        key = ("g", card["group_id"]) if card["group_id"] else ("q", card["question_id"])
        out.setdefault(key, card)
        if len(out) == 3:
            break
    return list(out.values())


def _search(repo, p, peer):
    school = p["school_id"]
    allowed = sp.nodes(repo.conn, school)
    require(set(p["codes"]) <= allowed.keys(), "subject_denied")
    candidates = p["candidates"]
    require(bool(candidates) == (peer == "studyagent"), "service_denied")
    if candidates:
        ids = [a["resource_id"] for a in candidates]
        for a in candidates:
            validate("QVersion", a["version"])
        cards = {d["card"]["question_id"]: d["card"] for d in catalogue(repo, school, allowed, ids)}
        ranked = _first_three(
            cards[a["resource_id"]]
            for a in candidates
            if a["resource_id"] in cards and cards[a["resource_id"]]["version"] == a["version"]
        )
    else:
        def parents(codes):
            return {
                allowed[k]["parent_id"] if allowed[k]["level"] == 3 else allowed[k]["id"]
                for k in codes
                if allowed[k]["level"] >= 2
            }

        def matches(wanted, fallback=False):
            items = catalogue(repo, school, allowed, wanted=wanted, query=p, fallback=fallback)
            return _first_three(item["card"] for item in items)

        ranked = matches({k for k in p["codes"] if allowed[k]["level"] == 3})
        if not ranked and p["terms"]:
            chapters = parents(p["codes"])
            ranked = matches({k for k in allowed if chapters & parents([k])}, fallback=True)
    return dict(questions=ranked)


def _feed_changes(repo, school):
    """Project and serialize candidate changes under the reader's snapshot."""
    c = repo.conn
    last = {
        r[0]: json.loads(r[1])
        for r in c.execute(
            """select f.resource_id,f.change_json from integration_feed f join (
                 select school_id,resource_id,max(seq) as seq from integration_feed
                 where school_id=? group by school_id,resource_id
               ) latest using (school_id,resource_id,seq) order by f.seq""",
            (school,),
        )
    }
    head = max((x["seq"] for x in last.values()), default=0)
    changes = []

    def emit(qid, v, payload=None):
        seq = head + len(changes) + 1
        data = payload or dict(card=None, terms=[], index_text="")
        change = dict(seq=seq, op="upsert" if payload else "delete", resource_id=qid, version=v, **data)
        changes.append((school, seq, qid, jcs(validate("Change", change))))

    for item in catalogue(repo, school, sp.nodes(c, school)):
        qid = item["card"]["question_id"]
        old = last.pop(qid, None)
        v = item["card"]["version"]
        if old and old["card"] and old["version"] != v:
            emit(qid, old["version"])
        if not old or any(old[k] != item[k] for k in item):
            emit(qid, v, item)
    for qid, old in last.items():
        if old["card"]:
            emit(qid, old["version"])
    return head, changes


def scan(repo, school):
    """Append only from a current snapshot. Never project or read files as a writer."""
    c = repo.conn
    if c.in_transaction:
        raise RuntimeError("Feed scan needs its own read and write transactions")
    for _ in range(3):
        with c:
            c.execute("begin")
            version = c.execute("pragma data_version").fetchone()[0]
            head, changes = _feed_changes(repo, school)
        if not changes:
            return
        with c:
            c.execute("begin immediate")
            # On this same connection data_version covers other writers,
            # including tag, publication and asset changes without a new q:V.
            if c.execute("pragma data_version").fetchone()[0] != version:
                continue
            latest = c.execute(
                "select coalesce(max(seq),0) from integration_feed where school_id=?", (school,)
            ).fetchone()[0]
            if latest != head:
                continue
            c.executemany("insert into integration_feed values(?,?,?,?)", changes)
            return
    raise Error("unavailable")


def feed(repo, p):
    return _read_current(repo.conn, lambda: _feed_page(repo, p))


def _feed_page(repo, p):
    c = repo.conn
    school = p["school_id"]
    limit = p.get("limit", 100)
    changes = [json.loads(row[0]) for row in c.execute(
        """select change_json from integration_feed where school_id=? and seq>?
                                  order by seq limit ?""",
        (school, p["after"], limit + 1),
    )]
    ids = list({item["resource_id"] for item in changes[:limit] if item["card"]})
    current = {item["card"]["question_id"]: item
               for item in catalogue(repo, school, sp.nodes(c, school), ids)} if ids else {}
    items = []
    more = False
    size = 128
    for item in changes:
        if len(items) >= limit:
            more = True
            break
        if item["card"]:
            live = current.get(item["resource_id"])
            if not live or live["card"]["version"] != item["version"]:
                item.update(op="delete", card=None, terms=[], index_text="")
            else:
                # The event and cursor stay on disk; the response uses only the live projection.
                item.update(live)
        size += len(jcs(item).encode()) + 1
        if size > 4 * 1024**2:
            more = True
            break
        items.append(item)
    return dict(items=items, next_after=items[-1]["seq"] if items else p["after"], has_more=more)


def exam(c, w):
    s = w["snapshot"]
    content = snapshot_content(c, s["id"], w["school_id"])
    if content:
        require(content["review_state"] == "verified", "resource_withdrawn")
        doc = content["document"]
        child = content["child_key"]
        rev = content["revision_id"]
    else:
        rule = json.loads(s["grading_rule_json"])
        options = json.loads(s["options_json"])
        answer = json.loads(s["answer_json"])
        if isinstance(answer, dict):
            answer = answer.get("answer", "")
        doc = dict(
            kind=rule["type"],
            stem_md=s["stem"],
            options=[dict(key=k, markdown=v) for k, v in options.items()],
            answer_md="" if answer is None else str(answer),
            analysis_md="",
        )
        rev, child = None, ""
    t = dict(
        question_id=w["question_id"],
        revision_id=rev,
        child_key=child,
        document_json=jcs(doc),
        question_type=sp.unit(doc, child)["kind"],
        question_version=s["question_version"],
    )
    r = c.execute(
        """select * from student_responses where id=? and student_id=? and snapshot_id=?
        and question_id=? and review_status in ('not_required','resolved','confirmed','reviewed')""",
        (w["response_id"], w["student_id"], s["id"], w["question_id"]),
    ).fetchone()
    from .response_workflow import UNREADABLE_ANSWER

    attempt = None
    if r and (r["final_answer"] or "").strip() == UNREADABLE_ANSWER:
        return t, None
    if r and r["outcome"] == "blank" and r["final_answer"] == "":
        attempt = dict(answer="", status="blank")
    elif r and r["outcome"] in ("wrong", "correct") and (r["final_answer"] or "").strip():
        if t["question_type"] in sl.CHOICE:
            valid = {o["key"] for o in sp.unit(doc, child).get("options", ())}
            answer = re.sub(r"[,，、\s]", "", r["final_answer"])
            if (
                not answer
                or not set(answer) <= valid
                or len(set(answer)) != len(answer)
                or (t["question_type"] == "single_choice" and len(answer) != 1)
            ):
                return t, None
        attempt = dict(answer=r["final_answer"], status=r["outcome"])
    return t, attempt


def source(repo, user, ref):
    validate("HRef", ref)
    c, school = repo.conn, user["school_id"]
    qid = ref["question_id"]
    attempt = None
    if ref["kind"] == "bank":
        t = sp.current(repo, school, qid)
    else:
        wid = ref.get("wrong_id")
        if wid:
            wrong = next(
                (
                    w
                    for w in sl.wrongs(repo, user, include_mastered=True, include_difficulty=False)
                    if w["id"] == wid and w["question_id"] == qid
                ),
                None,
            )
            require(wrong, "not_found")
        if wid and not wrong["personal"]:
            t, attempt = exam(c, wrong)
        else:
            tid = wrong["trial_id"] if wid else ref["trial_id"]
            row = c.execute(
                "select * from student_bank_trials where id=? and student_id=? and school_id=? and question_id=?",
                (tid, user["id"], school, qid),
            ).fetchone()
            require(row and row["skipped_at_ms"] is None, "not_found")
            t = dict(row)
            if t["source"] in sp.NEW:
                sp.trial(c, user, tid)
            if t["outcome"] in ("correct", "wrong", "blank"):
                status = t["outcome"]
                if t["question_type"] not in sl.CHOICE:
                    status = "self_wrong" if status == "wrong" else "self_mastered"
                attempt = dict(answer=t["answer"] or ("" if status == "blank" else None), status=status)
    require(not sp.blocked(c, qid, school, t["revision_id"], t["question_version"], frozen=t), "resource_withdrawn")
    require(
        c.execute(
            "select 1 from questions where school_id=? and id=? and review_status='confirmed'", (school, qid)
        ).fetchone(),
        "resource_withdrawn",
    )
    group = c.execute(
        """select r.group_id from question_content_revisions r
            join question_content_groups g on g.id=r.group_id and g.school_id=?
            where r.id=? and r.review_state='verified'""",
        (school, t["revision_id"]),
    ).fetchone()
    require(not t["revision_id"] or group, "resource_withdrawn")
    t["group_id"] = group[0] if t["child_key"] else None
    t["attempt"] = attempt
    allowed = sp.nodes(c, school)
    codes = sp.tags(c, school, allowed, [qid]).get(qid, [])
    if ref["kind"] != "bank":
        frozen = json.loads(t.get("tags_json") or wrong["snapshot"]["tag_snapshot_json"])
        ids = {r.get("tag_id") for r in frozen if r.get("tag_type") == "knowledge"}
        codes = [k for k in codes if allowed[k]["id"] in ids]
    t["codes"] = codes[:3]
    return t


def image(aid, mime, raw):
    require(len(raw) <= 2 * 1024**2, "too_large")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            require(
                im.format in ("PNG", "JPEG", "WEBP")
                and Image.MIME.get(im.format) == mime
                and max(im.size) <= 4096
                and not getattr(im, "is_animated", False),
                "resource_withdrawn",
            )
            output = io.BytesIO()
            clean = im.convert("RGBA" if im.format != "JPEG" else "RGB")
            clean.info.clear()
            clean.save(output, format=im.format)
            data = output.getvalue()
    except (ValueError, OSError, Image.DecompressionBombError):
        raise Error("resource_withdrawn") from None
    require(len(data) <= 2 * 1024**2, "too_large")
    return dict(asset_id=aid, mime=mime, sha256=sha(data), data_b64=base64.b64encode(data).decode()), len(
        data
    )


def context(c, school, t):
    doc, u = sp.fields(t)
    images = []
    total = 0
    for args in sp.assets(c, school, t):
        item, size = image(*args)
        total += size
        require(total <= 5 * 1024**2 and len(images) < 12, "too_large")
        images.append(item)
    options = u.get("options", [])
    for o in options:
        safe(o["markdown"])
    private = {k: safe(u.get(k) or "") for k in ("answer_md", "analysis_md", "rubric_md")}
    return validate(
        "QuestionContext",
        dict(
            kind="question",
            question_id=t["question_id"],
            version=sp.version(t),
            group_id=t["group_id"],
            child_key=t["child_key"],
            codes=t["codes"],
            question_type=t["question_type"],
            stem_md=safe(doc["stem_md"]),
            child_md=safe(u["stem_md"]) if t["child_key"] else "",
            options=options,
            attempt=t["attempt"],
            images=images,
            private=private,
        ),
    )


def animation_query(t):
    if not t["codes"]:
        return []
    from .integration_protocol import call

    doc, u = sp.fields(t)
    payload = dict(
        school_id=env("SCHOOL_ID"),
        subject="physics",
        codes=t["codes"],
        terms=terms(t["codes"], doc["stem_md"] + u["stem_md"]),
        candidates=[],
    )
    return call("edusimu", "animations/search", validate("Search", payload), "Animations")["animations"]
