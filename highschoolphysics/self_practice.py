"""School-scoped one-question practice. Mutations run inside the caller's write lock."""

import json
import re
import sqlite3
import uuid
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from . import learning, student_learning as sl, question_bank, question_difficulty, choice_answers
from .integration_protocol import Error, require, validate, jcs, sha, ms
from .question_content import visible_question_asset_ids
from .question_rendering import render_markdown
from .llm import LLMProviderError

NEW = ("self", "studyagent", "edusimu")
ORDER = ["basic", "consolidate", "easy", "advanced", "challenge"]
LABELS = dict(zip(ORDER, ["基础", "巩固", "送分", "拔高", "挑战"]))
MANIFEST = json.loads(Path(__file__).with_name("data").joinpath("pep2019_knowledge.json").read_bytes())[
    "records"
]
from .question_seal import StudentSeal


def blocked(c, qid, school, revision=None, version=None, *, frozen=None):
    return StudentSeal(c, school).blocks(qid, revision=revision, frozen=frozen)


def protected_versions(c, school):
    """Same current-question and sibling embargo as blocked(), in one pass."""
    location = c.execute("pragma database_list").fetchone()[2]
    scope = (location or id(c), c.execute("pragma data_version").fetchone()[0], school)
    # data_version is connection-local. Recheck all embargo inputs even for same-second edits.
    rows = c.execute(
        """select s.question_id, s.question_version, sb.revision_id, q.id, sibling.question_id,
                  a.id, a.grading_status, s.id
           from assessment_sessions a join question_version_snapshots s on s.assessment_id=a.id
           left join snapshot_content_bindings sb on sb.snapshot_id=s.id
           left join question_content_revisions r on r.id=sb.revision_id
           left join question_content_bindings b on b.question_id=s.question_id
           left join question_content_bindings sibling on sibling.group_id in (r.group_id,b.group_id)
           left join questions q on q.school_id=a.school_id and q.id=s.question_id
                 and (q.version=s.question_version or q.stem=s.stem)
           where a.school_id=? and a.grading_status is not 'published'""",
        (school,),
    )
    return _protected_sets(scope, tuple(map(tuple, rows)))


@lru_cache(maxsize=8)
def _protected_sets(scope, rows):
    versions = set()
    ids = set()
    revisions = set()
    for qid, version, rev, current, shared, *_ in rows:
        versions.add((qid, version))
        if rev:
            revisions.add(rev)
        if current:
            ids.add(current)
        if shared:
            ids.add(shared)
    return (*scope, sha(jcs(rows))), frozenset(ids), frozenset(versions), frozenset(revisions)


def private_versions(c, user, *, seal=None):
    """Reuse the school seal and preserve the stricter V class scope."""
    from .integration_identity import class_allowed

    seal = seal if seal is not None else StudentSeal(c, user["school_id"])
    restricted = not class_allowed(c, user)

    def hidden(row):
        return ((restricted and row["source"] in NEW)
                or seal.blocks(row["question_id"], revision=row["revision_id"], frozen=dict(row)))

    return hidden


def nodes(c, school):
    rows = {
        r["stable_code"]: dict(r)
        for r in c.execute(
            """select k.* from knowledge_nodes k
        join knowledge_ontology_versions o on o.id=k.ontology_version_id and o.status='active'
        and k.school_id=o.school_id where k.school_id=? and k.enabled=1 and k.deleted_at is null""",
            (school,),
        )
    }
    return {m["stable_code"]: rows[m["stable_code"]] for m in MANIFEST if m["stable_code"] in rows}


def filters(c, school):
    allowed = nodes(c, school)
    by_id = {r["id"]: k for k, r in allowed.items()}
    return dict(
        bands=ORDER,
        nodes=[
            dict(code=k, parent=by_id.get(r["parent_id"]), name=r["name"], level=r["level"])
            for k, r in allowed.items()
        ],
    )


def tags(c, school, allowed, ids=None, *, stamps=None):
    result = {}
    subset = "" if ids is None else "and t.question_id in (select value from json_each(?))"
    for qid, code, node, tag, version, confirmed_by in c.execute(
        f"""select t.question_id,k.stable_code,k.id,t.id,t.version,t.confirmed_by from question_tags t
        join knowledge_nodes k on k.id=t.tag_id and k.school_id=t.school_id and k.ontology_version_id=t.ontology_version_id
        where t.school_id=? and t.tag_type='knowledge' and t.enabled=1 and trim(t.confirmed_by)!=''
        and k.enabled=1 and k.deleted_at is null {subset} order by k.level desc,k.stable_code""",
        (school,) if ids is None else (school, json.dumps(ids)),
    ):
        if code in allowed and allowed[code]["id"] == node:
            result.setdefault(qid, []).append(code)
            if stamps is not None:
                stamps.setdefault(qid, []).append((tag, version, confirmed_by, code, node, allowed[code]["version"]))
    return result


def descendants(allowed, code):
    require(code in allowed)
    ids = {allowed[code]["id"]}
    for r in allowed.values():
        if r["parent_id"] in ids:
            ids.add(r["id"])
    return {k for k, r in allowed.items() if r["id"] in ids}


def band(stat, difficulty):
    if stat["correct_rate"] is not None:
        return next(key for key, label in LABELS.items() if label == stat["label"]), False
    d = (difficulty or "").strip().lower()
    for b, names in (
        ("challenge", ("challenge", "挑战")),
        ("advanced", ("hard", "difficult", "难", "拔高")),
        ("basic", ("easy", "容易", "基础")),
        ("easy", ("very_easy", "送分")),
    ):
        if d in names:
            return b, True
    return "consolidate", True


def version(t):
    return "rev:" + t["revision_id"] if t.get("revision_id") else "q:" + str(t["question_version"])


def unit(doc, child):
    if not child and not doc.get("children"):
        return doc
    found = [u for u in doc.get("children", []) if child and u["key"] == child]
    require(len(found) == 1, "resource_withdrawn")
    return found[0]


def fields(t):
    doc = json.loads(t["document_json"])
    return doc, unit(doc, t["child_key"])


def public_doc(t, *, strict=False):
    doc, u = fields(t)
    if t["child_key"]:
        if strict:
            return dict(stem_md=doc["stem_md"], children=[u])
        doc["children"] = [u]
    return doc


def assets(c, school, t, *, include_solution=False, strict=False, stamps=None):
    from .document_ingestion import _store_for_db
    from .document_store import DocumentStoreError

    for aid in sorted(visible_question_asset_ids(public_doc(t, strict=strict), t["child_key"], include_solution=include_solution)):
        if not t["revision_id"]:
            native = c.execute(
                "select png from exam_assets where id=? and school_id=? and question_id=? and student_id is null and assessment_id is null",
                (aid, school, t["question_id"]),
            ).fetchone()
            require(native, "resource_withdrawn")
            if strict:
                import io

                from .document_store import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS

                require(len(native[0]) <= MAX_IMAGE_BYTES, "resource_withdrawn")
                try:
                    from PIL import Image
                except ImportError:
                    raise Error("resource_withdrawn") from None
                try:
                    with Image.open(io.BytesIO(native[0])) as png:
                        require(png.format == "PNG" and 0 < png.width * png.height <= MAX_IMAGE_PIXELS,
                                "resource_withdrawn")
                        png.verify()
                except (OSError, SyntaxError, Image.DecompressionBombError):
                    raise Error("resource_withdrawn") from None
            if stamps is not None:
                stamps.append((aid, sha(native[0])))
            yield aid, "image/png", native[0]
            continue
        row = c.execute(
            """select a.* from document_assets a join content_asset_refs r on r.asset_id=a.id
            where r.revision_id=? and a.school_id=? and a.id=?""",
            (t["revision_id"], school, aid),
        ).fetchone()
        require(row, "resource_withdrawn")
        try:
            location = c.execute("pragma database_list").fetchone()[2]
            require(location, "resource_withdrawn")
            store = _store_for_db(location, create=False)
            raw = store.read(row["storage_key"], row["sha256"], max_bytes=25 * 1024 * 1024)
            if stamps is not None:
                stat = store._path(row["storage_key"]).stat()
                stamps.append((aid, row["sha256"], stat.st_mtime_ns, stat.st_size))
        except (OSError, DocumentStoreError):
            raise Error("resource_withdrawn") from None
        yield aid, row["mime_type"], raw


def usable(s):
    return (
        isinstance(s, str)
        and s.strip()
        and not re.search(r"待补|待核对|待复核|占位|^\s*(?:暂无|略|缺失|无答案|None|null|\{\}|\[\])\s*$", s)
    )


def reviewed(issues):
    return not any(
        i.get("severity") in ("blocking", "review", "error") and i.get("state") != "resolved" for i in issues
    )


def native_stem(c, school, qid, stem):
    for a in c.execute(
        "select id from exam_assets where question_id=? and school_id=? and student_id is null and assessment_id is null order by id",
        (qid, school),
    ):
        stem += "\n\n![题图](asset:" + a[0] + ")"
    return stem


def eligible_question(repo, school, qid, *, stat=None, strict=False, verify_assets=True, seal=None, stamps=None):
    """Return a validated frozen unit or None. A broken binding is never native."""
    c = repo.conn
    q = c.execute(
        "select * from questions where school_id=? and id=? and review_status='confirmed'", (school, qid)
    ).fetchone()
    if not q or (seal if seal is not None else StudentSeal(c, school)).blocks(qid):
        return None
    try:
        validate("Id", qid)
        question_bank.require_published_for_tagging(c, dict(q))
        b = c.execute(
            """select b.*,g.source_item_id,r.id revision_id,r.document_json,r.answer_state,r.review_state
            from question_content_bindings b left join question_content_groups g on g.id=b.group_id and g.school_id=?
            left join question_content_revisions r on r.id=g.current_revision_id and r.group_id=g.id
            where b.question_id=?""",
            (school, qid),
        ).fetchone()
        if b:
            require(b["review_state"] == "verified")
            if b["source_item_id"] is not None:
                saved = c.execute(
                    """select i.issues_json from parsed_question_items i
                    join import_item_publications p on p.parsed_item_id=i.id
                    join question_content_revisions r on r.id=p.revision_id and r.group_id=p.group_id
                    where i.id=? and i.school_id=? and i.disposition='active' and i.review_status='saved'
                    and p.group_id=? and exists(select 1 from json_each(p.question_ids_json) where value=?)""",
                    (b["source_item_id"], school, b["group_id"], qid),
                ).fetchone()
                require(saved and reviewed(json.loads(saved[0])))
            doc = json.loads(b["document_json"])
            child = b["child_key"]
            u = unit(doc, child)
            require((child or b["answer_state"] == "verified") and u.get("answer_state") == "verified")
            require(reviewed(doc.get("issues", [])) and reviewed(u.get("issues", [])))
            rid = b["revision_id"]
            group = b["group_id"] if child else None
        else:
            require(q["quality_status"] == "reviewed" and not json.loads(q["media_json"]))
            if q["parser_task_id"]:
                require(
                    c.execute(
                        """select count(*) from parsed_question_items where school_id=? and
                    saved_question_id=? and review_status='saved' and disposition='active'""",
                        (school, qid),
                    ).fetchone()[0]
                    == 1
                )
            raw = json.loads(q["answer_json"])
            rule = raw if isinstance(raw, dict) else {"answer": raw}
            ans = rule.get("answer")
            if isinstance(ans, list) and all(isinstance(s, str) for s in ans):
                ans = ",".join(ans)
            require(type(ans) in (str, int, float) and rule.get("verified", True) is True)
            opts = json.loads(q["options_json"])
            if isinstance(opts, list):
                opts = {chr(i + 65): v for i, v in enumerate(opts)}
            doc = u = dict(
                kind=q["question_type"],
                stem_md=q["stem"],
                options=[dict(key=k, markdown=v) for k, v in opts.items()],
                children=[],
                answer_md=str(ans),
                answer_state="verified",
                analysis_md=q["analysis"],
                rubric_md=rule.get("rubric_md", ""),
                grading_rule=rule,
            )
            if strict:
                visible = visible_question_asset_ids(doc)
                solution_only = visible_question_asset_ids(doc, include_solution=True) - visible
                for a in c.execute(
                    "select id from exam_assets where question_id=? and school_id=? and student_id is null and assessment_id is null order by id",
                    (qid, school),
                ):
                    if a[0] not in solution_only and a[0] not in visible:
                        doc["stem_md"] += "\n\n![题图](asset:" + a[0] + ")"
            else:
                doc["stem_md"] = native_stem(c, school, qid, doc["stem_md"])
            child, rid, group = "", None, None
        require(usable(doc["stem_md"]) and (not child or usable(u["stem_md"])) and usable(u["answer_md"]))
        kind = validate("Kind", u["kind"])
        rule = u.get("grading_rule") or {}
        require(rule.get("type", kind) == kind)
        if kind in sl.CHOICE:
            options = u["options"]
            require(2 <= len(options) <= 6 and len({o["key"] for o in options}) == len(options))
            for o in options:
                validate("Option", o)
                require(usable(o["markdown"]))
            prepared = choice_answers.prepare_answers(doc, choice_kind=kind)
            new = unit(prepared, child)["grading_rule"]
            require(new)
            if rule.get("answer") and b:
                require(
                    choice_answers.extract_choice_answer(str(rule["answer"]), options, kind) == new["answer"]
                )
            doc, rule = prepared, new
        t = dict(
            question_id=qid,
            question_version=q["version"],
            revision_id=rid,
            child_key=child,
            document_json=jcs(doc),
            rule_json=jcs(dict(rule, type=kind, verified=True)),
            question_type=kind,
            group_id=group,
        )
        validate("QVersion", version(t))
        if stamps is not None:
            stamps.append(sha(jcs(dict(q))))
        if verify_assets:
            list(assets(c, school, t, strict=strict, stamps=stamps))
        t["band"], t["estimated"] = band(
            stat or question_difficulty.statistics(c, [qid])[qid], q["difficulty"]
        )
        t["exposure_key"] = "g:" + group if group else "q:" + qid
        return t
    except (
        LLMProviderError,
        Error,
        KeyError,
        AttributeError,
        TypeError,
        ValueError,
    ):
        return None
    except sqlite3.OperationalError:
        if strict:
            raise
        return None


def current(repo, school, qid, expected=None):
    q = eligible_question(repo, school, qid)
    require(q, "resource_withdrawn")
    require(not expected or expected == version(q), "version_changed")
    return q


def trial(c, user, tid):
    t = c.execute(
        "select * from student_bank_trials where student_id=? and school_id=? and id=?",
        (user["id"], user["school_id"], tid),
    ).fetchone()
    require(t and t["source"] in NEW, "not_found")
    t = dict(t)
    require(
        not blocked(c, t["question_id"], user["school_id"], t["revision_id"], t["question_version"], frozen=t),
        "resource_withdrawn",
    )
    q = c.execute(
        "select * from questions where id=? and school_id=? and review_status='confirmed'",
        (t["question_id"], t["school_id"]),
    ).fetchone()
    require(q, "resource_withdrawn")
    try:
        question_bank.require_published_for_tagging(c, dict(q))
    except LLMProviderError:
        raise Error("resource_withdrawn") from None
    if not t["revision_id"]:
        require(q["quality_status"] == "reviewed", "resource_withdrawn")
        if q["parser_task_id"]:
            require(
                c.execute(
                    """select count(*) from parsed_question_items where school_id=? and saved_question_id=?
                and disposition='active' and review_status='saved'""",
                    (t["school_id"], t["question_id"]),
                ).fetchone()[0]
                == 1,
                "resource_withdrawn",
            )
    if t["revision_id"]:
        require(
            c.execute(
                """select 1 from question_content_revisions r join question_content_groups g on r.group_id=g.id
            join question_content_bindings b on b.group_id=g.id
            where r.id=? and r.review_state='verified' and g.school_id=? and b.question_id=? and b.child_key=?
            and (g.source_item_id is null or exists(select 1 from parsed_question_items i
                where i.id=g.source_item_id and i.school_id=g.school_id and i.disposition='active' and i.review_status='saved'))""",
                (t["revision_id"], t["school_id"], t["question_id"], t["child_key"]),
            ).fetchone(),
            "resource_withdrawn",
        )
    list(assets(c, t["school_id"], t))
    return t


def state(t):
    return "skipped" if t["skipped_at_ms"] is not None else "submitted" if t["submitted_at"] else "open"


def asset_url(t, base):
    return lambda aid: base + "/api/student-question-assets/" + quote(aid) + "?trial_id=" + quote(t["id"])


def view(t, base):
    doc, u = fields(t)
    meta = json.loads(t["practice_meta"])
    render = lambda s: render_markdown(s, asset_url(t, base))
    html = render(doc["stem_md"]) + (render(u["stem_md"]) if t["child_key"] else "")
    options = u.get("options", []) if t["question_type"] in sl.CHOICE else []
    # Render Markdown server-side to use the same formula and asset policy as the bank.
    for o in options:
        html += (
            '<div class="practice-option"><strong>'
            + o["key"]
            + ".</strong>"
            + render(o["markdown"])
            + "</div>"
        )
    return dict(
        trial_id=t["id"],
        question_id=t["question_id"],
        version=version(t),
        group_id=meta["group_id"],
        child_key=t["child_key"],
        question_type=t["question_type"],
        band=meta["band"],
        estimated=meta["estimated"],
        stem_html=html,
        options=options,
        viewed=bool(t["viewed_at"]),
        answer=t["answer"],
        outcome=t["outcome"],
        wrong_id=t["practice_wrong_id"],
    )


def diagnostics(c, t, priority):
    try:
        fingerprint = sha(jcs({k: t[k] for k in ("document_json", "rule_json", "child_key")}))
        rows = c.execute(
            """select content_json from question_option_diagnostics where school_id=?
            and question_id=? and fingerprint=? and version=1""",
            (t["school_id"], t["question_id"], fingerprint),
        ).fetchall()
        if len(rows) != 1:
            return []
        items = json.loads(rows[0][0])
        allowed = {n["id"] for n in nodes(c, t["school_id"]).values()}
        valid = {o["key"] for o in fields(t)[1]["options"]}
        require(isinstance(items, list) and len({i["key"] for i in items}) == len(items) <= 6)
        for item in items:
            validate("Diagnostic", item)
            require(item["key"] in valid and set(item["knowledge_node_ids"]) <= allowed)
        return sorted(items, key=lambda i: i["key"] not in priority)
    except (sqlite3.Error, ValueError, TypeError, KeyError, Error):
        return []


def solution(c, t, base):
    u = fields(t)[1]
    render = lambda s: render_markdown(s, asset_url(t, base)) if s else ""
    choice = t["question_type"] in sl.CHOICE
    correct = set(json.loads(t["rule_json"])["answer"]) if choice else set()
    actual = set(t["answer"]) if choice else set()
    rubric = u.get("rubric_md") or u.get("scoring_criteria_md") or ("" if choice else "本题未收录评分标准")
    return dict(
        answer_html=render(u["answer_md"]),
        analysis_html=render(u.get("analysis_md")),
        rubric_html=render(rubric),
        selected_wrong=sorted(actual - correct),
        missed=sorted(correct - actual),
        diagnostics=diagnostics(c, t, actual ^ correct) if choice else [],
    )


def draw(repo, user, p, now):
    c, uid, school = repo.conn, user["id"], user["school_id"]
    allowed = nodes(c, school)
    selected = descendants(allowed, p["code"])
    codes = tags(c, school, allowed)
    exposed = {
        r[0]
        for r in c.execute(
            """select exposure_key from student_bank_trials
        where student_id=? and school_id=? and exposed_at_ms>?""",
            (uid, school, now - 86400000),
        )
    }
    if "skip_trial_id" in p:
        old = trial(c, user, p["skip_trial_id"])
        require(
            state(old) == "open" and json.loads(old["practice_meta"])["mode"] == "random",
            "invalid_transition",
        )
        require(
            c.execute(
                "update student_bank_trials set skipped_at_ms=? where id=? and submitted_at is null and skipped_at_ms is null",
                (now, old["id"]),
            ).rowcount,
            "invalid_transition",
        )
        exposed.add(old["exposure_key"])
    done = {
        r[0]
        for r in c.execute(
            "select question_id from student_bank_trials where student_id=? and submitted_at is not null",
            (uid,),
        )
    }
    active = {
        w["question_id"]
        for w in sl.wrongs(repo, user, include_difficulty=False)
        if not w["progress"]["is_mastered"]
    }
    ids = [qid for qid in codes if selected.intersection(codes[qid])]
    stats = question_difficulty.statistics(c, ids)
    seal = StudentSeal(c, school)
    from .challenge import exposure_for_legacy
    from .challenge_selection import family
    challenge_exposure = exposure_for_legacy(c, user)
    for qid in sorted(ids, key=lambda i: (i in done, i in active, sha(p["request_id"] + "/" + i))):
        if challenge_exposure and family(c, school, qid) & challenge_exposure:
            continue
        q = eligible_question(repo, school, qid, stat=stats[qid], seal=seal)
        if q and q["exposure_key"] not in exposed and p["band"] in (None, q["band"]):
            return q


def start(repo, user, p, source, now):
    c, uid, school = repo.conn, user["id"], user["school_id"]
    direct = "question_id" in p
    if direct:
        q = current(repo, school, p["question_id"], p.get("version"))
        if not p.get("again"):
            old = c.execute(
                """select t.id from student_bank_trials t where student_id=? and school_id=? and question_id=?
                and (case when revision_id is null then 'q:'||question_version else 'rev:'||revision_id end)=?
                and child_key=? and source in ('self','studyagent','edusimu') and skipped_at_ms is null
                and not exists(select 1 from daily_similar_links l where l.trial_id=t.id)
                order by submitted_at is null desc,submitted_at desc,exposed_at_ms desc limit 1""",
                (uid, school, q["question_id"], version(q), q["child_key"]),
            ).fetchone()
            if old:
                return old[0]
    else:
        q = draw(repo, user, p, now)
        if not q:
            return None
    tid = "trial-" + uuid.uuid4().hex
    meta = validate(
        "PracticeMeta",
        dict(
            mode="direct" if direct else "random",
            code=p.get("code"),
            band=q["band"],
            estimated=q["estimated"],
            group_id=q["group_id"],
        ),
    )
    c.execute(
        """insert into student_bank_trials(id,school_id,student_id,question_id,question_version,revision_id,
        child_key,document_json,rule_json,question_type,tags_json,request_key,source,exposed_at_ms,exposure_key,practice_meta)
        values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            tid,
            school,
            uid,
            q["question_id"],
            q["question_version"],
            q["revision_id"],
            q["child_key"],
            q["document_json"],
            q["rule_json"],
            q["question_type"],
            jcs(repo.tags_for_question(q["question_id"])),
            "practice-" + p["request_id"],
            source,
            now,
            q["exposure_key"],
            jcs(meta),
        ),
    )
    return tid


def add_wrong(repo, user, t, stamp):
    c = repo.conn
    for r in c.execute(
        """select w.id,w.created_at,t.submitted_at,t.student_id from student_personal_wrongs w
        join student_bank_trials t on t.id=w.trial_id and t.student_id=w.student_id
        where t.student_id=? and t.school_id=? and t.question_id=? and t.child_key=?
        and (case when revision_id is null then 'q:'||question_version else 'rev:'||revision_id end)=?
        and t.source in ('self','studyagent','edusimu')
        and not exists(select 1 from student_mastered_wrongs where student_id=w.student_id and wrong_id=w.id)
        and not exists(select 1 from student_deleted_wrongs where student_id=w.student_id and wrong_id=w.id)
        order by w.created_at desc,w.id desc""",
        (user["id"], user["school_id"], t["question_id"], t["child_key"], version(t)),
    ):
        if not sl.personal_progress(c, dict(r))["is_mastered"]:
            return r["id"]
    wid = "personal-" + uuid.uuid4().hex
    c.execute(
        "insert into student_personal_wrongs(id,student_id,trial_id,created_at) values(?,?,?,?)",
        (wid, user["id"], t["id"], stamp),
    )
    return wid


def submit(repo, user, t, p):
    c = repo.conn
    require(state(t) != "skipped", "invalid_transition")
    choice = t["question_type"] in sl.CHOICE
    if choice:
        opts = p.get("options")
        require(opts and (t["question_type"] != "single_choice" or len(opts) == 1))
        require(set(opts) <= {o["key"] for o in fields(t)[1]["options"]})
        answer = "".join(sorted(opts))
        outcome = sl.trial_outcome(t, answer)
        require(outcome in ("correct", "wrong"), "invalid_transition")
    else:
        require("decision" in p)
        require(t["viewed_at"], "invalid_transition")
        answer = p.get("answer", "")
        outcome = "wrong" if p["decision"] == "add_wrong" else "correct"
    if t["submitted_at"]:
        require((answer, outcome) == (t["answer"], t["outcome"]), "invalid_transition")
        return
    stamp = learning.now()
    require(
        c.execute(
            """update student_bank_trials set answer=?,outcome=?,submitted_at=?
          where id=? and submitted_at is null and skipped_at_ms is null""",
            (answer, outcome, stamp, t["id"]),
        ).rowcount,
        "invalid_transition",
    )
    from .integration_receipts import record

    record(c, "trial", t["id"], "verify" if choice and not t["viewed_at"] else "learn")
    if outcome == "wrong":
        wid = add_wrong(repo, user, t, stamp)
        c.execute("update student_bank_trials set practice_wrong_id=? where id=?", (wid, t["id"]))


def execute(repo, user, op, p=None, tid=None, source="self", base="/physics"):
    from .integration_identity import class_allowed, practice_enabled

    c = repo.conn
    require(learning.enabled(c), "disabled")
    require(user and user["status"] == "active" and user["role"] == "student", "forbidden")
    require(class_allowed(c, user), "forbidden")
    require(source in NEW)
    if op == "filters":
        require(practice_enabled(c, user), "disabled")
        return validate("Filters", filters(c, user["school_id"]))
    if op != "get":
        require(c.in_transaction, "internal_error")
        validate(op.title(), p)
        path = "/api/learning/practice/" + (
            "next" if op == "next" else "trials/" + validate("Id", tid) + "/" + op
        )
        digest = sha("POST\n" + path + "\n" + jcs(p))
        rid = p["request_id"]
        old = c.execute(
            "select * from practice_requests where student_id=? and request_id=?", (user["id"], rid)
        ).fetchone()
        if old:
            require(old["body_hash"] == digest, "idempotency_conflict")
            tid = old["trial_id"]
        else:
            now = ms()
            if op == "next":
                require(practice_enabled(c, user), "disabled")
                tid = start(repo, user, p, source, now)
            else:
                t = trial(c, user, tid)
                if op == "reveal":
                    require(
                        state(t) != "skipped" and (t["submitted_at"] or t["question_type"] not in sl.CHOICE),
                        "invalid_transition",
                    )
                    if not t["submitted_at"] and not t["viewed_at"]:
                        c.execute(
                            "update student_bank_trials set viewed_at=? where id=?", (learning.now(), tid)
                        )
                else:
                    submit(repo, user, t, p)
            c.execute(
                "insert into practice_requests values(?,?,?,?,?,?)", (user["id"], rid, digest, op, tid, now)
            )
    if not tid:
        return dict(state="exhausted", trial=None)
    t = trial(c, user, tid)
    require(op == "get" or state(t) != "skipped", "invalid_transition")
    if op == "reveal":
        return validate("Solution", solution(c, t, base))
    if op == "submit":
        due = None
        if t["practice_wrong_id"]:
            row = c.execute(
                """select w.id,w.student_id,w.created_at,t.submitted_at from student_personal_wrongs w
                join student_bank_trials t on t.id=w.trial_id where w.id=? and w.student_id=?""",
                (t["practice_wrong_id"], user["id"]),
            ).fetchone()
            due = str(sl.personal_progress(c, dict(row))["due"])
        return validate("Submitted", dict(trial=view(t, base), solution=solution(c, t, base), due=due))
    return validate(
        "NextResult" if op == "next" else "TrialResult", dict(state=state(t), trial=view(t, base))
    )


def api(repo, user, *args, **kwargs):
    with repo.conn:
        repo.conn.execute("begin immediate")
        return execute(repo, user, *args, **kwargs)
