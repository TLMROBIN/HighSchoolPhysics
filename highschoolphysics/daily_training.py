"""Private batch runner for routine training, using the existing import domains."""
import argparse
import base64
from collections import Counter
from datetime import date
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import uuid

from . import document_ingestion as documents, document_worker, response_media, response_workflow as responses
from .choice_answers import prepare_answers
from .db import connect
from .daily_training_rollback import journal, rollback, was_rolled_back
from .document_models import canonical_json
from .errors import DomainError, InvalidRequest, StateConflict
from .ingestion_pipeline import Halt, ROLE_RE, atomic_json, digest_file, locked, source_numbers
from .repository import PhysicsRepository, loads

VERSION = 2
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".pdf"}


def read_json(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def key(prefix, *parts):
    return prefix + "-" + responses.digest(parts)[:40]


def inventory(folder):
    """Match within the same directory. Suffixes after the card marker identify files."""
    papers, cards, extras = {}, {}, []
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not path.is_file() or path.name.startswith(("~$", ".")):
            continue
        relative = path.relative_to(folder)
        role = ROLE_RE.search(path.stem)
        if role and path.suffix.lower() in {".docx", ".doc", ".pdf"}:
            group = str(relative.parent / ROLE_RE.sub("", path.stem).strip())
            name = "paper" if role[1] in {"原卷版", "空白卷"} else "answers"
            papers.setdefault(group, {}).setdefault(name, []).append(relative)
        elif path.suffix.lower() in IMAGE_TYPES:
            stem = path.stem.replace("(", "（").replace(")", "）")
            if "（答题卡）" in stem:
                group = str(relative.parent / stem.split("（答题卡）", 1)[0].strip())
            elif relative.parent.name in {"答题卡", "扫描件"}:
                group = str(relative.parent.parent)
            else:
                extras.append(str(relative))
                continue
            cards.setdefault(group, []).append(relative)
    return papers, cards, extras


class Batch:
    def __init__(self, repo, actor, db, folder, work, classes, day):
        self.repo, self.conn, self.actor = repo, repo.conn, actor
        self.db, self.folder, self.work, self.classes, self.day = db, folder, work, classes, day
        self.scope = [group["id"] for group in classes]
        self.binding = [str(db), str(folder), actor["id"], self.scope, day]
        old = read_json(work / "batch.json")
        if old is not None and old["binding"] != self.binding:
            raise StateConflict("此批次目录已绑定其他库、文件夹、操作者、班级或日期")
        if old is None:
            old = dict(binding=self.binding, id="daily-" + uuid.uuid4().hex)
            atomic_json(work / "batch.json", old)
        self.id = old["id"]

    def upload(self, path, sha, title, role, version, original=None):
        metadata = dict(name=path.name, size=path.stat().st_size, sha256=sha, title=title,
                        role=role, request_key=key("daily-doc", path.name, sha, title, role, version, original),
                        import_mode="questions", tagging_policy="question_bank")
        if original:
            metadata["original_paper_id"] = original
        upload = documents.create_upload(self.conn, self.actor, metadata, self.db)
        uid = upload["upload_id"]
        if upload["state"] == "uploading":
            received = set(upload["received_parts"])
            with path.open("rb") as stream:
                for index in range(upload["total_parts"]):
                    data = stream.read(upload["chunk_size"])
                    if index not in received:
                        documents.store_upload_part(self.conn, self.actor, uid, dict(
                            index=index, sha256=hashlib.sha256(data).hexdigest(),
                            data_base64=base64.b64encode(data).decode()), self.db)
        task_id = documents.complete_upload(self.conn, self.actor, uid, self.db)["task_id"]
        task = documents.get_task(self.conn, self.actor, task_id)
        if task["status"] == "failed":
            # Use an attempt-bound key so an interrupted retry can be repeated.
            generation = self.conn.execute(
                "select generation from document_parse_tasks where id=?", (task_id,)).fetchone()[0]
            documents.retry_task(self.conn, self.actor, task_id, key("daily-retry", task_id, generation))
        if task["status"] in ("queued", "running", "failed"):
            document_worker.recover_expired_tasks(self.db, task_id=task_id)
            claimed = document_worker.claim_next_task(self.db, task_id=task_id)
            if claimed:
                document_worker.process_task(claimed, self.db)
            task = documents.get_task(self.conn, self.actor, task_id)
        if task["status"] not in {"parsed", "partially_parsed"}:
            raise StateConflict(f"转换未完成 ({role}, {task['status']}, {task.get('error_code', '')})")
        return task

    def prepare_paper(self, title, files, state, directory, full_group, version):
        """Generate one review packet with independently verifiable source-number proposals."""
        packet_path = directory / "questions.json"
        if "packet" not in state:
            paper = self.upload(self.folder / files["paper"]["path"], files["paper"]["sha"], full_group, "paper", version)
            answer = self.upload(self.folder / files["answers"]["path"], files["answers"]["sha"], full_group, "answers", version,
                                 paper["original_paper_id"])
            rows = self.conn.execute(
                """select id, review_revision, document_json, issues_json from parsed_question_items
                   where parse_task_id=? and disposition='active' order by item_index""", (paper["id"],)
            ).fetchall()
            groups = documents._answer_groups(self.conn, self.actor, answer["id"], self.db)
            store = documents._store_for_db(self.db)
            conversions = {}
            for role, task in (("paper", paper), ("answers", answer)):
                conversion = self.conn.execute(
                    "select layout_key,manifest_key,warnings_json from document_conversions where id=?",
                    (task["conversion_id"],)).fetchone()
                manifest = store._path(conversion["manifest_key"])
                conversions[role] = dict(layout=str(store._path(conversion["layout_key"])), manifest=str(manifest),
                                         warnings=loads(conversion["warnings_json"], []))
                preview_pdf = manifest.with_name("preview.pdf")
                if preview_pdf.is_file():
                    conversions[role]["preview_pdf"] = dict(path=str(preview_pdf), sha=digest_file(preview_pdf))
            names = sorted({asset for row in rows
                            for asset in loads(row["document_json"], {}).get("asset_refs", [])}
                           | {asset for candidates in groups.values() for answer_group in candidates
                              for asset in answer_group["asset_refs"]})
            evidence = {}
            for asset in names:
                row = self.conn.execute(
                    "select storage_key,sha256 from document_assets where id=? and school_id=?",
                    (asset, self.actor["school_id"])).fetchone()
                if row:
                    evidence[asset] = dict(path=str(store._path(row["storage_key"])), sha=row["sha256"])
            counts = Counter(loads(row["document_json"], {}).get("number") for row in rows)
            expected = source_numbers(self.folder / files["paper"]["path"])
            issues = [dict(number=number, code="question_missing") for number in expected if number not in counts]
            issues.extend(dict(number=number, code="extra_answer_number") for number in groups if number not in counts)
            entries = []
            for row in rows:
                document = loads(row["document_json"], {})
                number = document["number"]
                candidates = groups.get(number, [])
                selected = (candidates[0] if len(candidates) == 1
                            else documents._select_answer_candidate(candidates, document))
                if counts[number] != 1 or (expected and number not in expected) or selected is None:
                    issues.append(dict(number=number, code="question_or_answer_missing_or_ambiguous"))
                    continue
                # Preserve the source spans and referenced assets from both attachments.
                document["answer_md"] = selected["markdown"]
                document["answer_state"] = "needs_review"
                document["asset_refs"] = sorted(set(document["asset_refs"]) | set(selected["asset_refs"]))
                document["source_spans"] += selected["source_spans"]
                children = document["children"]
                parts = documents._split_child_answer_markdown(selected["markdown"])
                for child in children:
                    label = documents._normalize_part_label(child["label"])
                    answer_md = parts.get(label) if parts else selected["markdown"] if len(children) == 1 else None
                    if answer_md:
                        child.update(answer_md=answer_md, answer_state="needs_review",
                                     source_spans=child["source_spans"] + selected["source_spans"])
                entry = dict(id=row["id"], revision=row["review_revision"], document=document,
                             issues=[dict(id=hashlib.sha256(canonical_json(issue).encode()).hexdigest()[:20],
                                          issue=issue) for issue in loads(row["issues_json"], [])])
                entry["token"] = key("question", VERSION, files, entry)
                entries.append(entry)
            packet = dict(title=title, sources=files, paper_task=paper["id"], answers_task=answer["id"],
                          conversions=conversions, assets=evidence, issues=issues, entries=entries)
            atomic_json(packet_path, packet)
            state["packet"] = responses.digest(packet)
            atomic_json(directory / "state.json", state)
        packet = read_json(packet_path)
        if responses.digest(packet) != state["packet"]:
            raise StateConflict("题目核验包已被改动")
        return packet

    def materialize(self, title, packet, receipt, directory, version, issues):
        """Apply explicit per-question source checks, then freeze an unpublished exam."""
        source_state = read_json(directory / "assessment.json", {})
        if source_state:
            issues.extend(source_state["issues"])
            if source_state["review"] != responses.digest(receipt):
                issues.append(dict(code="snapshot_frozen_use_revision"))
            return source_state["assessment"]
        initial_issues = len(issues)
        candidates = []
        reviewed = receipt.get("questions", {})
        for item in packet["entries"]:
            doc = item["document"]
            number = doc["number"]
            verdict = reviewed.get(item["token"], {})
            try:
                entry = review_question(item, verdict)
            except InvalidRequest as exc:
                issues.append(dict(number=number, code=str(exc)))
                continue
            for label in entry["omitted"]:
                issues.append(dict(number=number, label=label, code="subquestion_deferred"))
            candidates.append(entry)
        if not candidates:
            return None
        # Freeze the proposed set before the first mutation for restart safety.
        frozen = dict(review=responses.digest(receipt), candidates=candidates)
        prepared = read_json(directory / "exam-build.json")
        if prepared and prepared != frozen:
            raise StateConflict("试卷创建已开始，请用原核验回执恢复")
        if not prepared:
            atomic_json(directory / "exam-build.json", frozen)
        items = []
        for candidate in candidates:
            try:
                saved = documents.save_candidate(self.conn, self.actor, candidate["id"], dict(
                    expected_revision=candidate["revision"], document=candidate["document"],
                    resolved_issue_ids=candidate["resolved"], resolution_note=candidate["note"],
                    request_key=key("daily-rev", version, candidate)))
                published = documents.confirm_candidates(self.conn, self.actor, packet["paper_task"], dict(
                    request_key=key("daily-bank", version, candidate),
                    items=[dict(id=candidate["id"], expected_revision=saved["review_revision"])]))
                ids = published["published"][0]["question_ids"]
                if len(ids) != len(candidate["points"]):
                    raise StateConflict("小问与保存题目数量不一致")
                raw_tags = candidate.get("tags")
                if raw_tags:
                    from . import question_bank
                    tag_entries = []
                    for qid, spec in zip(ids, raw_tags):
                        if not isinstance(spec, dict):
                            continue
                        q_row = self.repo.get_question(qid)
                        tag_entries.append(dict(
                            question_id=qid,
                            question_version=q_row["version"],
                            expected_revision=question_bank.tag_revision(self.conn, qid),
                            knowledge=list(spec.get("knowledge") or []),
                            ability=list(spec.get("ability") or []),
                            literacy=list(spec.get("literacy") or []),
                        ))
                    if tag_entries:
                        question_bank.save_tags(self.repo, self.actor, {"entries": tag_entries})
                items.extend(dict(question_id=qid, points=points)
                             for qid, points in zip(ids, candidate["points"]))
            except (InvalidRequest, StateConflict, documents.IngestionError) as exc:
                self.conn.rollback()
                issues.append(dict(number=candidate["document"]["number"], code=getattr(exc, "code", "question_save_failed")))
        if not items:
            return None
        # Deterministic identifiers let a restart recover commits before the checkpoint write.
        paper_id = key("paper-daily", self.actor["school_id"], packet["paper_task"], items)
        aid = key("assess-daily", self.actor["school_id"], self.actor["id"], paper_id, self.scope, self.day)
        if not self.conn.execute("select 1 from papers where id=?", (paper_id,)).fetchone():
            self.repo.assemble_paper(self.actor["id"], title, "日常训练", items, paper_id=paper_id)
        if not self.conn.execute("select 1 from assessment_sessions where id=?", (aid,)).fetchone():
            self.repo.create_assessment_from_paper(
                self.actor["id"], paper_id, self.scope[0], title, "", self.classes[0]["grade"],
                self.day, class_ids=self.scope, assessment_id=aid)
        atomic_json(directory / "assessment.json", dict(
            assessment=aid, review=frozen["review"], issues=issues[initial_issues:]))
        return aid


def review_question(item, verdict):
    doc = json.loads(json.dumps(item["document"]))
    pending = {entry["id"] for entry in item["issues"]
               if entry["issue"].get("severity") in {"review", "blocking"} and entry["issue"].get("state") != "resolved"}
    note = str(verdict.get("note", "")).strip()
    if not 8 <= len(note) <= 1000 or verdict.get("checked_source") is not True:
        raise InvalidRequest("source_review_pending")
    if set(verdict.get("resolved_issues", [])) != pending:
        raise InvalidRequest("document_issues_pending")
    omitted = verdict.get("omit", {})
    labels = [str(child["label"]) for child in doc["children"]]
    if len(set(labels)) != len(labels) or not set(omitted) <= set(labels) or any(
            not isinstance(reason, str) or not reason.strip() for reason in omitted.values()):
        raise InvalidRequest("subquestion_mapping_ambiguous")
    if labels:
        doc["children"] = [c for c in doc["children"] if str(c["label"]) not in omitted]
        if not doc["children"]:
            raise InvalidRequest("all_subquestions_pending")
    units = doc["children"] or [doc]
    points = verdict.get("points", {})
    if set(points) != ({str(p["label"]) for p in units} if labels else {""}):
        raise InvalidRequest("points_pending")
    values = []
    partial_points = verdict.get("partial_points", {})
    if not isinstance(partial_points, dict) or not set(partial_points) <= set(points):
        raise InvalidRequest("partial_points_invalid")
    for unit in units:
        label = str(unit["label"]) if labels else ""
        value = points[label]
        unit_kind = unit.get("bank_type") if unit.get("bank_type") in {"single_choice", "multiple_choice"} else unit["kind"]
        is_choice = unit_kind in {"single_choice", "multiple_choice"}
        if (type(value) is not int or value < 0 or (value == 0 and not is_choice)
                or not unit.get("answer_md", "").strip()):
            raise InvalidRequest("answer_or_points_pending")
        if label in partial_points:
            partial = partial_points[label]
            if unit_kind != "multiple_choice" or type(partial) is not int or not 0 <= partial < value:
                raise InvalidRequest("partial_points_invalid")
            unit["grading_rule"] = {**(unit.get("grading_rule") or {}), "partial_points": partial}
        values.append(value)
        unit["answer_state"] = "verified"
    doc["answer_state"] = "verified"
    doc = prepare_answers(doc)
    if any(unit.get("answer_state") != "verified" for unit in doc["children"] or [doc]):
        raise InvalidRequest("choice_key_pending")
    if omitted:
        note = (note + "；待补 " + "；".join(f"{label} {reason}" for label, reason in omitted.items()))[:1000]
    tags_payload = verdict.get("tags")
    if tags_payload is not None:
        if isinstance(tags_payload, dict) and set(tags_payload) <= set(points):
            tags_list = [tags_payload.get(str(unit["label"]) if labels else "") for unit in units]
        elif isinstance(tags_payload, list) and len(tags_payload) == len(units):
            tags_list = tags_payload
        else:
            raise InvalidRequest("tags_invalid")
    else:
        tags_list = None
    result = dict(id=item["id"], revision=item["revision"], document=doc,
                  points=values, note=note, resolved=sorted(pending), omitted=omitted)
    if tags_list is not None:
        result["tags"] = tags_list
    return result


def _effective(conn, aid):
    rows = conn.execute(
        """select r.student_id,r.snapshot_id,r.effective_decision_id,r.outcome,r.initial_answer,
                  d.answer_version,e.imported_score,e.imported_max_score,e.source_asset_id,
                  b.id as batch_id,b.source_name,d.reason
           from student_responses r left join response_decisions d on d.id=r.effective_decision_id
           left join response_evidence e on e.id=d.evidence_id
           left join response_import_batches b on b.id=e.batch_id
           where r.assessment_id=?""", (aid,))
    return {(r["student_id"], r["snapshot_id"]): dict(r) for r in rows}


def _plan_responses(batch, aid, directory, sources, card_receipt, issues):
    from .daily_training_cards import build_records, snapshot_units

    conn, repo, actor = batch.conn, batch.repo, batch.actor
    conn.execute("begin")
    try:
        exam = responses.assessment(repo, actor, aid)
        if exam["grading_status"] == "published":
            raise StateConflict("已发布考试不能使用日常训练入口")
        snapshot_inputs = responses.assessment_snapshot_inputs(conn, aid)
        baseline = responses.context_hash(conn, aid, include_roster_state=True, snapshot_inputs=snapshot_inputs)
        existing = _effective(conn, aid)
    finally:
        conn.rollback()
    units = snapshot_units(snapshot_inputs, actor["school_id"])
    records, assets, roster_hash = build_records(batch, aid, sources, directory, card_receipt, issues, units=units)
    snapshots, contents = snapshot_inputs
    snapshots = {snapshot["id"]: snapshot for snapshot in snapshots}
    versions = {}
    checkpoints = read_json(directory / "saved.json", {})
    changed, unchanged = [], 0
    for pair, record in records.items():
        current = existing.get(pair)
        previous = checkpoints.get(key("record", *pair))
        if current:
            if (not previous or current["effective_decision_id"] != previous["decision"]
                    or current["batch_id"] != previous["batch"]):
                issues.append(dict(student_id=pair[0], snapshot_id=pair[1], code="existing_result_conflict"))
                continue
            snapshot_id = pair[1]
            if snapshot_id not in versions:
                content = contents[snapshot_id]  # build_records only emits verified units for this school.
                versions[snapshot_id] = responses.snapshot_answer_version(snapshots[snapshot_id], content)
            if previous["record"] == responses.digest(record) and current["answer_version"] == versions[snapshot_id]:
                unchanged += 1
                continue
        changed.append(record)
    for pair in existing.keys() - records.keys():
        if key("record", *pair) in checkpoints:
            issues.append(dict(student_id=pair[0], snapshot_id=pair[1], code="saved_record_no_longer_supported_by_inputs"))
    if not changed:
        return None, unchanged
    media_root = response_media.write_root(conn)
    for asset_id in {record["source_asset_id"] for record in changed}:
        student, page = assets[asset_id]
        if not conn.execute("select 1 from exam_assets where id=?", (asset_id,)).fetchone():
            raw = (directory / page["image"]).read_bytes()
            if hashlib.sha256(raw).hexdigest() != page["sha"]:
                raise StateConflict("保存的页图已变化")
            conn.execute(
                "insert or ignore into exam_assets(id,school_id,assessment_id,student_id,png) values(?,?,?,?,?)",
                (asset_id, actor["school_id"], aid, student, response_media.write_image(media_root, raw)))
    conn.commit()
    payload = dict(assessment_id=aid, source_type="external", source_name="日常训练",
                   source_reason="核对原图、考试快照及班级名册，按题集中批改", records=changed,
                   request_key=key("daily-responses", VERSION, aid, baseline, changed))
    preview = responses.import_answers(repo, actor, payload, grade_choice_points=True, expected_context=baseline)
    if preview.get("already_saved"):
        raise StateConflict("上次保存后尚未完成回读，请先用原计划恢复")
    differences = []
    for row in preview["records"]:
        pair = (row["student_id"], row["snapshot_id"])
        old = existing.get(pair)
        differences.append(dict(student_id=pair[0], snapshot_id=pair[1],
                                previous={k: old[k] for k in ("outcome", "initial_answer", "imported_score", "imported_max_score")} if old else None,
                                current={k: row[k] for k in ("outcome", "raw_answer", "score", "max_score", "source_asset_id")}))
    return dict(directory=str(directory), payload=payload, preview=preview, roster=roster_hash,
                baseline=baseline, differences=differences), unchanged


def _check_file(path, sha):
    return path.is_file() and not path.is_symlink() and digest_file(path) == sha


def run_batch(batch, apply=None):
    if apply:
        with journal(batch.conn, batch.actor, batch.id):
            return apply_plan(batch, apply)
    papers, cards, extras = inventory(batch.folder)
    report = dict(batch_id=batch.id, issues=[dict(file=name, code="unpaired_scan") for name in extras], volumes=[])
    for group in sorted(cards.keys() - papers.keys()):
        report["issues"].extend(dict(file=str(path), code="paper_pair_missing") for path in cards[group])
    plan = dict(version=VERSION, binding=batch.binding, batch_id=batch.id, exams=[])
    targets = read_json(batch.work / "targets.json", {})
    for group, roles in papers.items():
        title = Path(group).name[:180]
        volume = dict(title=title, group=group, issues=[])
        report["volumes"].append(volume)
        issues = volume["issues"]
        if any(len(roles.get(role, [])) != 1 for role in ("paper", "answers")):
            issues.append(dict(code="paper_or_answer_missing_or_ambiguous"))
            continue
        try:
            files = {role: dict(path=str(paths[0]), sha=digest_file(batch.folder / paths[0]))
                     for role, paths in roles.items()}
            version = key("volume", VERSION, files)
            directory = batch.work / version
            directory.mkdir(mode=0o700, exist_ok=True)
            volume["work"] = str(directory)
            state = read_json(directory / "state.json", {})
            packet = batch.prepare_paper(title, files, state, directory, group, version)
            issues.extend(packet["issues"])
            if group in targets and targets[group] != version:
                issues.append(dict(code="source_changed_after_assessment"))
                volume["status"] = "source_revision_pending"
                continue
            review_file = directory / "question-review.json"
            review = read_json(review_file, {})
            with journal(batch.conn, batch.actor, batch.id):
                aid = batch.materialize(title, packet, review, directory, version, issues)
                if aid is None:
                    volume["status"] = "question_review_pending"
                    continue
                if group not in targets:
                    targets[group] = version
                    atomic_json(batch.work / "targets.json", targets)
                volume.update(assessment=aid, status="unpublished")
                if not cards.get(group):
                    issues.append(dict(code="no_scans_for_paper"))
                sources = [dict(path=str(path), sha=digest_file(batch.folder / path)) for path in cards.get(group, [])]
                card_file = directory / "card-review.json"
                card_review = read_json(card_file, {})
                exam_plan, unchanged = _plan_responses(batch, aid, directory, sources, card_review, issues)
            volume["unchanged_records"] = unchanged
            if exam_plan:
                exam_plan["sources"] = {f["path"]: f["sha"] for f in [*files.values(), *sources]}
                exam_plan["receipts"] = {str(path): responses.digest(content)
                                         for path, content in ((review_file, review), (card_file, card_review))}
                plan["exams"].append(exam_plan)
                volume.update(preview_records=len(exam_plan["preview"]["records"]),
                              pending_records=sum(row["outcome"] == "pending" for row in exam_plan["preview"]["records"]))
        except (InvalidRequest, StateConflict, documents.IngestionError, OSError, ValueError, TypeError, KeyError) as exc:
            batch.conn.rollback()
            issues.append(dict(code=getattr(exc, "code", "volume_failed"), detail=str(exc)[:240]))
    if plan["exams"]:
        token = key("daily-apply", plan)
        atomic_json(batch.work / "plans" / f"{token}.json", plan)
        report["apply_token"] = token
    atomic_json(batch.work / "report.json", report)
    return dict(batch_id=batch.id, volumes=len(report["volumes"]), preview_records=sum(v.get("preview_records", 0) for v in report["volumes"]),
                issues=len(report["issues"]) + sum(len(v["issues"]) for v in report["volumes"]),
                apply_token=report.get("apply_token"), report=str(batch.work / "report.json"))


def apply_plan(batch, token):
    from .daily_training_cards import _participants, batch_key

    if not token.startswith("daily-apply-") or len(token) != 52 or not all(c in "0123456789abcdef" for c in token[12:]):
        raise InvalidRequest("确认保存需要有效的批次预览标识")
    plan = read_json(batch.work / "plans" / f"{token}.json")
    if not plan or key("daily-apply", plan) != token or plan["binding"] != batch.binding or plan["batch_id"] != batch.id:
        raise StateConflict("批次计划不存在、被改动或属于其他范围")
    result = []
    failed = []
    for exam in plan["exams"]:
        payload, preview = exam["payload"], exam["preview"]
        aid = payload["assessment_id"]
        directory = Path(exam["directory"])
        try:
            for path, sha in exam["sources"].items():
                if not _check_file(batch.folder / path, sha):
                    raise StateConflict("源材料已变化，请重新生成预览")
            for path, sha in exam["receipts"].items():
                if responses.digest(read_json(Path(path), {})) != sha:
                    raise StateConflict("核验回执已变化，请重新生成预览")
            current_roster = _participants(batch.conn, aid, batch.actor["school_id"], batch.scope)
            if responses.digest(current_roster) != exam["roster"]:
                raise StateConflict("考试名单已变化，请重新预览")
            current = responses.assessment(batch.repo, batch.actor, aid)
            if current["grading_status"] == "published":
                raise StateConflict("考试已发布")
            saved = responses.import_answers(batch.repo, batch.actor, dict(
                payload, confirm=True, preview_token=preview["preview_token"]),
                grade_choice_points=True, expected_context=exam["baseline"])
            batch.conn.execute("begin")
            persisted = _effective(batch.conn, aid)
            checkpoints = read_json(directory / "saved.json", {})
            by_pair = {(row["student_id"], row["snapshot_id"]): row for row in payload["records"]}
            verified_assets = set()
            media_root = response_media.root_for_connection(batch.conn)
            for row in preview["records"]:
                pair = row["student_id"], row["snapshot_id"]
                actual = persisted.get(pair)
                expected = dict(batch_id=saved["batch_id"], outcome=row["outcome"],
                                initial_answer=row["raw_answer"], imported_score=row["score"],
                                imported_max_score=row["max_score"], source_asset_id=row["source_asset_id"],
                                answer_version=row["answer_version"])
                if not actual or any(actual[k] != v for k, v in expected.items()):
                    raise StateConflict("作答、证据或判定回读不一致")
                asset_key = (row["source_asset_id"], aid, pair[0])
                if asset_key not in verified_assets:
                    asset = batch.conn.execute(
                        "select png from exam_assets where id=? and assessment_id=? and student_id=? and school_id=?",
                        (*asset_key, batch.actor["school_id"])).fetchone()
                    if not asset or batch_key(
                        "card-daily", aid, pair[0],
                        hashlib.sha256(response_media.read_image(media_root, asset[0])).hexdigest(),
                    ) != asset_key[0]:
                        raise StateConflict("原图回读不一致")
                    verified_assets.add(asset_key)
                checkpoints[key("record", *pair)] = dict(decision=actual["effective_decision_id"],
                                                          batch=saved["batch_id"], record=responses.digest(by_pair[pair]))
            batch.conn.rollback()
            atomic_json(directory / "saved.json", checkpoints)
            result.append(dict(assessment=aid, records=len(by_pair), replay=bool(saved.get("already_saved"))))
        except (InvalidRequest, StateConflict, OSError) as exc:
            batch.conn.rollback()
            failed.append(dict(assessment=aid, detail=str(exc)[:240]))
    output = dict(saved=result, failed=failed, status="unpublished")
    atomic_json(batch.work / f"{token}-readback.json", output)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--class", dest="classes", action="append", required=True, help="班级 ID 或本校唯一全名，可重复")
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--work", type=Path, required=True, help="独立私有批次目录，重试时复用")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", metavar="TOKEN", help="经授权后保存预览，重复执行安全")
    modes.add_argument("--preview-rollback", action="store_true", help="预演撤销当前批次")
    modes.add_argument("--rollback", metavar="TOKEN", help="按已核对的回滚预览撤销当前批次")
    parser.add_argument("--recovery-store", type=Path, help="回滚执行所需的已验证日恢复点目录")
    args = parser.parse_args(argv)
    db, folder, work = args.db.resolve(), args.folder.resolve(), args.work.resolve()
    if not db.is_file() or not folder.is_dir() or work == folder or work.is_relative_to(folder):
        parser.error("请提供已初始化的本机数据库、源目录及源目录之外的私有批次目录")
    try:
        with locked(work):
            if work.stat().st_mode & 0o077:
                raise InvalidRequest("批次目录权限过宽，请使用 0700")
            conn = connect(db)
            try:
                repo = PhysicsRepository(conn)
                actor = repo._require_question_bank_actor(args.actor)
                groups = [dict(row) for row in conn.execute(
                    "select * from class_groups where school_id=? and status='active'", (actor["school_id"],))]
                scope = {}
                for label in args.classes:
                    matches = [group for group in groups if label in {group["id"], group["name"]}]
                    if len(matches) != 1:
                        raise InvalidRequest("班级必须在本校名单中唯一匹配")
                    scope[matches[0]["id"]] = matches[0]
                if len({group["grade"] for group in scope.values()}) != 1:
                    raise InvalidRequest("一次批次请选择同一年级的班级")
                batch = Batch(repo, actor, db, folder, work, [scope[k] for k in sorted(scope)], args.date.isoformat())
                if args.preview_rollback or args.rollback:
                    if args.rollback:
                        from .daily_training_maintenance import Maintenance
                        if args.recovery_store is None or not args.recovery_store.is_dir():
                            raise InvalidRequest("回滚执行需要已验证的日恢复点目录")
                        recovery_root = args.recovery_store.resolve()
                        if not (recovery_root / "maintenance.json").is_file() or db.is_relative_to(recovery_root):
                            raise InvalidRequest("恢复点目录不受管")
                        with locked(recovery_root):
                            if not Maintenance(db, recovery_root).eligible():
                                raise StateConflict("回滚执行需要有效的日恢复点")
                            result = rollback(conn, actor, batch.id, args.rollback)
                    else:
                        result = rollback(conn, actor, batch.id)
                else:
                    if was_rolled_back(conn, (actor["school_id"], actor["id"], batch.id)):
                        raise StateConflict("该批次已经回滚，请使用新批次目录开始")
                    result = run_batch(batch, args.apply)
            finally:
                conn.close()
    except (DomainError, Halt, OSError, ValueError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result.get("failed") else 0
