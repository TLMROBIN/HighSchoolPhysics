"""Scoped HTTP gateway for teacher AI Agents, workflow jobs, and Decision Inbox."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import shutil
import uuid

from . import (
    daily_training_cards,
    document_ingestion,
    document_restructure,
    document_worker,
    exam_video,
    question_bank,
    response_media,
    response_workflow,
    runtime_check,
)
from .errors import InvalidRequest, PermissionDenied, ResourceNotFound, StateConflict
from .repository import dumps, loads

MAX_AGENT_DOC_BYTES = 15 * 1024 * 1024
GUIDE_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "docs" / "agent-user-guide.md"
MCP_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "hsp_agent_mcp.py"
ASSESSMENT_VIDEOS_PATH = re.compile(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/videos")

JOB_STATUSES = (
    "created",
    "ingesting",
    "reviewing_paper",
    "tagging",
    "assessment_ready",
    "grading",
    "awaiting_decisions",
    "ready_to_publish",
    "published",
    "failed",
)

SCOPE_META = (
    ("paper:ingest", "录题与解析", "上传原卷/解析、纠错候选、关联答案并入库"),
    ("bank:tag", "题库打标", "读取题库与标签目录，批量保存三类启用标签"),
    ("assessment:manage", "组卷与建考", "按分值口径组卷并创建未发布考试"),
    ("card:grade", "答题卡批改", "预处理扫描件、上传原图、导入作答与保存无名卡"),
    ("decision:resolve", "待决项裁定", "读取 Decision Inbox、应用批量规则、指派无名卡与确认缺卡"),
    ("assessment:publish", "发布考试（高危）", "允许在教师明确确认后公开发布成绩与错题（默认不勾选）"),
    ("assessment:expand", "扩充考试班级", "预览并确认新增班级"),
    ("assessment:append", "追加已发布作答", "确认补录与受控撤销"),
    ("video:manage", "暂存逐题视频", "将未开放视频绑定至考试题目"),
    ("video:publish", "开放逐题视频", "确认开放、撤下或解绑考试视频"),
)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def require_scope(user, agent_id, scope):
    question_bank.staff(user)
    if not agent_id:
        return
    scopes = set(user.get("_agent_scopes") or question_bank.DEFAULT_AGENT_SCOPES)
    if scope not in scopes:
        raise PermissionDenied(f"缺少 Agent 权限范围：{scope}")


def require_any_scope(user, agent_id, scopes):
    question_bank.staff(user)
    if not agent_id:
        return
    granted = set(user.get("_agent_scopes") or question_bank.DEFAULT_AGENT_SCOPES)
    if not (granted & set(scopes)):
        raise PermissionDenied("缺少 Agent 权限范围（需其一）：" + ", ".join(scopes))


def is_suspected_test_account(display_name, student_no=""):
    name = str(display_name or "").strip()
    sno = str(student_no or "").strip()
    return ("测试" in name) or ("test" in name.lower()) or ("test" in sno.lower())


def _resolve_class_ids(conn, school_id, class_refs):
    if not isinstance(class_refs, list) or not class_refs:
        raise InvalidRequest("请至少提供一个班级 ID 或班级名称")
    rows = [
        dict(r)
        for r in conn.execute(
            "select id,name,grade from class_groups where school_id=? and status='active'",
            (school_id,),
        ).fetchall()
    ]
    resolved = []
    seen = set()
    for ref in class_refs:
        text = str(ref or "").strip()
        matches = [r for r in rows if text in (r["id"], r["name"])]
        if len(matches) != 1:
            raise InvalidRequest(f"班级在本校未唯一匹配：{text}")
        cid = matches[0]["id"]
        if cid not in seen:
            seen.add(cid)
            resolved.append(matches[0])
    return resolved


def _normalize_number_text(value):
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("−", "-").replace("Ω", "").replace("ω", "")
    # Strip trailing unit letters like V, A, s, m, cm, N, kg, etc.
    match = re.match(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*[A-Za-zΩω°℃%]*\s*$", text)
    if not match:
        return None
    return match.group(1)


def _sig_figs(num_text):
    text = num_text.strip().lstrip("+-")
    if not text:
        return 0
    if "." in text:
        int_part, frac_part = text.split(".", 1)
        digits = (int_part.lstrip("0") + frac_part)
        if not int_part.lstrip("0"):
            digits = frac_part.lstrip("0")
        return len(digits)
    return len(text.lstrip("0") or "0")


def _eval_reading_standard(raw_values, targets, max_score):
    raw_values = raw_values if isinstance(raw_values, dict) else {}
    total = Decimal("0")
    notes = []
    for key, spec in targets.items():
        if not isinstance(spec, dict):
            continue
        expected_raw = _normalize_number_text(spec.get("expected"))
        pts = Decimal(str(spec.get("points", 0)))
        tol = Decimal(str(spec.get("tolerance", 0)))
        req_sig = spec.get("require_sig_figs", True) is not False
        if expected_raw is None:
            notes.append(f"{key}:标准值无效(0)")
            continue
        exp_val = Decimal(expected_raw)
        actual_raw = _normalize_number_text(raw_values.get(key))
        if actual_raw is None:
            shown = str(raw_values.get(key) or "空").strip() or "空"
            notes.append(f"{key}={shown}(不符/空,0分)")
            continue
        try:
            act_val = Decimal(actual_raw)
        except InvalidOperation:
            notes.append(f"{key}={actual_raw}(无效数字,0分)")
            continue
        if req_sig and _sig_figs(actual_raw) != _sig_figs(expected_raw):
            notes.append(f"{key}={actual_raw}(有效位数不符,0分)")
            continue
        if abs(act_val - exp_val) <= tol:
            total += pts
            notes.append(f"{key}={actual_raw}(达标,+{pts:g}分)")
        else:
            notes.append(f"{key}={actual_raw}(超差,0分)")
    clamped = max(0.0, min(float(max_score), float(total)))
    return clamped, "；".join(notes)


def _eval_rubric_deduction(item, policy, max_score):
    overrides = policy.get("overrides") if isinstance(policy.get("overrides"), dict) else {}
    sid = item["student_id"]
    if sid in overrides and isinstance(overrides[sid], dict):
        ov = overrides[sid]
        ov_blank = bool(ov.get("answer_blank"))
        ov_score = 0.0 if ov_blank else float(ov.get("score", 0.0))
        return max(0.0, min(float(max_score), ov_score)), ov_blank, str(ov.get("reason") or "教师逐项覆盖")
    if item.get("answer_blank") is True:
        return 0.0, True, str(item.get("reason") or "留空")
    if "base_score" in item and item["base_score"] is not None:
        score = float(item["base_score"])
    else:
        score = float(max_score) - float(item.get("fixed_deductions", 0.0))
    adjustments = policy.get("flag_adjustments") or policy.get("deduct_per_flag") or {}
    applied_notes = []
    for flag in (item.get("flags") or []):
        if flag in adjustments:
            delta = float(adjustments[flag])
            score += delta
            applied_notes.append(f"{flag}:{delta:+g}")
    clamped = max(0.0, min(float(max_score), score))
    base_note = str(item.get("reason") or "").strip()
    detail = "；".join(part for part in (base_note, "规则调整 " + ",".join(applied_notes) if applied_notes else "") if part)
    return clamped, False, detail or "按教师裁定规则落分"


def _assessment_summary(conn, assessment_id):
    total_snapshots = conn.execute(
        "select count(*) from question_version_snapshots where assessment_id=?",
        (assessment_id,),
    ).fetchone()[0]
    graded_students = conn.execute(
        "select count(distinct student_id) from student_responses where assessment_id=?",
        (assessment_id,),
    ).fetchone()[0]
    outcomes = {
        r["outcome"]: r["c"]
        for r in conn.execute(
            "select outcome, count(*) c from student_responses where assessment_id=? group by outcome",
            (assessment_id,),
        ).fetchall()
    }
    open_unmatched = conn.execute(
        "select count(*) from unmatched_answer_cards where assessment_id=? and status='awaiting_student'",
        (assessment_id,),
    ).fetchone()[0]
    open_rules = 0
    if conn.execute("select 1 from sqlite_master where type='table' and name='agent_decision_rules'").fetchone():
        open_rules = conn.execute(
            "select count(*) from agent_decision_rules where assessment_id=? and status='open'",
            (assessment_id,),
        ).fetchone()[0]
    open_reviews = conn.execute(
        """select count(*) from response_review_items rri
           join student_responses sr on sr.id=rri.response_id
           where sr.assessment_id=? and rri.status='open'""",
        (assessment_id,),
    ).fetchone()[0]
    return {
        "total_snapshots": total_snapshots,
        "graded_students": graded_students,
        "outcomes": outcomes,
        "pending_responses": outcomes.get("pending", 0),
        "open_review_items": open_reviews,
        "open_unmatched_cards": open_unmatched,
        "open_policy_rules": open_rules,
    }


def _job_row_to_dict(conn, row):
    data = dict(row)
    data["class_ids"] = loads(data.pop("class_ids_json", "[]"), [])
    data["state"] = loads(data.pop("state_json", "{}"), {})
    if data.get("assessment_id"):
        exists = conn.execute(
            "select grading_status from assessment_sessions where id=?",
            (data["assessment_id"],),
        ).fetchone()
        if exists:
            data["summary"] = _assessment_summary(conn, data["assessment_id"])
            data["summary"]["grading_status"] = exists["grading_status"]
    return data


def _build_decision_inbox(conn, repo, user, assessment_id, base_path=""):
    a = response_workflow.assessment(repo, user, assessment_id)
    summary_stats = _assessment_summary(conn, a["id"])
    total_snapshots = summary_stats["total_snapshots"]

    participants = [
        dict(r)
        for r in conn.execute(
            """select ap.student_id, ap.status, u.display_name, u.student_no,
                      u.class_id, g.name class_name,
                      (select count(*) from student_responses sr
                       where sr.assessment_id=ap.assessment_id and sr.student_id=ap.student_id) as recorded_count
               from assessment_participants ap
               join users u on u.id=ap.student_id
               join class_groups g on g.id=u.class_id
               where ap.assessment_id=? and u.school_id=?
               order by g.name, u.display_name""",
            (a["id"], user["school_id"]),
        ).fetchall()
    ]
    present = [p for p in participants if p["status"] == "present"]
    snaps = {
        r["id"]: dict(r)
        for r in conn.execute(
            "select id, position, points, grading_rule_json from question_version_snapshots where assessment_id=?",
            (a["id"],),
        ).fetchall()
    }

    rules = []
    covered_pairs = set()
    for row in conn.execute(
        """select * from agent_decision_rules
           where assessment_id=? and school_id=? and status='open'
           order by created_at, id""",
        (a["id"], user["school_id"]),
    ).fetchall():
        items = loads(row["items_json"], [])
        for it in items:
            if isinstance(it, dict) and it.get("student_id"):
                covered_pairs.add((it["student_id"], row["snapshot_id"]))
        snap = snaps.get(row["snapshot_id"])
        rules.append({
            "id": row["id"],
            "rule_key": row["rule_key"],
            "snapshot_id": row["snapshot_id"],
            "question_position": snap["position"] if snap else None,
            "max_score": snap["points"] if snap else None,
            "rule_type": row["rule_type"],
            "title": row["title"],
            "description": row["description"],
            "options": loads(row["options_json"], []),
            "item_count": len(items),
            "items": [
                {k: v for k, v in it.items() if k != "token"}
                for it in items[:200]
            ],
            "status": row["status"],
        })

    disputes = []
    for row in conn.execute(
        """select rri.id review_id, rri.category, sr.id response_id, sr.student_id,
                  sr.snapshot_id, sr.raw_answer, sr.final_answer, sr.effective_decision_id,
                  u.display_name student_name, g.name class_name,
                  qvs.position question_number, qvs.points max_score,
                  rd.reason, re.source_asset_id
           from response_review_items rri
           join student_responses sr on sr.id=rri.response_id
           join users u on u.id=sr.student_id
           join class_groups g on g.id=u.class_id
           join question_version_snapshots qvs on qvs.id=sr.snapshot_id
           left join response_decisions rd on rd.id=sr.effective_decision_id
           left join response_evidence re on re.id=rd.evidence_id
           where sr.assessment_id=? and rri.status='open'
           order by qvs.position, g.name, u.display_name""",
        (a["id"],),
    ).fetchall():
        if (row["student_id"], row["snapshot_id"]) in covered_pairs:
            continue
        asset_id = row["source_asset_id"]
        disputes.append({
            "review_id": row["review_id"],
            "response_id": row["response_id"],
            "expected_decision_id": row["effective_decision_id"],
            "student_id": row["student_id"],
            "student_name": row["student_name"],
            "class_name": row["class_name"],
            "snapshot_id": row["snapshot_id"],
            "question_number": row["question_number"],
            "max_score": row["max_score"],
            "raw_answer": row["raw_answer"],
            "final_answer": row["final_answer"],
            "category": row["category"],
            "reason": row["reason"],
            "source_asset_id": asset_id,
            "asset_url": f"{base_path}/api/agent/assessments/{a['id']}/assets/{asset_id}" if asset_id else None,
        })

    unmatched = []
    for row in conn.execute(
        """select id, class_name, source_file, front_page, back_page,
                  detected_name, identity_note, records_json, created_at
           from unmatched_answer_cards
           where assessment_id=? and school_id=? and status='awaiting_student'
           order by class_name, front_page, created_at""",
        (a["id"], user["school_id"]),
    ).fetchall():
        recs = loads(row["records_json"], [])
        class_missing = [
            p for p in present
            if p["class_name"] == row["class_name"] and p["recorded_count"] == 0
        ]
        real_candidates = []
        test_candidates = []
        for p in class_missing:
            item = {
                "student_id": p["student_id"],
                "display_name": p["display_name"],
                "student_no": p["student_no"] or "",
                "class_name": p["class_name"],
            }
            if is_suspected_test_account(p["display_name"], p["student_no"]):
                test_candidates.append(item)
            else:
                real_candidates.append(item)
        summary_recs = [
            {
                "number": r.get("number"),
                "answer": r.get("answer", ""),
                "score": r.get("score"),
                "max_score": r.get("max_score"),
                "supplied_outcome": r.get("supplied_outcome"),
                "marking_note": r.get("marking_note", ""),
            }
            for r in recs
        ]
        unmatched.append({
            "card_id": row["id"],
            "class_name": row["class_name"],
            "source_file": row["source_file"],
            "front_page": row["front_page"],
            "back_page": row["back_page"],
            "detected_name": row["detected_name"],
            "identity_note": row["identity_note"],
            "front_media_url": f"{base_path}/api/agent/unmatched-cards/{row['id']}/media/front",
            "back_media_url": f"{base_path}/api/agent/unmatched-cards/{row['id']}/media/back",
            "records_summary": summary_recs,
            "candidate_students": {
                "real_candidates": real_candidates,
                "test_candidates": test_candidates,
            },
        })

    real_missing = []
    test_missing = []
    for p in present:
        if p["recorded_count"] < total_snapshots:
            entry = {
                "student_id": p["student_id"],
                "display_name": p["display_name"],
                "student_no": p["student_no"] or "",
                "class_name": p["class_name"],
                "recorded_count": p["recorded_count"],
                "expected_count": total_snapshots,
            }
            if is_suspected_test_account(p["display_name"], p["student_no"]):
                test_missing.append(entry)
            else:
                real_missing.append(entry)

    ready_to_publish = (
        a["grading_status"] != "published"
        and summary_stats["pending_responses"] == 0
        and summary_stats["open_review_items"] == 0
        and len(unmatched) == 0
        and len(real_missing) == 0
        and len(test_missing) == 0
        and total_snapshots > 0
        and len(present) > 0
    )

    return {
        "assessment": {
            "id": a["id"],
            "title": a["title"],
            "grading_status": a["grading_status"],
            "total_participants": len(participants),
            "present_participants": len(present),
            "graded_students": summary_stats["graded_students"],
            "total_snapshots": total_snapshots,
        },
        "grade_policy_rules": rules,
        "grade_item_disputes": disputes,
        "unmatched_cards": unmatched,
        "missing_students": {
            "real_students": real_missing,
            "suspected_test_accounts": test_missing,
        },
        "summary": {
            "open_policy_rules": len(rules),
            "open_item_disputes": len(disputes),
            "open_unmatched_cards": len(unmatched),
            "missing_real_students": len(real_missing),
            "missing_test_accounts": len(test_missing),
            "total_pending_responses": summary_stats["pending_responses"],
            "open_review_items": summary_stats["open_review_items"],
            "ready_to_publish": ready_to_publish,
        },
    }


def _health_report(db_path):
    caps = runtime_check.check_runtime_capabilities()
    if db_path:
        caps = [
            runtime_check._database_mineru_api_check(item, db_path)
            if item["capability_id"] == "mineru-api" and item["status"] == "missing_credential"
            else item
            for item in caps
        ]
    try:
        import PIL  # noqa: F401
        pillow_status = "ready"
        pillow_ver = getattr(PIL, "__version__", "")
    except ImportError:
        pillow_status = "missing_dependency"
        pillow_ver = ""
    extras = [
        {"capability_id": "pillow", "label": "Pillow 图像压缩/预处理", "status": pillow_status, "version": pillow_ver},
        {"capability_id": "pdftoppm", "label": "Poppler PDF 切页", "status": "ready" if shutil.which("pdftoppm") else "missing_dependency", "version": ""},
        {"capability_id": "libreoffice", "label": "LibreOffice DOC 转换", "status": "ready" if (shutil.which("soffice") or shutil.which("libreoffice")) else "missing_dependency", "version": ""},
    ]
    return {
        "capabilities": caps + extras,
        "document_ingestion_enabled": os.environ.get("HSP_DOCUMENT_INGESTION_ENABLED", "1") not in ("0", "false", "False"),
        "response_media_external": os.environ.get("HSP_RESPONSE_MEDIA_EXTERNAL", "0") in ("1", "true", "True"),
        "agent_gateway_version": "1.0.0",
    }


def get_api(repo, user, path, params, *, db_path, base_path="", public_origin="", agent_id=None):
    conn = repo.conn
    question_bank.staff(user)
    value = lambda k, default="": (params.get(k) or [default])[0]

    if path == "/api/agent/me":
        scopes = list(user.get("_agent_scopes") or question_bank.DEFAULT_AGENT_SCOPES) if agent_id else list(question_bank.AGENT_SCOPES)
        return {
            "user_id": user["id"],
            "display_name": user["display_name"],
            "role": user["role"],
            "school_id": user["school_id"],
            "agent_token_id": agent_id,
            "agent_token_name": user.get("_agent_token_name") if agent_id else None,
            "scopes": scopes,
            "api_base_url": (public_origin.rstrip("/") + base_path) if public_origin else base_path,
        }

    if path == "/api/agent/health":
        return _health_report(db_path)

    if path == "/api/agent/classes":
        rows = conn.execute(
            "select id,name,grade,status from class_groups where school_id=? and status='active' order by grade,name",
            (user["school_id"],),
        ).fetchall()
        result = []
        for r in rows:
            students = conn.execute(
                "select display_name,student_no from users where school_id=? and class_id=? and role='student' and status='active'",
                (user["school_id"], r["id"]),
            ).fetchall()
            real_count = sum(1 for s in students if not is_suspected_test_account(s["display_name"], s["student_no"]))
            result.append({
                "id": r["id"],
                "name": r["name"],
                "grade": r["grade"],
                "student_count": len(students),
                "real_student_count": real_count,
            })
        return {"classes": result}

    if path == "/api/agent/jobs":
        rows = conn.execute(
            "select * from agent_workflow_jobs where school_id=? and actor_id=? order by updated_at desc, created_at desc limit 20",
            (user["school_id"], user["id"]),
        ).fetchall()
        return {"jobs": [_job_row_to_dict(conn, r) for r in rows]}

    m = re.fullmatch(r"/api/agent/jobs/([A-Za-z0-9_-]{1,96})", path)
    if m:
        row = conn.execute(
            "select * from agent_workflow_jobs where id=? and school_id=? and actor_id=?",
            (m.group(1), user["school_id"], user["id"]),
        ).fetchone()
        if not row:
            raise ResourceNotFound("工作流任务不存在")
        return {"job": _job_row_to_dict(conn, row)}

    if path == "/api/agent/documents/tasks":
        require_scope(user, agent_id, "paper:ingest")
        limit = max(1, min(100, int(value("limit", "25") or 25)))
        cursor = value("cursor") or None
        return document_ingestion.list_tasks(conn, user, limit=limit, cursor=cursor)

    m = re.fullmatch(r"/api/agent/documents/tasks/([A-Za-z0-9_-]{1,96})", path)
    if m:
        require_scope(user, agent_id, "paper:ingest")
        return document_ingestion.get_task(conn, user, m.group(1))

    m = re.fullmatch(r"/api/agent/documents/tasks/([A-Za-z0-9_-]{1,96})/items", path)
    if m:
        require_scope(user, agent_id, "paper:ingest")
        cursor = max(0, int(value("cursor", "0") or 0))
        limit = max(1, min(100, int(value("limit", "50") or 50)))
        return {"items": document_ingestion.get_task_items(conn, user, m.group(1), cursor=cursor, limit=limit)}

    if path == "/api/agent/assessments":
        require_any_scope(user, agent_id, ("assessment:manage", "card:grade", "decision:resolve", "assessment:publish"))
        rows = conn.execute(
            "select id,title,grade,scheduled_at,grading_status,status,created_at from assessment_sessions where school_id=? order by created_at desc limit 50",
            (user["school_id"],),
        ).fetchall()
        items = []
        for r in rows:
            entry = dict(r)
            entry["summary"] = _assessment_summary(conn, r["id"])
            items.append(entry)
        return {"assessments": items}

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})", path)
    if m:
        require_any_scope(user, agent_id, ("assessment:manage", "card:grade", "decision:resolve", "assessment:publish"))
        a = response_workflow.assessment(repo, user, m.group(1))
        snaps = [
            {
                "id": r["id"],
                "position": r["position"],
                "question_id": r["question_id"],
                "points": r["points"],
                "grading_rule": loads(r["grading_rule_json"], {}),
                "answer_json": loads(r["answer_json"], None),
                "stem": r["stem"],
            }
            for r in conn.execute(
                "select id,position,question_id,points,grading_rule_json,answer_json,stem from question_version_snapshots where assessment_id=? order by position",
                (a["id"],),
            ).fetchall()
        ]
        return {
            "assessment": {
                "id": a["id"],
                "title": a["title"],
                "grade": a["grade"],
                "scheduled_at": a["scheduled_at"],
                "grading_status": a["grading_status"],
                "status": a["status"],
                "scope": loads(a["scope_json"], {}),
            },
            "snapshots": snaps,
            "summary": _assessment_summary(conn, a["id"]),
        }

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/roster", path)
    if m:
        require_any_scope(user, agent_id, ("assessment:manage", "card:grade", "decision:resolve"))
        a = response_workflow.assessment(repo, user, m.group(1))
        rows = conn.execute(
            """select ap.student_id, ap.status, u.display_name, u.student_no,
                      u.class_id, g.name class_name,
                      (select count(*) from student_responses sr
                       where sr.assessment_id=ap.assessment_id and sr.student_id=ap.student_id) as recorded_count
               from assessment_participants ap
               join users u on u.id=ap.student_id
               join class_groups g on g.id=u.class_id
               where ap.assessment_id=? and u.school_id=?
               order by g.name, u.display_name""",
            (a["id"], user["school_id"]),
        ).fetchall()
        roster = [
            {
                "student_id": r["student_id"],
                "display_name": r["display_name"],
                "student_no": r["student_no"] or "",
                "class_id": r["class_id"],
                "class_name": r["class_name"],
                "status": r["status"],
                "recorded_count": r["recorded_count"],
                "has_responses": r["recorded_count"] > 0,
                "is_test_account": is_suspected_test_account(r["display_name"], r["student_no"]),
            }
            for r in rows
        ]
        return {"assessment_id": a["id"], "roster": roster}

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/decision-inbox", path)
    if m:
        require_any_scope(user, agent_id, ("decision:resolve", "card:grade"))
        return _build_decision_inbox(conn, repo, user, m.group(1), base_path=base_path)

    m = ASSESSMENT_VIDEOS_PATH.fullmatch(path)
    if m:
        require_any_scope(user, agent_id, ("assessment:manage", "video:manage", "video:publish"))
        _, items = exam_video.groups(repo, user, m.group(1))
        videos = []
        for sid, item in items.items():
            media = item["media"] or {}
            videos.append({"snapshot_id": sid, "snapshot_ids": item["ids"], "number": item["number"],
                           "digest": media.get("digest"), "chapters": loads(media.get("chapters"), []),
                           "published": bool(media.get("published"))})
        return {"assessment_id": m.group(1), "videos": videos}

    raise ResourceNotFound("接口不存在")


def _single_shot_document_upload(conn, user, payload, db_path):
    filename = str(payload.get("filename") or "").strip()
    title = str(payload.get("title") or "").strip()
    role = str(payload.get("role") or "paper").strip()
    b64 = payload.get("data_base64")
    if not filename or not title or role not in ("paper", "answers"):
        raise InvalidRequest("请提供 filename、title 和有效的 role（paper/answers）")
    if not isinstance(b64, str) or not b64:
        raise InvalidRequest("缺少文件内容 data_base64")
    try:
        raw = base64.b64decode(b64, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise InvalidRequest("data_base64 编码无效") from exc
    if not raw or len(raw) > MAX_AGENT_DOC_BYTES:
        raise InvalidRequest("文档大小须在 1 字节到 15MB 之间")

    file_sha = hashlib.sha256(raw).hexdigest()
    req_key = str(payload.get("request_key") or "").strip()
    if not req_key:
        req_key = "agent-" + hashlib.sha256(f"{user['id']}:{role}:{file_sha}:{title}".encode()).hexdigest()[:24]
    root = document_ingestion._store_for_db(db_path).root
    meta = {
        "name": filename,
        "size": len(raw),
        "sha256": file_sha,
        "title": title[:240],
        "role": role,
        "request_key": req_key,
        "import_mode": payload.get("import_mode", "paper"),
        "tagging_policy": payload.get("tagging_policy", "question_bank"),
    }
    if payload.get("original_paper_id"):
        meta["original_paper_id"] = payload["original_paper_id"]

    upload = document_ingestion.create_upload(conn, user, meta, db_path, root)
    uid = upload["upload_id"]
    if upload.get("state") == "uploading":
        chunk_size = upload["chunk_size"]
        received = set(upload.get("received_parts") or [])
        for idx in range(upload["total_parts"]):
            if idx in received:
                continue
            chunk = raw[idx * chunk_size:(idx + 1) * chunk_size]
            document_ingestion.store_upload_part(
                conn,
                user,
                uid,
                {
                    "index": idx,
                    "sha256": hashlib.sha256(chunk).hexdigest(),
                    "data_base64": base64.b64encode(chunk).decode("ascii"),
                },
                db_path,
                root,
            )
    completed = document_ingestion.complete_upload(conn, user, uid, db_path, root)
    task_id = completed.get("task_id") or completed.get("id")
    if payload.get("auto_parse", True) and filename.lower().endswith(".docx") and task_id:
        claimed = document_worker.claim_next_task(db_path, task_id=task_id)
        if claimed is not None:
            document_worker.process_task(claimed, db_path, root)
    task = document_ingestion.get_task(conn, user, task_id) if task_id else completed
    return {"upload_id": uid, "task_id": task_id, "sha256": file_sha, "task": task}


def _apply_decision_rule(conn, repo, user, assessment_id, payload):
    a = response_workflow.assessment(repo, user, assessment_id)
    if a["grading_status"] == "published":
        raise StateConflict("已发布考试不能通过规则批量落分")
    rule_id = str(payload.get("rule_id") or "").strip()
    rule_row = conn.execute(
        "select * from agent_decision_rules where id=? and assessment_id=? and school_id=?",
        (rule_id, a["id"], user["school_id"]),
    ).fetchone()
    if not rule_row:
        raise ResourceNotFound("未找到对应的批量规则记录")
    if rule_row["status"] == "applied":
        return {
            "already_applied": True,
            "rule_id": rule_id,
            "inbox_summary": _build_decision_inbox(conn, repo, user, a["id"])["summary"],
        }

    options = loads(rule_row["options_json"], [])
    items = loads(rule_row["items_json"], [])
    policy = payload.get("policy")
    if policy is None:
        option_key = str(payload.get("option_key") or "").strip()
        policy = next((opt for opt in options if isinstance(opt, dict) and opt.get("key") == option_key), None)
    if not isinstance(policy, dict):
        raise InvalidRequest("请提供有效的 option_key 或自定义 policy 对象")

    mode = str(policy.get("policy_mode") or rule_row["rule_type"]).strip()
    snap_id = rule_row["snapshot_id"]
    snap = conn.execute(
        "select id,position,points,grading_rule_json from question_version_snapshots where id=? and assessment_id=?",
        (snap_id, a["id"]),
    ).fetchone()
    if not snap:
        raise ResourceNotFound("规则关联的题目快照不存在")
    max_score = float(snap["points"] or 0)
    rule_label = str(policy.get("label") or policy.get("key") or mode)[:120]

    applied_count = 0
    batch_id = None

    if mode in ("choice_outcome", "choice_multi_mark"):
        outcome = str(policy.get("outcome") or "wrong").strip()
        if outcome not in ("correct", "wrong", "blank"):
            raise InvalidRequest("选择题批量结果须为 correct/wrong/blank")
        for idx, item in enumerate(items):
            sid = item["student_id"]
            row = conn.execute(
                """select id, outcome, final_answer, effective_decision_id
                   from student_responses
                   where assessment_id=? and student_id=? and snapshot_id=?""",
                (a["id"], sid, snap_id),
            ).fetchone()
            if not row:
                raise StateConflict(f"学生 {sid} 在该题尚无待复核作答")
            ans = str(item.get("answer") if item.get("answer") is not None else row["final_answer"] or "")
            if outcome == "blank":
                ans = ""
            reason = str(item.get("reason") or f"按教师裁定规则「{rule_label}」判定为 {outcome}")[:1000]
            response_workflow.review_or_correct(
                repo,
                user,
                {
                    "response_id": row["id"],
                    "expected_decision_id": row["effective_decision_id"],
                    "answer": ans,
                    "outcome": outcome,
                    "reason_code": "teacher_review",
                    "reason": reason,
                    "request_key": f"drule-{rule_id}-{idx}-{hashlib.sha256(rule_label.encode()).hexdigest()[:8]}"[:95],
                },
                correction=False,
            )
            applied_count += 1
    else:
        records = []
        for idx, item in enumerate(items):
            sid = item["student_id"]
            if mode in ("reading_standard", "reading_tolerance"):
                targets = policy.get("targets") or {}
                score, detail = _eval_reading_standard(item.get("raw_values"), targets, max_score)
                is_blank = False
                reason = f"按规则「{rule_label}」：{detail}"
            elif mode == "rubric_deduction":
                score, is_blank, detail = _eval_rubric_deduction(item, policy, max_score)
                reason = f"按规则「{rule_label}」：{detail}"
            elif mode == "explicit_scores":
                scores_map = {
                    s["student_id"]: s
                    for s in (policy.get("scores") or [])
                    if isinstance(s, dict) and s.get("student_id")
                }
                if sid not in scores_map:
                    raise InvalidRequest(f"explicit_scores 缺少学生 {sid} 的分值")
                spec = scores_map[sid]
                is_blank = bool(spec.get("answer_blank"))
                score = 0.0 if is_blank else float(spec["score"])
                reason = str(spec.get("reason") or f"按规则「{rule_label}」落分")
            else:
                raise InvalidRequest(f"不支持的 policy_mode：{mode}")

            src_asset = item.get("source_asset_id")
            if not src_asset:
                ev = conn.execute(
                    """select re.source_asset_id, re.source_row
                       from student_responses sr
                       join response_decisions rd on rd.id=sr.effective_decision_id
                       join response_evidence re on re.id=rd.evidence_id
                       where sr.assessment_id=? and sr.student_id=? and sr.snapshot_id=?""",
                    (a["id"], sid, snap_id),
                ).fetchone()
                src_asset = ev["source_asset_id"] if ev else None
                src_row = item.get("source_row") or (ev["source_row"] if ev else idx + 1)
            else:
                src_row = item.get("source_row", idx + 1)
            rec = {
                "student_id": sid,
                "snapshot_id": snap_id,
                "source_row": src_row,
                "answer": "",
                "score": float(score),
                "max_score": max_score,
                "reason": reason[:1900],
            }
            if src_asset:
                rec["source_asset_id"] = src_asset
            if is_blank:
                rec["answer_blank"] = True
            records.append(rec)

        req_key = "drule-" + rule_id + "-" + hashlib.sha256(dumps(policy).encode()).hexdigest()[:12]
        import_payload = {
            "assessment_id": a["id"],
            "request_key": req_key[:96],
            "source_type": "answers",
            "source_name": f"Agent 规则批量落分：{rule_row['title'][:60]}",
            "source_reason": f"教师选定规则「{rule_label}」",
            "records": records,
        }
        preview = response_workflow.import_answers(repo, user, import_payload)
        if not preview.get("already_saved"):
            if not preview.get("preview"):
                raise StateConflict("规则落分预览失败")
            pending_in_preview = [r for r in preview["records"] if r["outcome"] == "pending"]
            if pending_in_preview:
                raise StateConflict(f"规则落分后仍有 {len(pending_in_preview)} 条待复核/冲突，已中止")
            saved = response_workflow.import_answers(
                repo,
                user,
                dict(import_payload, confirm=True, preview_token=preview["preview_token"]),
            )
            batch_id = saved.get("batch_id")
        else:
            batch_id = preview.get("batch_id")
        applied_count = len(records)

    conn.execute(
        """update agent_decision_rules
           set status='applied', applied_option_json=?, applied_by=?, applied_at=?, updated_at=?
           where id=?""",
        (dumps(policy), user["id"], _now(), _now(), rule_id),
    )
    repo.audit(
        user["id"],
        "agent_decision_rule_applied",
        "assessment",
        a["id"],
        {"rule_id": rule_id, "mode": mode, "applied_count": applied_count, "batch_id": batch_id},
    )
    conn.commit()
    inbox_summary = _build_decision_inbox(conn, repo, user, a["id"])["summary"]
    return {
        "rule_id": rule_id,
        "applied_count": applied_count,
        "batch_id": batch_id,
        "remaining_pending": inbox_summary["total_pending_responses"],
        "inbox_summary": inbox_summary,
    }


def _check_paper_video_binding(conn, school, digest):
    # Standalone paper playback suppresses a duplicate bound to an exam, even a draft.
    for row in conn.execute("""select distinct series from video_library where
        school_id=? and digest=? and published=1 and series not like 'bank:%'""", (school, digest)):
        if exam_video.verified_paper(conn, school, row["series"]):
            raise StateConflict("该视频同时关联已开放的独立原卷，请先核对原卷视频")


def post_assessment_video(repo, user, aid, payload, *, agent_id=None, handler=None):
    operation = payload.get("operation")
    staging = operation in ("upload", "stage")
    if not staging and operation not in ("publish", "hide", "unbind"):
        raise InvalidRequest("请选择 upload、stage、publish、hide 或 unbind")
    require_scope(user, agent_id, "video:manage" if staging else "video:publish")
    _, items = exam_video.groups(repo, user, aid)
    sid = payload.get("snapshot_id")
    if not isinstance(sid, str) or sid not in items:
        raise InvalidRequest("请选择本次考试的主快照")
    current = items[sid]["media"]
    conn = repo.conn
    if staging:
        if handler is None:
            raise InvalidRequest("暂存视频须以 video/mp4 发送原始文件")
        # Replacing a visible binding would also hide it, which requires video:publish.
        if current and current["published"]:
            raise StateConflict("已有开放视频，请先经授权撤下再替换")
        root = Path(handler.db_path).resolve().parent / "exam-videos"
        digest, chapters_json = exam_video.upload(handler, root, payload.get("quality", "720"))
        conn.execute("begin immediate")
        try:
            _, items = exam_video.groups(repo, user, aid)
            if sid not in items or items[sid]["media"] != current:
                raise StateConflict("视频绑定已变更，请刷新后重试")
            for key in {digest, current["digest"] if current else digest}:
                _check_paper_video_binding(conn, user["school_id"], key)
            conn.execute("""insert into exam_video(snapshot_id,digest,chapters,published,editor) values(?,?,?,0,?)
                on conflict(snapshot_id) do update set digest=excluded.digest,chapters=excluded.chapters,
                    published=0,editor=excluded.editor""", (sid, digest, chapters_json, user["id"]))
            repo.audit(user["id"], "agent_video_staged", "assessment", aid,
                       {"snapshot_id": sid, "digest": digest, "agent_id": agent_id})
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {"snapshot_id": sid, "digest": digest, "chapters": loads(chapters_json, []), "published": False}

    if payload.get("confirm") is not True:
        raise InvalidRequest("开放、撤下或解绑视频须显式传入 confirm: true")
    digest = payload.get("digest")
    if not isinstance(digest, str) or not digest:
        raise InvalidRequest("请提交当前视频 digest")
    conn.execute("begin immediate")
    with conn:
        if operation == "unbind":
            _check_paper_video_binding(conn, user["school_id"], digest)
            changed = conn.execute("delete from exam_video where snapshot_id=? and digest=?", (sid, digest)).rowcount
        else:
            changed = conn.execute("update exam_video set published=?,editor=? where snapshot_id=? and digest=?",
                                   (int(operation == "publish"), user["id"], sid, digest)).rowcount
        if not changed:
            raise StateConflict("视频已更换或解绑，请刷新核对")
        repo.audit(user["id"], "agent_video_" + operation, "assessment", aid,
                   {"snapshot_id": sid, "digest": digest, "agent_id": agent_id})
    return {"snapshot_id": sid, "digest": digest, "published": operation == "publish",
            "bound": operation != "unbind"}


def post_api(repo, user, path, payload, *, db_path, base_path="", agent_id=None):
    conn = repo.conn
    question_bank.staff(user)

    if path == "/api/agent/jobs":
        title = str(payload.get("title") or "").strip()[:240]
        if not title:
            raise InvalidRequest("请填写任务标题 title")
        mode = str(payload.get("mode") or "routine").strip()
        if mode not in ("routine", "formal"):
            raise InvalidRequest("mode 须为 routine 或 formal")
        grade = str(payload.get("grade") or "").strip()[:40]
        scheduled_at = str(payload.get("scheduled_at") or "").strip()[:40]
        raw_classes = payload.get("class_ids") or []
        if raw_classes:
            classes = _resolve_class_ids(conn, user["school_id"], raw_classes)
            class_ids = [c["id"] for c in classes]
            if not grade:
                grade = classes[0]["grade"]
        else:
            class_ids = []
        jid = _new_id("ajob")
        conn.execute(
            """insert into agent_workflow_jobs(
                id,school_id,actor_id,agent_token_id,title,mode,grade,scheduled_at,class_ids_json,status,state_json,created_at,updated_at
               ) values(?,?,?,?,?,?,?,?,?,'created',?,?,?)""",
            (
                jid,
                user["school_id"],
                user["id"],
                agent_id,
                title,
                mode,
                grade,
                scheduled_at,
                dumps(class_ids),
                dumps(payload.get("state") or {}),
                _now(),
                _now(),
            ),
        )
        repo.audit(user["id"], "agent_job_created", "agent_job", jid, {"title": title, "mode": mode})
        conn.commit()
        row = conn.execute("select * from agent_workflow_jobs where id=?", (jid,)).fetchone()
        return {"job": _job_row_to_dict(conn, row)}

    m = re.fullmatch(r"/api/agent/jobs/([A-Za-z0-9_-]{1,96})/update", path)
    if m:
        jid = m.group(1)
        row = conn.execute(
            "select * from agent_workflow_jobs where id=? and school_id=? and actor_id=?",
            (jid, user["school_id"], user["id"]),
        ).fetchone()
        if not row:
            raise ResourceNotFound("工作流任务不存在")
        updates = {}
        if "status" in payload:
            st = str(payload["status"]).strip()
            if st not in JOB_STATUSES:
                raise InvalidRequest(f"无效的任务状态：{st}")
            updates["status"] = st
        for field in ("paper_task_id", "answers_task_id", "paper_id", "assessment_id"):
            if field in payload:
                updates[field] = str(payload[field]).strip() or None
        if "state" in payload and isinstance(payload["state"], dict):
            merged = loads(row["state_json"], {})
            merged.update(payload["state"])
            updates["state_json"] = dumps(merged)
        updates["updated_at"] = _now()
        cols_sql = ", ".join(f"{k}=?" for k in updates)
        conn.execute(f"update agent_workflow_jobs set {cols_sql} where id=?", (*updates.values(), jid))
        conn.commit()
        updated = conn.execute("select * from agent_workflow_jobs where id=?", (jid,)).fetchone()
        return {"job": _job_row_to_dict(conn, updated)}

    if path == "/api/agent/documents/upload":
        require_scope(user, agent_id, "paper:ingest")
        return _single_shot_document_upload(conn, user, payload, db_path)

    m = re.fullmatch(r"/api/agent/documents/items/([A-Za-z0-9_-]{1,96})/save", path)
    if m:
        require_scope(user, agent_id, "paper:ingest")
        return document_ingestion.save_candidate(conn, user, m.group(1), payload)

    m = re.fullmatch(r"/api/agent/documents/tasks/([A-Za-z0-9_-]{1,96})/restructure", path)
    if m:
        require_scope(user, agent_id, "paper:ingest")
        return document_restructure.restructure_candidates(conn, user, m.group(1), payload)

    m = re.fullmatch(r"/api/agent/documents/tasks/([A-Za-z0-9_-]{1,96})/attach-answers", path)
    if m:
        require_scope(user, agent_id, "paper:ingest")
        root = document_ingestion._store_for_db(db_path).root
        return document_ingestion.attach_answers(conn, user, m.group(1), payload, db_path, root, base_path)

    m = re.fullmatch(r"/api/agent/documents/tasks/([A-Za-z0-9_-]{1,96})/confirm-review", path)
    if m:
        require_scope(user, agent_id, "paper:ingest")
        return document_ingestion.confirm_paper_review(conn, user, m.group(1), payload)

    m = re.fullmatch(r"/api/agent/documents/tasks/([A-Za-z0-9_-]{1,96})/confirm", path)
    if m:
        require_scope(user, agent_id, "paper:ingest")
        return document_ingestion.confirm_candidates(conn, user, m.group(1), payload)

    if path == "/api/agent/papers":
        require_scope(user, agent_id, "assessment:manage")
        title = str(payload.get("title") or "").strip()[:240]
        source = str(payload.get("source") or "Agent 导入").strip()[:120]
        items = payload.get("items")
        if not title or not isinstance(items, list) or not items:
            raise InvalidRequest("请填写试卷标题 title 与题目列表 items")
        clean_items = []
        for entry in items:
            if not isinstance(entry, dict) or not entry.get("question_id"):
                raise InvalidRequest("每道题目需包含 question_id")
            q = question_bank.question(repo, user, entry["question_id"])
            pts = entry.get("points", 0)
            if isinstance(pts, bool) or not isinstance(pts, (int, float)) or not math.isfinite(pts) or pts < 0:
                raise InvalidRequest("题目分值须为非负数")
            clean_items.append({"question_id": q["id"], "points": pts})
        assembled = repo.assemble_paper(user["id"], title, source, clean_items)
        paper_obj = assembled.get("paper") if isinstance(assembled, dict) else {}
        return {"id": paper_obj.get("id") if isinstance(paper_obj, dict) else None, **assembled}

    if path == "/api/agent/assessments":
        require_scope(user, agent_id, "assessment:manage")
        paper_id = str(payload.get("paper_id") or "").strip()
        title = str(payload.get("title") or "").strip()[:240]
        if not paper_id or not title:
            raise InvalidRequest("请提供 paper_id 与 title")
        classes = _resolve_class_ids(conn, user["school_id"], payload.get("class_ids") or [])
        class_ids = [c["id"] for c in classes]
        grade = str(payload.get("grade") or classes[0]["grade"]).strip()
        scheduled_at = str(payload.get("scheduled_at") or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()
        term = str(payload.get("term") or "").strip()
        created = repo.create_assessment_from_paper(
            user["id"],
            paper_id,
            class_ids[0],
            title,
            term,
            grade,
            scheduled_at,
            class_ids=class_ids,
        )
        aid = created["assessment"]["id"] if isinstance(created.get("assessment"), dict) else created.get("id")
        snaps = [
            {
                "id": r["id"],
                "position": r["position"],
                "question_id": r["question_id"],
                "points": r["points"],
                "grading_rule": loads(r["grading_rule_json"], {}),
            }
            for r in conn.execute(
                "select id,position,question_id,points,grading_rule_json from question_version_snapshots where assessment_id=? order by position",
                (aid,),
            ).fetchall()
        ]
        return {"assessment": created.get("assessment", created), "snapshots": snaps}

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/cards/preprocess", path)
    if m:
        require_scope(user, agent_id, "card:grade")
        response_workflow.assessment(repo, user, m.group(1))
        b64 = payload.get("data_base64")
        filename = str(payload.get("filename") or "cards.pdf").strip()
        if not isinstance(b64, str) or not b64:
            raise InvalidRequest("缺少扫描文件内容 data_base64")
        try:
            raw = base64.b64decode(b64, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise InvalidRequest("data_base64 编码无效") from exc
        pages = daily_training_cards.preprocess_card_pages(raw, filename)
        return {"filename": filename, "page_count": len(pages), "pages": pages}

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/assets", path)
    if m:
        require_scope(user, agent_id, "card:grade")
        a = response_workflow.assessment(repo, user, m.group(1))
        student_id = str(payload.get("student_id") or "").strip()
        student = conn.execute(
            """select u.id from users u
               join assessment_participants ap on ap.student_id=u.id and ap.assessment_id=?
               where u.id=? and u.school_id=? and u.status='active'""",
            (a["id"], student_id, user["school_id"]),
        ).fetchone()
        if not student:
            raise InvalidRequest("学生不属于本次考试参试范围")
        image_bytes, mime_type = response_workflow._decode_card_image(payload.get("image_base64"), "答题卡")
        sha = hashlib.sha256(image_bytes).hexdigest()
        asset_id = "card-agent-" + sha[:24] + "-" + student_id[-8:]
        media_root = response_media.write_root(conn)
        ref = response_media.write_image(media_root, image_bytes)
        conn.execute(
            "insert or ignore into exam_assets(id,school_id,assessment_id,student_id,png) values(?,?,?,?,?)",
            (asset_id, user["school_id"], a["id"], student_id, ref),
        )
        conn.commit()
        return {"asset_id": asset_id, "sha256": sha, "bytes": len(image_bytes), "mime_type": mime_type}

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/classes/expand", path)
    if m:
        require_scope(user, agent_id, "assessment:expand")
        return response_workflow.expand_classes(repo, user, dict(payload, assessment_id=m.group(1)),
                                                require_preview=True)

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/responses/import", path)
    if m:
        require_scope(user, agent_id, "card:grade")
        body = dict(payload, assessment_id=m.group(1))
        append = body.get("append") is True
        if append:
            require_scope(user, agent_id, "assessment:append")
            if body.get("append_reviews"):
                raise PermissionDenied("待确认作答须由教师通过考试详情复核")
        return response_workflow.import_answers(repo, user, body, allow_append=append)

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/responses/append-rollback", path)
    if m:
        require_scope(user, agent_id, "assessment:append")
        token = None
        if payload.get("confirm") is True:
            token = payload.get("preview_token")
            if not isinstance(token, str) or not token:
                raise InvalidRequest("确认撤销前须先获取预览标识")
        return response_workflow.rollback_append(repo, user, {
            "assessment_id": m.group(1), "batch_id": payload.get("batch_id"), "rollback_token": token,
        })

    m = ASSESSMENT_VIDEOS_PATH.fullmatch(path)
    if m:
        return post_assessment_video(repo, user, m.group(1), payload, agent_id=agent_id)

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/unmatched-cards", path)
    if m:
        require_scope(user, agent_id, "card:grade")
        body = dict(payload, operation="save", assessment_id=m.group(1))
        return response_workflow.unmatched_cards(repo, user, body)

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/decision-rules", path)
    if m:
        require_scope(user, agent_id, "decision:resolve")
        a = response_workflow.assessment(repo, user, m.group(1))
        rule_key = str(payload.get("rule_key") or "").strip()[:100]
        snapshot_id = str(payload.get("snapshot_id") or "").strip()
        rule_type = str(payload.get("rule_type") or "custom").strip()
        title = str(payload.get("title") or "").strip()[:240]
        description = str(payload.get("description") or "").strip()[:1000]
        options = payload.get("options") if isinstance(payload.get("options"), list) else []
        items = payload.get("items") if isinstance(payload.get("items"), list) else []
        if not rule_key or not snapshot_id or not title or not items:
            raise InvalidRequest("请提供 rule_key、snapshot_id、title 与 items")
        if rule_type not in ("reading_tolerance", "rubric_deduction", "choice_multi_mark", "custom"):
            raise InvalidRequest("无效的 rule_type")
        if not conn.execute(
            "select 1 from question_version_snapshots where id=? and assessment_id=?",
            (snapshot_id, a["id"]),
        ).fetchone():
            raise ResourceNotFound("题目快照不属于本次考试")
        existing = conn.execute(
            "select id,status from agent_decision_rules where assessment_id=? and rule_key=?",
            (a["id"], rule_key),
        ).fetchone()
        if existing:
            if existing["status"] == "applied":
                raise StateConflict("该规则已落分应用，如需调整请使用新 rule_key")
            conn.execute(
                """update agent_decision_rules
                   set snapshot_id=?,rule_type=?,title=?,description=?,options_json=?,items_json=?,status='open',updated_at=?
                   where id=?""",
                (snapshot_id, rule_type, title, description, dumps(options), dumps(items), _now(), existing["id"]),
            )
            rule_id = existing["id"]
        else:
            rule_id = _new_id("drule")
            conn.execute(
                """insert into agent_decision_rules(
                    id,school_id,assessment_id,snapshot_id,rule_key,rule_type,title,description,options_json,items_json,status,created_at,updated_at
                   ) values(?,?,?,?,?,?,?,?,?,?,'open',?,?)""",
                (rule_id, user["school_id"], a["id"], snapshot_id, rule_key, rule_type, title, description, dumps(options), dumps(items), _now(), _now()),
            )
        conn.commit()
        return {"rule_id": rule_id, "rule_key": rule_key, "item_count": len(items), "status": "open"}

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/decisions/apply-rule", path)
    if m:
        require_scope(user, agent_id, "decision:resolve")
        return _apply_decision_rule(conn, repo, user, m.group(1), payload)

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/decisions/review", path)
    if m:
        require_scope(user, agent_id, "decision:resolve")
        if isinstance(payload.get("records"), list):
            return response_workflow.review_batch(repo, user, dict(payload, assessment_id=m.group(1)))
        return response_workflow.review_or_correct(repo, user, payload, correction=bool(payload.get("correction")))

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/unmatched-cards/assign", path)
    if m:
        require_scope(user, agent_id, "decision:resolve")
        return response_workflow.unmatched_cards(
            repo,
            user,
            {
                "operation": "assign",
                "card_id": payload.get("card_id"),
                "student_id": payload.get("student_id"),
            },
        )

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/missing-students/confirm", path)
    if m:
        require_scope(user, agent_id, "decision:resolve")
        body = dict(payload, assessment_id=m.group(1))
        if "student_ids" not in body and "student_id" in body:
            body["student_ids"] = [body["student_id"]]
        return response_workflow.confirm_missing_students(repo, user, body)

    m = re.fullmatch(r"/api/agent/assessments/([A-Za-z0-9_-]{1,96})/publish", path)
    if m:
        require_scope(user, agent_id, "assessment:publish")
        if payload.get("confirm") is not True:
            raise InvalidRequest("发布考试必须显式传入 confirm: true")
        return response_workflow.publish(repo, user, {"assessment_id": m.group(1)})

    raise ResourceNotFound("接口不存在")


def render_guide_markdown(base_url):
    template = GUIDE_TEMPLATE_PATH.read_text(encoding="utf-8")
    return template.replace("{{BASE_URL}}", base_url.rstrip("/"))


def read_mcp_script():
    return MCP_SCRIPT_PATH.read_text(encoding="utf-8")


def hub_page(user, live_base_url):
    question_bank.staff(user)
    from .teacher_workspace import navigation

    base_esc = html.escape(live_base_url.rstrip("/"), quote=True)
    scope_boxes = []
    default_checked = set(question_bank.FULL_WORKFLOW_SCOPES)
    for scope, label, desc in SCOPE_META:
        checked = " checked" if scope in default_checked else ""
        scope_boxes.append(
            f'<label class="agent-scope-item">'
            f'<input type="checkbox" name="scopes" value="{html.escape(scope, quote=True)}"{checked}>'
            f'<span><strong>{html.escape(label)}</strong>（<code>{html.escape(scope)}</code>）'
            f'<small>{html.escape(desc)}</small></span>'
            f'</label>'
        )
    scopes_html = "".join(scope_boxes)
    return f'''<div class="agent-hub-page" data-agent-hub data-live-base-url="{base_esc}">
  {navigation('agent')}
  <section class="agent-hub-hero">
    <div class="agent-hub-hero-text">
      <h1>AI Agent 接入中心</h1>
      <p>创建权限受控的 Bearer 凭证，下载自带本校部署地址的操作指南，直接把试卷与答题卡文件夹交给 WorkBuddy 等 AI 助手自动完成录题、打标、建考、批改与待决汇总。</p>
      <div class="agent-hub-downloads">
        <a class="agent-btn-primary" href="/agent-hub/guide.md">下载给 Agent 的使用指南 (.md)</a>
        <a class="agent-btn-secondary" href="/agent-hub/mcp-server.py">下载零依赖 MCP Server (.py)</a>
        <a class="agent-btn-secondary" href="/question-bank/agent-guide">查看旧版标签接口说明</a>
      </div>
    </div>
  </section>

  <ol class="agent-hub-steps">
    <li class="agent-hub-step-card"><h2>1. 下载操作指南</h2><p>点击上方按钮下载 <code>HighSchoolPhysics-Agent-Guide.md</code>，文件中已自动填入当前系统地址。</p></li>
    <li class="agent-hub-step-card"><h2>2. 创建受控凭证</h2><p>默认勾选全流程 5 项权限，不勾选「发布考试」，避免 AI 擅自发布成绩。</p></li>
    <li class="agent-hub-step-card"><h2>3. 丢给 WorkBuddy</h2><p>把文件夹、指南和凭证发给 AI；完成后您只需一句话确认评分口径、无名卡和缺考名单。</p></li>
  </ol>

  <section class="agent-hub-section" aria-labelledby="agent-create-heading">
    <h2 id="agent-create-heading">创建 Agent 接入凭证</h2>
    <p class="agent-hub-hint">凭证绑定当前教师账号与学校，最长有效期 90 天。创建后仅显示一次，请妥善保存。</p>
    <div class="agent-presets">
      <button type="button" class="agent-btn-secondary" data-agent-preset="full">日常录题+打标+批改全流程（推荐）</button>
      <button type="button" class="agent-btn-secondary" data-agent-preset="tag">仅题库打标</button>
    </div>
    <form data-agent-token-form aria-labelledby="agent-create-heading">
      <div class="agent-form-row">
        <div class="agent-field">
          <label for="agent-token-name">Agent 名称</label>
          <input id="agent-token-name" name="name" type="text" required maxlength="100" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" aria-describedby="agent-name-help">
          <small id="agent-name-help">例如：WorkBuddy-高三物理</small>
        </div>
        <div class="agent-field">
          <label for="agent-token-days">有效天数（1—90）</label>
          <input id="agent-token-days" name="days" type="number" min="1" max="90" value="30" required>
        </div>
      </div>
      <fieldset class="agent-scopes-fieldset">
        <legend>允许的权限范围</legend>
        <div class="agent-scope-list">{scopes_html}</div>
      </fieldset>
      <button type="submit" class="agent-btn-primary">创建接入凭证</button>
    </form>
    <p class="agent-status-text" data-agent-status role="status" aria-live="polite"></p>
    <div data-agent-token-result></div>
  </section>

  <section class="agent-hub-section" aria-labelledby="agent-tokens-heading">
    <h2 id="agent-tokens-heading">已创建的凭证</h2>
    <div data-agent-tokens><p class="agent-hub-hint">正在加载凭证列表…</p></div>
  </section>

  <section class="agent-hub-section" aria-labelledby="agent-jobs-heading">
    <h2 id="agent-jobs-heading">最近的工作流任务</h2>
    <div data-agent-jobs><p class="agent-hub-hint">正在加载工作流任务…</p></div>
  </section>

  <section class="agent-hub-section" aria-labelledby="agent-endpoint-heading">
    <h2 id="agent-endpoint-heading">部署地址与 MCP 配置参考</h2>
    <p class="agent-hub-hint">如您的客户端支持 MCP，可将下载的 <code>hsp_agent_mcp.py</code> 按下方配置接入：</p>
    <pre class="agent-endpoint-pre" role="region" aria-labelledby="agent-endpoint-heading" tabindex="0"><code>{{
  "mcpServers": {{
    "highschool-physics": {{
      "command": "python3",
      "args": ["/path/to/hsp_agent_mcp.py"],
      "env": {{
        "HSP_BASE_URL": "{base_esc}",
        "HSP_AGENT_TOKEN": "&lt;YOUR_AGENT_TOKEN&gt;"
      }}
    }}
  }}
}}</code></pre>
  </section>
</div>'''
