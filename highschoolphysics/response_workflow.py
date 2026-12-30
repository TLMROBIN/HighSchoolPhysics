"""Auditable outcome imports, review, publication and correction.

student_responses.outcome/final_answer are the effective projection. Evidence
and decisions are append-only; published initial_answer and snapshots stay fixed.
"""
import base64
import csv
from collections import defaultdict
import hashlib
import io
import json
import math
from pathlib import Path
import uuid
from datetime import datetime, timezone

from . import response_media
from .db import _execute_sqlite_script, _ensure_column
from .errors import InvalidRequest, PermissionDenied, StateConflict
from .outcomes import VERSION, decide
from .question_content import snapshot_content, snapshot_contents_bulk
from .repository import dumps, loads


OUTCOMES = {"correct", "wrong", "blank", "pending"}
UNREADABLE_ANSWER = "未作答或难以识别"
CSV_OUTCOMES = {"正确": "correct", "错误": "wrong", "空白": "blank", "待确认": "pending", "": None}


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def identifier(prefix):
    return prefix + "-" + uuid.uuid4().hex


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def migrate(conn):
    from .exam_workflow import migrate as migrate_exam
    current = conn.execute("select version from app_schema_migrations where feature='response_evidence'").fetchone()
    if current:
        if current[0] != 14:
            raise StateConflict("不支持的作答证据版本")
        migrate_exam(conn)
        _migrate_unmatched_answer_cards(conn)
        _migrate_choice_statistics(conn)
        return
    conn.commit()
    conn.execute("begin immediate")
    try:
        # Recheck under the migration lock.
        if conn.execute("select 1 from app_schema_migrations where feature='response_evidence'").fetchone():
            conn.rollback()
            return
        _execute_sqlite_script(conn, (Path(__file__).parent / "migrations/v14_response_evidence.sql").read_text())
        for definition in ("effective_decision_id text references response_decisions(id)", "effective_from text"):
            _ensure_column(conn, "student_responses", definition)
        _ensure_column(conn, "wrong_questions", "is_active integer not null default 1")
        for r in conn.execute("select * from student_responses").fetchall():
            eid, did = identifier("evidence"), identifier("decision")
            original = r["initial_answer"] if r["initial_answer"] is not None else r["final_answer"] or ""
            conn.execute("""insert into response_evidence(id,response_id,raw_answer,normalized_answer,
                         extraction_method,created_at) values(?,?,?,?,?,?)""",
                         (eid,r["id"],r["raw_answer"],original,"legacy",r["created_at"]))
            conn.execute("""insert into response_decisions(id,response_id,evidence_id,outcome,answer,
                         proposed_outcome,method,rule_version,answer_version,reason_code,reason,created_at)
                         values(?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (did,r["id"],eid,r["outcome"],r["final_answer"] or original,r["outcome"],
                          "legacy","legacy",r["snapshot_id"],"legacy","历史已确认记录；来源元数据未补造",r["created_at"]))
            conn.execute("update student_responses set effective_decision_id=? where id=?",(did,r["id"]))
        conn.execute("insert into app_schema_migrations(feature,version) values('response_evidence',14)")
        if conn.execute("pragma foreign_key_check").fetchall():
            raise StateConflict("作答证据迁移外键核验失败")
        conn.commit()
        migrate_exam(conn)
        _migrate_unmatched_answer_cards(conn)
        _migrate_choice_statistics(conn)
    except Exception:
        conn.rollback()
        raise


def _migrate_unmatched_answer_cards(conn):
    current = conn.execute(
        "select version from app_schema_migrations where feature='unmatched_answer_cards'"
    ).fetchone()
    if current:
        if current[0] != 1:
            raise StateConflict("不支持的待匹配答题卡版本")
        return
    conn.commit()
    conn.execute("begin immediate")
    try:
        current = conn.execute(
            "select version from app_schema_migrations where feature='unmatched_answer_cards'"
        ).fetchone()
        if current:
            if current[0] != 1:
                raise StateConflict("不支持的待匹配答题卡版本")
            conn.commit()
            return
        migration = Path(__file__).with_name("migrations") / "v15_unmatched_answer_cards.sql"
        _execute_sqlite_script(conn, migration.read_text(encoding="utf-8"))
        if conn.execute("pragma foreign_key_check").fetchall():
            raise StateConflict("待匹配答题卡迁移外键核验失败")
        conn.execute(
            "insert into app_schema_migrations(feature,version) values('unmatched_answer_cards',1)"
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _migrate_choice_statistics(conn):
    """Audited policy correction; answer evidence and published snapshots stay fixed."""
    feature = 'uniform_multiple_choice_statistics'
    if conn.execute('select 1 from app_schema_migrations where feature=?', (feature,)).fetchone():
        return
    conn.commit()
    conn.execute('begin immediate')
    try:
        if conn.execute('select 1 from app_schema_migrations where feature=?', (feature,)).fetchone():
            conn.rollback()
            return
        for row in conn.execute("select * from assessment_sessions where grading_status='published'").fetchall():
            if not any(loads(s[0], {}).get('type') == 'multiple_choice' for s in conn.execute(
                    'select grading_rule_json from question_version_snapshots where assessment_id=?', (row['id'],))):
                continue
            scope = loads(row['scope_json'], {})
            previous = scope.get('choice_rate_policy')
            scope['choice_rate_policy'] = 'full_half_zero'
            conn.execute('update assessment_sessions set scope_json=? where id=?', (dumps(scope), row['id']))
            conn.execute("""insert into audit_events(id,school_id,actor_id,action,resource_type,resource_id,detail_json)
                values(?,?,null,'choice_statistics_corrected','assessment',?,?)""",
                (identifier('audit'), row['school_id'], row['id'], dumps(dict(
                    previous_policy=previous, policy='full_half_zero',
                    reason='教师要求统一已发布考试：全对1、非空漏选且无错选0.5、错选及空白0；未知和待确认不推断',
                    rule_version=feature))))
        conn.execute('insert into app_schema_migrations(feature,version) values(?,1)', (feature,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def assessment(repo, user, aid):
    if user["role"] not in ("teacher", "admin"):
        raise PermissionDenied("需要教师身份")
    result = repo.assessment_detail(user["id"], aid, operation="grade")
    if result["school_id"] != user["school_id"]:
        raise PermissionDenied("不可跨学校操作")
    return result


def assessment_snapshot_inputs(conn, aid):
    snapshots = [dict(r) for r in conn.execute(
        "select * from question_version_snapshots where assessment_id=? order by id", (aid,))]
    content = snapshot_contents_bulk(conn, [s["id"] for s in snapshots])
    return snapshots, content


def context_hash(conn, aid, *, include_roster_state=False, snapshot_inputs=None):
    if snapshot_inputs is None:
        snapshot_inputs = assessment_snapshot_inputs(conn, aid)
    snapshots, content = snapshot_inputs
    roster_fields = ",u.class_id,u.status" if include_roster_state else ""
    return digest({
        "decision_rule_version": VERSION,
        "assessment": [dict(r) for r in conn.execute("select id,grading_status from assessment_sessions where id=?",(aid,))],
        "participants": [dict(r) for r in conn.execute(f"""select p.student_id,p.status,u.username,u.display_name,u.student_no{roster_fields}
                            from assessment_participants p join users u on u.id=p.student_id
                            where p.assessment_id=? order by p.student_id""",(aid,))],
        "snapshots": snapshots,
        "bindings": [dict(r) for r in conn.execute("""select b.* from snapshot_content_bindings b join
                            question_version_snapshots s on s.id=b.snapshot_id where s.assessment_id=? order by b.snapshot_id""",(aid,))],
        "content": [content.get(s["id"]) for s in snapshots],
        "responses": [dict(r) for r in conn.execute("select id,effective_decision_id,outcome,final_answer from student_responses where assessment_id=? order by id",(aid,))],
    })


def set_choice_rate_policy(repo, user, aid, policy, reason):
    """Set an explicit exam statistics policy without inventing choice points."""
    if policy != 'full_half_zero' or not str(reason).strip():
        raise InvalidRequest('请选择明确的多选统计口径并填写依据')
    conn = repo.conn
    conn.execute('begin immediate')
    try:
        a = assessment(repo, user, aid)
        if a['grading_status'] == 'published':
            raise StateConflict('已发布考试不可修改统计口径')
        scope = loads(a.get('scope_json'), {})
        scope['choice_rate_policy'] = policy
        conn.execute('update assessment_sessions set scope_json=? where id=?', (dumps(scope), aid))
        _audit(conn, user, 'choice_rate_policy_set', aid, dict(policy=policy, reason=str(reason)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def snapshot_decision(conn, s, school_id, answer):
    content = snapshot_content(conn, s["id"], school_id)
    rule, options = loads(s["grading_rule_json"], {}), loads(s["options_json"], {})
    result = decide(rule, answer, options, verified=content is None or content["answer_state"] == "verified")
    result["answer_version"] = snapshot_answer_version(s, content)
    return result


def snapshot_answer_version(snapshot, content):
    return digest([snapshot["id"], snapshot["grading_rule_json"], snapshot["options_json"], content])


def append_candidates(conn, exam):
    class_ids = set(loads(exam.get("scope_json"), {}).get("class_ids", [])) | {exam["class_id"]}
    return [dict(row) for row in conn.execute("""select u.id,u.display_name,u.class_id,u.username,u.student_no,
        c.name class_name,p.status participant_status
        from users u left join class_groups c on c.id=u.class_id
        left join assessment_participants p on p.student_id=u.id and p.assessment_id=?
        where u.school_id=? and u.role='student' and u.status='active'
        and (p.student_id is not null or (c.school_id=u.school_id and c.status='active'))
        order by u.id""", (exam["id"], exam["school_id"]))
        if row["participant_status"] is not None or row["class_id"] in class_ids]


def _validate_append(conn, exam, records, candidates, snapshots):
    roster = {row["id"]: row for row in candidates}
    existing = {row[0] for row in conn.execute(
        "select distinct student_id from student_responses where assessment_id=?", (exam["id"],))}
    counts = defaultdict(int)
    for row in records:
        counts[row["student_id"]] += 1
    for sid, count in counts.items():
        name, prior = roster[sid]["display_name"], roster[sid]["participant_status"]
        if sid in existing:
            raise StateConflict(f"{name}已有首次作答。请移除该生全部记录，已有结果通过「结果更正」处理。")
        if prior not in (None, "present", "absent", "not_submitted"):
            raise StateConflict(f"{name}的参试状态不允许追加，请先核对考试名单。")
        if count != len(snapshots):
            raise StateConflict(f"{name}缺少{len(snapshots) - count}条作答，须补齐全部小问后追加。")
    return [{"student_id": sid, "student_name": roster[sid]["display_name"],
             "previous_status": roster[sid]["participant_status"]} for sid in counts]


def _prepare(repo, user, p, trusted_scan=False, grade_choice_points=False, *, a=None, snapshot_inputs=None,
             append_roster=None):
    if a is None:
        a = assessment(repo, user, p["assessment_id"])
    if a["grading_status"] == "published" and append_roster is None:
        raise StateConflict("已发布的首次作答不可覆盖；请使用结果更正")
    source_type = p.get("source_type", "answers")
    if source_type not in ("answers", "external"):
        raise InvalidRequest("请选择导入学生答案或已核对结果")
    source_name = str(p.get("source_name") or "教师 CSV 录入").strip()[:240]
    source_reason = str(p.get("source_reason") or "").strip()[:2000]
    if source_type == "external" and (not source_reason or not p.get("source_name")):
        raise InvalidRequest("外部结果需要填写来源名称和核对依据")
    if "records" in p:
        raw_rows = p["records"]
        if not isinstance(raw_rows,list):
            raise InvalidRequest("records 必须是作答列表")
    else:
        reader = csv.DictReader(io.StringIO(str(p.get("csv", "")).lstrip("\ufeff")))
        aliases = {'学生姓名':'学生','姓名':'学生','学生答案':'作答','答案':'作答','得分情况':'得分'}
        headers = [aliases.get(str(h).strip(),str(h).strip()) for h in (reader.fieldnames or [])]
        if len(headers) != len(set(headers)) or not {'学生','题号'}.issubset(headers) or not ({'作答','得分'} & set(headers)):
            raise InvalidRequest('表格列名需包含：学生姓名,题号,学生答案,得分；可附加满分、班级、结果')
        reader.fieldnames = headers
        raw_rows = []
        for line,row in enumerate(reader,2):
            if None in row or any(value is None for value in row.values()):
                raise InvalidRequest('第 %s 行有缺失/多余单元格' % line)
            outcome = str(row.get('结果','')).strip()
            if outcome not in CSV_OUTCOMES:
                raise InvalidRequest('第 %s 行结果必须为正确、错误、空白或待确认' % line)
            record = dict(student=row['学生'],number=row['题号'],answer=row.get('作答',''),
                          class_name=row.get('班级',''),supplied_outcome=CSV_OUTCOMES[outcome],source_row=line)
            if str(row.get('得分','')).strip(): record['score']=row['得分']
            if str(row.get('满分','')).strip(): record['max_score']=row['满分']
            raw_rows.append(record)
    if 'records' not in p and source_type=='answers' and any(row.get('supplied_outcome') for row in raw_rows):
        source_type='external';source_reason='教师表格中提供的结果；系统与标准答案核对，冲突项须复核'
    if not raw_rows or len(raw_rows)>30000:
        raise InvalidRequest("请提供 1—30000 条作答记录")
    conn=repo.conn
    students=append_roster if append_roster is not None else [dict(r) for r in conn.execute("""select u.* from users u join assessment_participants p
                    on p.student_id=u.id where p.assessment_id=? and p.status='present' and u.school_id=?""",
                    (a["id"],user["school_id"]))]
    snapshots, contents = snapshot_inputs if snapshot_inputs is not None else assessment_snapshot_inputs(conn, a["id"])
    metadata = {r["id"]: r for r in conn.execute(
        """select q.id,q.original_question_number,q.bank_type from questions q
           where q.id in (select question_id from question_version_snapshots where assessment_id=?)""", (a["id"],))}
    by_id, by_position, by_paper_number = {}, defaultdict(list), defaultdict(list)
    for item in snapshots:
        content = contents.get(item["id"])
        if content is not None and content["school_id"] != user["school_id"]:
            content = None
        original = metadata[item["question_id"]]["original_question_number"]
        paper_number = str((content or {}).get("document", {}).get("number") or original or item["position"])
        paper_number += str((content or {}).get("child_label") or "")
        rule, options = loads(item["grading_rule_json"], {}), loads(item["options_json"], {})
        inputs = item, content, rule, options, snapshot_answer_version(item, content)
        by_id[item["id"]] = [inputs]
        by_position[str(item["position"])].append(inputs)
        by_paper_number[paper_number].append(inputs)
    assets = {}
    prepared=[]
    seen=set()
    for index,row in enumerate(raw_rows,1):
        if isinstance(row,dict) and not trusted_scan:
            row={**row,'extraction_method':'agent_import' if 'records' in p else 'manual_import','extraction_confidence':None}
        if isinstance(row,dict) and 'answer' not in row and row.get('score') is not None:
            row={**row,'answer':''}
        if not isinstance(row,dict) or not isinstance(row.get("answer"),str):
            raise InvalidRequest("第 %s 条缺少原始答案；仅得分记录需提供 score" % index)
        label = str(row.get("student_id") or row.get("student") or "").strip()
        matches=[u for u in students if label in (u["id"],u["username"],u["display_name"],u["student_no"])]
        if row.get('class_name'):
            matches=[u for u in matches if conn.execute('select 1 from class_groups where id=? and name=?',
                     (u['class_id'],str(row['class_name']).strip())).fetchone()]
        if len(matches)!=1:
            raise InvalidRequest("第 %s 条学生身份不唯一或不在纳入名单：%s" % (index,label))
        u=matches[0]
        if row.get("snapshot_id"):
            snapshot_id = row["snapshot_id"]
            ss = by_id.get(snapshot_id, []) if isinstance(snapshot_id, str) else []
        else:
            numbers = by_paper_number if p.get("numbering") == "paper" else by_position
            ss = numbers.get(str(row.get("number", "")), [])
        if len(ss) != 1:
            raise InvalidRequest("第 %s 条作答序号不存在或不唯一" % index)
        s, content, rule, options, answer_version = ss[0]
        key=(u["id"],s["id"])
        if key in seen:
            raise InvalidRequest("第 %s 条学生题号重复" % index)
        seen.add(key)
        supplied=row.get("supplied_outcome")
        if supplied is not None and supplied not in OUTCOMES:
            raise InvalidRequest("无效的外部判定结果")
        if supplied and source_type != 'external':
            raise InvalidRequest('外部结果需填写 source_type=external、来源及核对依据')
        answer=row["answer"]
        score = maximum = None
        try:
            if row.get('score') is not None:
                if isinstance(row['score'],bool): raise ValueError()
                score=float(row['score'])
                if not math.isfinite(score) or score < 0: raise ValueError()
            if row.get('max_score') is not None:
                if isinstance(row['max_score'],bool): raise ValueError()
                maximum=float(row['max_score'])
                if not math.isfinite(maximum) or maximum <= 0 or score is None or score > maximum: raise ValueError()
        except (TypeError,ValueError):
            raise InvalidRequest('第 %s 条得分/满分无效' % index)
        confirmed_blank = row.get('answer_blank') is True
        if confirmed_blank and (answer.strip() or score != 0 or maximum is None):
            raise InvalidRequest('明确空白记录需提供空答案、0分和满分')
        kind = (content or {}).get('document',{}).get('kind') or rule.get('type')
        if (supplied == 'pending' and score is None and not answer.strip()
                and rule.get('type') not in ('single_choice', 'multiple_choice')
                and (kind in ('experiment', 'solution', 'structured', 'short_answer')
                     or rule.get('bank_type') in ('experiment', 'solution'))):
            answer = UNREADABLE_ANSWER
        score_only=score is not None and not answer.strip() and not confirmed_blank
        score_with_answer=score is not None and maximum is not None and bool(answer.strip())
        if score_only and rule.get('bank_type') not in ('experiment','solution') and kind not in ('experiment','structured','short_answer'):
            # Some imported experimental subquestions retain a fill rule.
            bank_kind = rule.get("bank_type")
            if not bank_kind or bank_kind == "unknown":
                bank_kind = metadata[s["question_id"]]["bank_type"]
            if bank_kind not in ("experiment", "solution"):
                raise InvalidRequest('第 %s 条只有实验题和解答题可以仅导入得分' % index)
        if score_with_answer and kind not in ('experiment','solution','structured','short_answer'):
            raise InvalidRequest('第 %s 条仅实验题和解答题可同时导入手写答案与得分' % index)
        if score_only and supplied=='blank':
            raise InvalidRequest('仅得分记录不能标为空白')
        if supplied=="blank" and answer.strip():
            raise InvalidRequest("非空答案不可标为空白")
        if not score_only and not answer.strip() and supplied in ("correct","wrong"):
            raise InvalidRequest("空答案不能标为正确或错误；请补录原始答案")
        decision = decide(rule, answer, options, verified=content is None or content["answer_state"] == "verified")
        proposed=decision["outcome"]
        if score_only or score_with_answer:
            proposed = ('correct' if score == maximum else 'wrong') if maximum is not None else 'pending'
        effective=proposed
        category=""
        method="rule"
        if score_only or score_with_answer:
            method='imported_score'
            category='score_maximum_missing' if maximum is None else ''
            if supplied and supplied != proposed:
                effective='pending';category='external_conflict'
        elif supplied=="pending":
            effective="pending";category="external_pending"
        elif supplied and proposed in ("correct","wrong","blank") and supplied!=proposed:
            effective="pending";category="external_conflict"
        elif supplied and proposed=="pending":
            if (row.get('extraction_method')=='ocr_vision' and
                isinstance(row.get('extraction_confidence'),(int,float)) and row['extraction_confidence']>=.9 and
                rule.get('type') in ('short_answer','structured','experiment') and
                (content is None or content['answer_state']=='verified')):
                effective=supplied;method='vision_grade'
            else:
                effective="pending";category="external_confirmation"
        elif supplied:
            method="external_rule_agreement"
        elif proposed=="pending":
            category=decision["reason_code"]
        if not score_only and score is not None and maximum is not None:
            score_outcome='correct' if score == maximum else 'wrong'
            if effective in ('correct','wrong') and effective != score_outcome:
                effective='pending';category='external_conflict'
        if (grade_choice_points and rule.get('type') in ('single_choice', 'multiple_choice')
                and effective in ('correct', 'wrong') and rule.get('points', 0) > 0):
            from .grading import grade_answer
            graded = grade_answer(rule, decision["normalized_answer"])
            score, maximum = graded["score"], graded["max_score"]
        asset=row.get("source_asset_id")
        if asset:
            if not isinstance(asset, (str, int, float)):
                raise InvalidRequest("原图标识无效")
            asset_key = (type(asset), asset)
            if asset_key not in assets:
                assets[asset_key] = conn.execute(
                    "select school_id,student_id,assessment_id from exam_assets where id=?", (asset,)).fetchone()
            asset_row = assets[asset_key]
            if not asset_row or asset_row["school_id"]!=user["school_id"] or asset_row["student_id"]!=u["id"] or asset_row["assessment_id"]!=a["id"]:
                raise PermissionDenied("原图必须属于当前学生和测评")
        prepared.append(dict(student_id=u["id"],student_name=u["display_name"],snapshot_id=s["id"],
                             question_id=s["question_id"],number=s["position"],raw_answer=answer,
                             normalized_answer=decision["normalized_answer"],proposed_outcome=proposed,
                             supplied_outcome=supplied,outcome=effective,category=category,method=method,
                             reason_code=decision["reason_code"],rule_version=VERSION,answer_version=answer_version,source_asset_id=asset,
                             source_row=row.get("source_row",index),score=score,max_score=maximum,
                             extraction_method=row.get('extraction_method','manual_import'),
                             extraction_confidence=row.get('extraction_confidence'),score_only=score_only,
                             decision_reason=str(row.get('reason') or '')[:2000]))
    return a,source_type,source_name,source_reason,prepared


def import_answers(repo,user,p,trusted_scan=False, *, grade_choice_points=False, expected_context=None,
                   allow_append=False):
    conn=repo.conn
    if p.get('scan_job_id'):
        from .response_scans import saved_payload
        p = saved_payload(repo,user,p)
        trusted_scan=True
    conn.execute("begin immediate")
    try:
        # Replay acknowledged saves even after publication; never overwrite.
        key=str(p.get("request_key") or "").strip()
        if not key or len(key)>100:
            raise InvalidRequest("缺少稳定的导入标识，请刷新后重试")
        identity = {k:p.get(k) for k in ("assessment_id","csv","records","source_type","source_name","source_reason","numbering","scan_job_id")}
        append = p.get("append") is True
        if append:
            if not allow_append:
                raise PermissionDenied("请从考试详情页确认并发布追加作答")
            identity["append"] = True
        review_rows = p.get("append_reviews", [])
        if grade_choice_points:
            identity["grade_choice_points"] = True
        payload_hash=digest(identity)
        a=assessment(repo,user,p["assessment_id"])
        old=conn.execute("select * from response_import_batches where assessment_id=? and created_by=? and batch_key=?",
                         (a["id"],user["id"],key)).fetchone()
        if old:
            if old["payload_hash"]!=payload_hash:
                raise StateConflict("同一导入标识内容不同；请重新预览")
            if old["status"] == "rolled_back":
                raise StateConflict("该追加批次已撤销，请重新上传并预览")
            if old["status"] in ("saved","published"):
                if append and p.get("confirm") is True and old["context_hash"] != digest(review_rows):
                    raise StateConflict("该批次已追加，重复确认的复核内容不同")
                conn.rollback()
                return dict(message="该批次已保存，未重复写入",batch_id=old["id"],already_saved=True)
        if append and a["grading_status"] != "published":
            raise StateConflict("考试尚未发布，请使用作答情况导入")
        snapshot_inputs = assessment_snapshot_inputs(conn, a["id"])
        ch = context_hash(conn, a["id"], include_roster_state=grade_choice_points, snapshot_inputs=snapshot_inputs)
        if expected_context is not None and ch != expected_context:
            raise StateConflict("预览后的考试快照、名单或作答已变更")
        roster = append_candidates(conn, a) if append else None
        if append:
            ch = digest([ch, a["scope_json"], [(u["id"], u["display_name"], u["class_id"],
                u["class_name"], u["username"], u["student_no"], u["participant_status"]) for u in roster]])
        a,source_type,source_name,source_reason,records=_prepare(
            repo,user,p,trusted_scan=trusted_scan,grade_choice_points=grade_choice_points,
            a=a,snapshot_inputs=snapshot_inputs,append_roster=roster)
        students = _validate_append(conn, a, records, roster, snapshot_inputs[0]) if append else []
        if p.get("confirm") is True:
            if not old or p.get("preview_token")!=old["id"] or old["context_hash"]!=ch:
                raise StateConflict("预览已失效或尚未预览；请重新核对后保存")
            stored=loads(old["records_json"],[])
            if stored!=records:
                raise StateConflict("判定依据发生变化，请重新预览")
            if append:
                _commit_append(repo, user, a, old["id"], records, students, snapshot_inputs, source_reason, review_rows)
                return dict(message="已发布追加作答，考试结果和错题已更新",batch_id=old["id"])
            for record in records:
                _save_record(conn,user,a,old["id"],record,source_reason)
            conn.execute("update response_import_batches set status='saved' where id=?",(old["id"],))
            _audit(conn,user,"response_import_saved",old["id"],{"count":len(records),"source_type":source_type})
            conn.commit()
            return dict(message="作答与证据已保存；待确认项复核后可发布",batch_id=old["id"])
        batch_id=old["id"] if old else identifier("batch")
        if old:
            conn.execute("update response_import_batches set context_hash=?,records_json=? where id=?",(ch,dumps(records),batch_id))
        else:
            conn.execute("""insert into response_import_batches(id,school_id,assessment_id,created_by,batch_key,
                          payload_hash,context_hash,source_type,source_name,source_reason,status,records_json,created_at)
                          values(?,?,?,?,?,?,?,?,?,?,'preview',?,?)""",
                          (batch_id,user["school_id"],a["id"],user["id"],key,payload_hash,ch,source_type,source_name,source_reason,dumps(records),timestamp()))
        conn.commit()
        result = dict(message="预览 %s 条，%s 条需复核。请核对下方逐项差异。" % (len(records),sum(r["outcome"]=="pending" for r in records)),
                      preview=True,preview_token=batch_id,records=records)
        if append:
            result.update(append=True, students=students)
        return result
    except Exception:
        conn.rollback()
        raise


def _audit(conn,user,action,resource,detail):
    conn.execute("insert into audit_events(id,school_id,actor_id,action,resource_type,resource_id,detail_json) values(?,?,?,?,?,?,?)",
                 (identifier("audit"),user["school_id"],user["id"],action,"response",resource,dumps(detail)))


def _save_record(conn,user,a,batch_id,r,reason, *, append=False, review=None):
    old=conn.execute("select * from student_responses where assessment_id=? and student_id=? and snapshot_id=?",
                     (a["id"],r["student_id"],r["snapshot_id"])).fetchone()
    rid=old["id"] if old else identifier("response")
    if append and old:
        raise StateConflict("已有首次作答，请使用结果更正")
    if not old:
        conn.execute("""insert into student_responses(id,school_id,assessment_id,student_id,question_id,snapshot_id,
                       raw_answer,final_answer,initial_answer,outcome,review_status,grading_status)
                       values(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (rid,user["school_id"],a["id"],r["student_id"],r["question_id"],r["snapshot_id"],r["raw_answer"],
                        r["raw_answer"],review["answer"] if review else r["raw_answer"],r["outcome"],
                        "pending" if r["outcome"]=="pending" else "reviewed","reviewed"))
    else:
        conn.execute("update student_responses set final_answer=?,initial_answer=?,outcome=?,review_status=? where id=?",
                     (r["raw_answer"],r["raw_answer"],r["outcome"],"pending" if r["outcome"]=="pending" else "reviewed",rid))
    eid=identifier("evidence")
    conn.execute("""insert into response_evidence(id,response_id,batch_id,raw_answer,normalized_answer,
                   source_row,source_asset_id,extraction_method,created_at,imported_score,imported_max_score,
                   extraction_confidence) values(?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (eid,rid,batch_id,r["raw_answer"],r["normalized_answer"],r["source_row"],r["source_asset_id"],
                    r['extraction_method'],timestamp(),r['score'],r['max_score'],r['extraction_confidence']))
    did=_decision(conn,user,rid,eid,r["outcome"],r["raw_answer"],r["proposed_outcome"],r["supplied_outcome"],
                  r["method"],r["reason_code"],reason+('；'+r['decision_reason'] if r['decision_reason'] else ''),r["answer_version"],old["effective_decision_id"] if old else None)
    conn.execute("update response_review_items set status='superseded' where response_id=? and status='open'",(rid,))
    if review:
        _decision(conn, user, rid, eid, review["outcome"], review["answer"], review["proposed_outcome"], None,
                  "teacher_review", "teacher_review", review["reason"], r["answer_version"], did)
    elif r["outcome"]=="pending":
        conn.execute("insert into response_review_items(id,response_id,decision_id,category,status) values(?,?,?,?,'open')",
                     (identifier("review"),rid,did,r["category"]))
    return rid


def _decision(conn,user,rid,eid,outcome,answer,proposed,supplied,method,code,reason,answer_version,previous=None,key=None):
    did=identifier("decision")
    conn.execute("""insert into response_decisions(id,response_id,evidence_id,outcome,answer,proposed_outcome,
                   supplied_outcome,method,rule_version,answer_version,reason_code,reason,created_by,created_at,
                   supersedes_id,request_key) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (did,rid,eid,outcome,answer,proposed,supplied,method,VERSION,answer_version,code,reason,user["id"],timestamp(),previous,key))
    conn.execute("update student_responses set effective_decision_id=?,final_answer=?,outcome=?,review_status=?,updated_at=? where id=?",
                 (did,answer,outcome,"pending" if outcome=="pending" else "reviewed",timestamp(),rid))
    return did


def _response(repo,user,rid):
    r=repo.conn.execute("select * from student_responses where id=?",(rid,)).fetchone()
    if not r:
        raise InvalidRequest("作答不存在")
    a=assessment(repo,user,r["assessment_id"])
    return r,a


def _decode_card_image(value, label):
    if not isinstance(value, str) or not value:
        raise InvalidRequest("待匹配答题卡缺少%s图片" % label)
    try:
        image = base64.b64decode(value, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise InvalidRequest("%s图片编码无效" % label) from exc
    if len(image) > 5_000_000:
        raise InvalidRequest("%s图片需小于5MB" % label)
    if image.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif image.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    else:
        raise InvalidRequest("%s图片只支持JPEG或PNG" % label)
    if len(image) <= 700_000:
        return image, mime
    try:
        import io
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(image)) as opened:
            oriented = ImageOps.exif_transpose(opened)
            if oriented.mode in ("RGBA", "LA", "P"):
                canvas = Image.new("RGB", oriented.size, (255, 255, 255))
                if oriented.mode == "P":
                    oriented = oriented.convert("RGBA")
                alpha = oriented.split()[-1] if "A" in oriented.mode else None
                canvas.paste(oriented.convert("RGB"), mask=alpha)
                rgb = canvas
            else:
                rgb = oriented.convert("RGB")
            for max_edge, qualities in ((1800, (85, 75, 65, 55)), (1400, (65, 55))):
                working = rgb
                if max(working.size) > max_edge:
                    working = working.copy()
                    working.thumbnail((max_edge, max_edge))
                for quality in qualities:
                    buf = io.BytesIO()
                    working.save(buf, format="JPEG", quality=quality, optimize=True)
                    compressed = buf.getvalue()
                    if len(compressed) <= 700_000:
                        return compressed, "image/jpeg"
    except Exception:
        pass
    raise InvalidRequest("%s图片需小于700KB" % label)


def delete_unmatched_card(repo, user, p):
    conn = repo.conn
    card = conn.execute("select * from unmatched_answer_cards where id=? and school_id=?",
                        (p.get("card_id"), user["school_id"])).fetchone()
    if not card:
        raise InvalidRequest("待匹配答题卡不存在")
    assessment(repo, user, card["assessment_id"])
    if p.get("confirm") is not True:
        raise InvalidRequest("请确认删除这张待匹配答题卡")
    conn.commit()
    conn.execute("begin immediate")
    try:
        card = conn.execute("select * from unmatched_answer_cards where id=? and school_id=?",
                            (p.get("card_id"), user["school_id"])).fetchone()
        if not card or card["status"] != "awaiting_student" or card["assigned_student_id"]:
            raise StateConflict("答题卡已指定学生或已删除，请刷新后查看")
        detail = {key: card[key] for key in ("assessment_id", "detected_name", "source_file",
                  "front_page", "back_page", "class_name", "payload_hash")}
        detail["record_count"] = len(loads(card["records_json"], []))
        media_root = response_media.root_for_connection(conn)
        detail["image_sha256"] = {
            side: hashlib.sha256(response_media.read_image(media_root, card[side + "_image"])).hexdigest()
            for side in ("front", "back")
        }
        _audit(conn, user, "unmatched_answer_card_deleted", card["id"], detail)
        conn.execute("delete from unmatched_answer_cards where id=?", (card["id"],))
        conn.commit()
        return dict(message="已删除待匹配答题卡，请刷新查看。", deleted=True, card_id=card["id"])
    except Exception:
        conn.rollback()
        raise


def unmatched_cards(repo, user, p):
    conn = repo.conn
    operation = p.get("operation")
    if operation == "delete":
        return delete_unmatched_card(repo, user, p)
    if operation == "reassign":
        return reassign_student_answers(repo, user, p)
    if operation == "save":
        a = assessment(repo, user, p["assessment_id"])
        if a["grading_status"] == "published":
            raise StateConflict("已发布的考试不能新增待匹配答题卡")
        request_key = str(p.get("request_key") or "").strip()
        cards = p.get("cards")
        if not request_key or len(request_key) > 60:
            raise InvalidRequest("缺少有效的待匹配批次标识")
        if not isinstance(cards, list) or not cards or len(cards) > 20:
            raise InvalidRequest("请提供1—20份待匹配答题卡")
        scope = loads(a.get("scope_json"), {}) if hasattr(a, "get") else loads(a["scope_json"], {})
        allowed_classes = set(scope.get("class_names", []))
        positions = {r[0] for r in conn.execute(
            "select position from question_version_snapshots where assessment_id=?", (a["id"],)
        )}
        conn.commit()
        conn.execute("begin immediate")
        try:
            media_root = response_media.write_root(conn)
            ids = []
            for index, card in enumerate(cards, 1):
                if not isinstance(card, dict):
                    raise InvalidRequest("第%s份待匹配答题卡格式无效" % index)
                card_key = str(card.get("card_key") or index).strip()
                stable_key = request_key + ":" + card_key
                class_name = str(card.get("class_name") or "").strip()
                source_file = str(card.get("source_file") or "").strip()[:240]
                front_page = card.get("front_page")
                back_page = card.get("back_page")
                detected_name = str(card.get("detected_name") or "").strip()[:120]
                identity_note = str(card.get("identity_note") or "").strip()[:1000]
                records = card.get("records")
                if stable_key and len(stable_key) > 100:
                    raise InvalidRequest("待匹配答题卡标识过长")
                if not class_name or class_name not in allowed_classes:
                    raise InvalidRequest("待匹配答题卡班级必须属于本次考试范围")
                if not source_file or not isinstance(front_page, int) or not isinstance(back_page, int):
                    raise InvalidRequest("待匹配答题卡需记录源文件及正反页码")
                if not isinstance(records, list) or not records or len(records) > len(positions):
                    raise InvalidRequest("待匹配答题卡作答数无效")
                normalized_records = []
                seen_positions = set()
                for record in records:
                    if not isinstance(record, dict) or not isinstance(record.get("answer"), str):
                        raise InvalidRequest("待匹配答题卡的每条记录都需包含原始作答")
                    try:
                        number = int(record.get("number"))
                    except (TypeError, ValueError) as exc:
                        raise InvalidRequest("待匹配答题卡的题号无效") from exc
                    if number not in positions or number in seen_positions:
                        raise InvalidRequest("待匹配答题卡题号不存在或重复：%s" % number)
                    seen_positions.add(number)
                    item = {
                        "number": number,
                        "label": str(record.get("label") or number)[:120],
                        "answer": record["answer"][:4000],
                        "marking_note": str(record.get("marking_note") or "")[:1000],
                    }
                    score = record.get("score")
                    maximum = record.get("max_score")
                    if record.get("answer_blank") is True:
                        if record["answer"].strip() or score != 0 or maximum is None:
                            raise InvalidRequest("明确空白记录需提供空答案、0分和满分")
                        item["answer_blank"] = True
                    if record.get("supplied_outcome") is not None:
                        if record["supplied_outcome"] not in OUTCOMES:
                            raise InvalidRequest("无效的外部判定结果")
                        item["supplied_outcome"] = record["supplied_outcome"]
                    if score is not None or maximum is not None:
                        try:
                            score_value = float(score)
                            max_value = float(maximum)
                            if (not math.isfinite(score_value) or not math.isfinite(max_value)
                                    or score_value < 0 or max_value <= 0 or score_value > max_value):
                                raise ValueError()
                        except (TypeError, ValueError):
                            raise InvalidRequest("第%s题得分或满分无效" % number)
                        item["score"] = score_value
                        item["max_score"] = max_value
                    normalized_records.append(item)
                front_image, front_mime = _decode_card_image(card.get("front_image_base64"), "正面")
                back_image, back_mime = _decode_card_image(card.get("back_image_base64"), "背面")
                card_payload = {
                    "class_name": class_name, "source_file": source_file,
                    "front_page": front_page, "back_page": back_page,
                    "detected_name": detected_name, "identity_note": identity_note,
                    "records": normalized_records,
                    "front_image_base64": card["front_image_base64"],
                    "back_image_base64": card["back_image_base64"],
                }
                if card.get("student_id"):
                    card_payload["student_id"] = card["student_id"]
                card_hash = digest(card_payload)
                old = conn.execute(
                    "select id,payload_hash from unmatched_answer_cards where assessment_id=? and request_key=?",
                    (a["id"], stable_key),
                ).fetchone()
                if old:
                    if old["payload_hash"] != card_hash:
                        raise StateConflict("同一待匹配卡片标识对应的内容不同，请更换批次标识")
                    ids.append(old["id"])
                    continue
                card_id = identifier("unmatchedcard")
                conn.execute("""insert into unmatched_answer_cards(
                    id,school_id,assessment_id,created_by,request_key,payload_hash,class_name,
                    source_file,front_page,back_page,detected_name,identity_note,records_json,
                    front_image,front_mime,back_image,back_mime,created_at
                    ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (card_id, user["school_id"], a["id"], user["id"], stable_key,
                     card_hash, class_name, source_file, front_page, back_page, detected_name,
                     identity_note, dumps(normalized_records),
                     response_media.write_image(media_root, front_image), front_mime,
                     response_media.write_image(media_root, back_image), back_mime, timestamp()))
                linked_student = card.get("student_id")
                if linked_student:
                    student = conn.execute("""select u.id,g.name class_name from users u
                        join class_groups g on g.id=u.class_id
                        join assessment_participants ap on ap.student_id=u.id and ap.assessment_id=?
                        where u.id=? and u.school_id=? and u.status='active' and ap.status='present'""",
                        (a["id"], linked_student, user["school_id"])).fetchone()
                    if not student or student["class_name"] != class_name:
                        raise InvalidRequest("原卡关联学生不属于本次考试班级")
                    if not conn.execute("select 1 from student_responses where assessment_id=? and student_id=?",
                                        (a["id"], linked_student)).fetchone():
                        raise InvalidRequest("原卡关联学生尚无作答记录")
                    conn.execute("""update unmatched_answer_cards set status='assigned',assigned_student_id=?,
                        assigned_by=?,assigned_at=? where id=?""",
                        (linked_student, user["id"], timestamp(), card_id))
                    _audit(conn, user, "answer_card_source_linked", card_id, {"student_id": linked_student})
                ids.append(card_id)
            _audit(conn, user, "unmatched_answer_cards_saved", a["id"], {"count": len(ids)})
            conn.commit()
            return {"message": "待指定学生的答题卡已保存", "card_ids": ids, "count": len(ids)}
        except Exception:
            conn.rollback()
            raise

    if operation != "assign":
        raise InvalidRequest("未知的待匹配答题卡操作")
    card = conn.execute(
        "select * from unmatched_answer_cards where id=? and school_id=?",
        (p.get("card_id"), user["school_id"]),
    ).fetchone()
    if not card:
        raise InvalidRequest("待匹配答题卡不存在")
    a = assessment(repo, user, card["assessment_id"])
    if card["status"] == "assigned":
        return {"message": "该答题卡已指定学生", "already_assigned": True}
    student_id = str(p.get("student_id") or "").strip()
    student = conn.execute("""select u.id,u.display_name,g.name class_name
        from users u join class_groups g on g.id=u.class_id
        join assessment_participants ap on ap.student_id=u.id and ap.assessment_id=?
        where u.id=? and u.school_id=? and u.status='active' and ap.status='present'""",
        (a["id"], student_id, user["school_id"])).fetchone()
    if not student:
        raise InvalidRequest("请从本次考试的参试名单中选择学生")
    if student["class_name"] != card["class_name"]:
        raise InvalidRequest("所选学生班级与答题卡班级不一致")
    records = loads(card["records_json"], [])
    snapshots = {r["position"]: dict(r) for r in conn.execute(
        "select * from question_version_snapshots where assessment_id=?", (a["id"],)
    )}
    conflicts = []
    import_records = []
    for item in records:
        snapshot = snapshots[item["number"]]
        if conn.execute("select 1 from student_responses where assessment_id=? and student_id=? and question_id=?",
                        (a["id"], student_id, snapshot["question_id"])).fetchone():
            conflicts.append(item["number"])
        import_record = {
            "student_id": student_id, "snapshot_id": snapshot["id"],
            "answer": item["answer"], "source_row": item["number"],
            "score": item.get("score"), "max_score": item.get("max_score"),
            "reason": item.get("marking_note", ""),
        }
        # Choice results come from the frozen key, not a handwritten score.
        choice = loads(snapshot["grading_rule_json"], {}).get("type") in ("single_choice", "multiple_choice")
        if choice:
            import_record.pop("score")
            import_record.pop("max_score")
        for field in ("answer_blank", "supplied_outcome"):
            if field in item and not (choice and field == "answer_blank"):
                import_record[field] = item[field]
        import_records.append(import_record)
    if conflicts:
        raise StateConflict("所选学生已有这些题号的作答，未覆盖：%s" % ", ".join(map(str, conflicts)))
    key = "unmatched-" + card["id"]
    payload = {
        "assessment_id": a["id"], "request_key": key,
        "source_type": "answers",
        "source_name": "Agent 直接写入：待指定答题卡（%s 第%s-%s页）" %
                       (card["source_file"], card["front_page"], card["back_page"]),
        "records": import_records,
    }
    if any(item.get("supplied_outcome") for item in import_records):
        payload.update(source_type="external", source_reason="按原答题卡保留人工复核状态与评分依据")
    preview = import_answers(repo, user, payload)
    if not preview.get("preview"):
        raise StateConflict("作答导入没有生成预览，答题卡尚未指定")
    saved = import_answers(repo, user, dict(payload, confirm=True,
                                            preview_token=preview["preview_token"]))
    conn.execute("""update unmatched_answer_cards set status='assigned',assigned_student_id=?,
        import_batch_id=?,assigned_by=?,assigned_at=? where id=? and status='awaiting_student'""",
        (student_id, saved.get("batch_id"), user["id"], timestamp(), card["id"]))
    _audit(conn, user, "unmatched_answer_card_assigned", card["id"],
           {"assigned_student_id": student_id, "imported_count": len(records)})
    conn.commit()
    return {"message": "已指定%s，%s条作答已写入考试" % (student["display_name"], len(records)),
            "student_id": student_id, "imported_count": len(records), "batch_id": saved.get("batch_id")}


def student_answer_fingerprint(rows):
    return digest(sorted((r["id"], r["updated_at"]) for r in rows))


def reassign_student_answers(repo, user, p):
    """Move an unpublished student's complete answer set, retaining evidence IDs."""
    conn = repo.conn
    conn.commit()
    conn.execute("begin immediate")
    try:
        a = assessment(repo, user, p["assessment_id"])
        if a["grading_status"] == "published":
            raise StateConflict("已发布的考试不能重新指定作答学生")
        source = str(p.get("source_student_id") or "")
        target = str(p.get("student_id") or "")
        if source == target:
            raise InvalidRequest("请选择其他学生")
        students = {}
        for uid in (source, target):
            row = conn.execute("""select u.id,u.display_name,u.class_id from users u
                join assessment_participants ap on ap.student_id=u.id and ap.assessment_id=?
                where u.id=? and u.school_id=? and u.status='active' and ap.status='present'""",
                (a["id"], uid, user["school_id"])).fetchone()
            if not row:
                raise InvalidRequest("请选择本次考试的参试学生")
            students[uid] = row
        if students[source]["class_id"] != students[target]["class_id"]:
            raise InvalidRequest("只能重新指定给同班学生")
        rows = conn.execute("select * from student_responses where assessment_id=? and student_id=? order by id",
                            (a["id"], source)).fetchall()
        if not rows or student_answer_fingerprint(rows) != p.get("response_fingerprint"):
            raise StateConflict("原学生作答已变化，请刷新后重新核对")
        if conn.execute("select 1 from student_responses where assessment_id=? and student_id=?",
                        (a["id"], target)).fetchone():
            raise StateConflict("目标学生已有作答，请先核对其答题卡；未覆盖任何记录")
        if conn.execute("""select 1 from wrong_questions w join student_responses r on r.id=w.response_id
            where r.assessment_id=? and r.student_id=?""", (a["id"], source)).fetchone():
            raise StateConflict("作答已有错题本记录，不能重新指定学生")
        reason = str(p.get("reason") or "").strip()
        if not reason or len(reason) > 1000:
            raise InvalidRequest("请填写重新指定的原因（最多1000字）")
        conn.execute("update student_responses set student_id=?,updated_at=? where assessment_id=? and student_id=?",
                     (target, timestamp(), a["id"], source))
        conn.execute("""update unmatched_answer_cards set assigned_student_id=?,assigned_by=?,assigned_at=?
            where assessment_id=? and assigned_student_id=? and status='assigned'""",
            (target, user["id"], timestamp(), a["id"], source))
        _audit(conn, user, "student_answers_reassigned", a["id"], {
            "from_student_id": source, "to_student_id": target, "reason": reason,
            "response_ids": [r["id"] for r in rows], "count": len(rows)})
        conn.commit()
        return {"message": "已将%s的%s条作答重新指定给%s，评分与原始证据已保留" %
                (students[source]["display_name"], len(rows), students[target]["display_name"]), "count": len(rows)}
    except Exception:
        conn.rollback()
        raise


def unmatched_card_image(repo, user, card_id, side):
    if side not in ("front", "back"):
        raise InvalidRequest("答题卡图片页无效")
    card = repo.conn.execute(
        "select * from unmatched_answer_cards where id=? and school_id=?",
        (card_id, user["school_id"]),
    ).fetchone()
    if not card:
        raise InvalidRequest("待匹配答题卡不存在")
    assessment(repo, user, card["assessment_id"])
    return (response_media.read_image(response_media.root_for_connection(repo.conn), card[side + "_image"]),
            card[side + "_mime"])


def history(repo,user,p):
    r,a=_response(repo,user,p["response_id"])
    return dict(initial_answer=r["initial_answer"],effective_answer=r["final_answer"],outcome=r["outcome"],
                decisions=[dict(d) for d in repo.conn.execute("select * from response_decisions where response_id=? order by rowid",(r["id"],))],
                evidence=[dict(e) for e in repo.conn.execute("""select e.*,b.source_name,b.source_reason from response_evidence e
                         left join response_import_batches b on b.id=e.batch_id where e.response_id=? order by e.rowid""",(r["id"],))])


def _publication(conn,user,aid,kind):
    version=conn.execute("select coalesce(max(version),0)+1 from response_publications where assessment_id=?",(aid,)).fetchone()[0]
    records=[dict(r) for r in conn.execute("select r.id,r.effective_decision_id from student_responses r join assessment_participants p on p.assessment_id=r.assessment_id and p.student_id=r.student_id where r.assessment_id=? and p.status='present' order by r.id",(aid,))]
    publication_id = identifier("publication")
    conn.execute("insert into response_publications(id,assessment_id,version,kind,decisions_json,created_by,created_at) values(?,?,?,?,?,?,?)",
                 (publication_id,aid,version,kind,dumps(records),user["id"],timestamp()))
    return publication_id


def _sync_wrong(conn,r):
    w=conn.execute("select * from wrong_questions where response_id=?",(r["id"],)).fetchone()
    active=r["outcome"] in ("wrong","blank")
    if w:
        conn.execute("update wrong_questions set is_active=? where id=?",(int(active),w["id"]))
    elif active:
        s=conn.execute("select answer_json from question_version_snapshots where id=?",(r["snapshot_id"],)).fetchone()
        conn.execute("""insert into wrong_questions(id,school_id,assessment_id,student_id,question_id,response_id,
                       wrong_answer,correct_answer_json,score,max_score,is_active) values(?,?,?,?,?,?,?,?,null,null,1)""",
                       (identifier("wrong"),r["school_id"],r["assessment_id"],r["student_id"],r["question_id"],r["id"],r["initial_answer"],s[0]))


def _append_reviews(records, snapshot_inputs, review_rows):
    pending = {(r["student_id"], r["snapshot_id"]): r for r in records if r["outcome"] == "pending"}
    if not isinstance(review_rows, list) or len(review_rows) != len(pending):
        raise StateConflict("请逐项核对全部待确认作答后追加")
    snapshots, contents = snapshot_inputs
    by_id = {s["id"]: s for s in snapshots}
    reviews = {}
    for row in review_rows:
        if not isinstance(row, dict) or any(not isinstance(row.get(k), str) for k in
                ("student_id", "snapshot_id", "answer", "outcome", "reason")):
            raise InvalidRequest("待确认作答的复核内容无效")
        key = row["student_id"], row["snapshot_id"]
        record = pending.get(key)
        if not record or key in reviews:
            raise InvalidRequest("仅可复核本批待确认的作答，每条只确认一次")
        answer, outcome, reason = row["answer"], row["outcome"], row["reason"].strip()
        if (outcome not in ("correct", "wrong", "blank") or not reason or len(reason) > 2000
                or (outcome == "blank" and (answer.strip() or record["score_only"]))
                or (outcome != "blank" and (not answer.strip() and not record["score_only"]))):
            raise InvalidRequest("请填写复核依据，并核对答案与所选结果是否一致")
        snapshot = by_id[key[1]]
        content = contents.get(key[1])
        decision = decide(loads(snapshot["grading_rule_json"], {}), answer, loads(snapshot["options_json"], {}),
                          verified=content is None or content["answer_state"] == "verified")
        reviews[key] = dict(answer=answer, outcome=outcome, reason=reason, proposed_outcome=decision["outcome"])
    return reviews


def _commit_append(repo, user, exam, batch_id, records, students, snapshot_inputs, reason, review_rows):
    from .daily_training_rollback import journal

    conn = repo.conn
    reviews = _append_reviews(records, snapshot_inputs, review_rows)
    with journal(conn, user, batch_id, response_append=True):
        for student in students:
            sid, prior = student["student_id"], student["previous_status"]
            if prior != "present":
                conn.execute("""insert into assessment_participants(assessment_id,student_id,status)
                    values(?,?,'present') on conflict(assessment_id,student_id) do update set status='present'""",
                             (exam["id"], sid))
                _audit(conn, user, "response_append_participation", batch_id,
                       {"student_id": sid, "previous_status": prior, "status": "present"})
        for record in records:
            review = reviews.get((record["student_id"], record["snapshot_id"]))
            rid = _save_record(conn, user, exam, batch_id, record, reason, append=True, review=review)
            _sync_wrong(conn, conn.execute("select * from student_responses where id=?", (rid,)).fetchone())
        publication = _publication(conn, user, exam["id"], "append")
        conn.execute("update response_import_batches set status='published',context_hash=? where id=?",
                     (digest(review_rows), batch_id))
        _audit(conn, user, "response_appended", batch_id,
               {"assessment_id": exam["id"], "publication_id": publication,
                "count": len(records), "student_count": len(students)})
        conn.commit()


def rollback_append(repo, user, payload):
    from .daily_training_rollback import rollback

    a = assessment(repo, user, payload["assessment_id"])
    batch = repo.conn.execute("""select id from response_import_batches
        where id=? and assessment_id=? and school_id=? and created_by=?""",
        (payload.get("batch_id"), a["id"], user["school_id"], user["id"])).fetchone()
    if not batch:
        raise InvalidRequest("追加批次不存在或不属于当前操作人")
    result = rollback(repo.conn, user, batch["id"], token=payload.get("rollback_token"), response_append=True)
    if result.get("rollback_token"):
        return dict(result, preview=True, preview_token=result["rollback_token"],
                    message="确认撤销这批追加作答？本次追加的结果及错题将撤回。")
    return dict(result, message="追加批次已撤销")


def available_expansion_classes(conn, user, exam):
    from .exam_workflow import classes

    anchor = conn.execute("select grade,school_year from class_groups where id=? and school_id=?",
                          (exam["class_id"], user["school_id"])).fetchone()
    if not anchor or not anchor["grade"] or anchor["grade"] == "未分班":
        return []
    eligible = {row[0] for row in conn.execute("""select id from class_groups where school_id=? and
        grade=? and school_year=? and status='active' and trim(name)<>'' and name<>'未分班'""",
        (user["school_id"], anchor["grade"], anchor["school_year"]))}
    if user["role"] != "admin" and exam["created_by"] != user["id"]:
        eligible &= {row[0] for row in conn.execute("""select class_id from teacher_classes
            where teacher_id=? and subject='physics'""", (user["id"],))}
    return [cls for cls in classes(conn, user["school_id"]) if cls["id"] in eligible]


def expand_classes(repo, user, payload, *, require_preview=False):
    ids = payload.get("class_ids")
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list) or not ids or any(not isinstance(cid, str) or not cid for cid in ids):
        raise InvalidRequest("请选择要新增的班级")
    conn = repo.conn
    conn.execute("begin immediate")
    try:
        exam = assessment(repo, user, payload["assessment_id"])
        scope = loads(exam["scope_json"], {})
        existing = list(dict.fromkeys([exam["class_id"], *scope.get("class_ids", [])]))
        available = available_expansion_classes(conn, user, exam)
        eligible = {cls["id"] for cls in available}
        requested = set(ids) - set(existing)
        if requested - eligible:
            raise PermissionDenied("新增班级须为本校同年级、同学年的有效班级，并处于操作权限内")
        added = [cls["id"] for cls in available if cls["id"] in requested]
        if require_preview:
            proposal = {"assessment_id": exam["id"], "class_ids": sorted(set(ids)), "added_class_ids": added}
            if payload.get("confirm") is not True:
                token = identifier("expand-preview")
                _audit(conn, user, "assessment_expansion_preview", token, proposal)
                conn.commit()
                return {"preview": True, "preview_token": token, **proposal}
            token = payload.get("preview_token")
            if not isinstance(token, str) or not token:
                raise InvalidRequest("确认扩班前须先获取预览标识")
            saved = conn.execute("""select detail_json from audit_events where
                action='assessment_expansion_preview' and school_id=? and actor_id=? and resource_id=?""",
                (user["school_id"], user["id"], token)).fetchone()
            prior = loads(saved[0], {}) if saved else {}
            if (prior.get("assessment_id") != exam["id"] or prior.get("class_ids") != proposal["class_ids"]
                    or (added and prior.get("added_class_ids") != added)):
                raise StateConflict("扩班预览已失效，请重新核对")
        if not added:
            conn.rollback()
            return {"message": "所选班级已在考试范围内", "added_class_ids": []}
        class_ids = existing + added
        names = {row["id"]: row["name"] for row in conn.execute(
            "select id,name from class_groups where school_id=?", (user["school_id"],))}
        scope.update(class_ids=class_ids, class_names=[names[cid] for cid in class_ids if cid in names],
                     whole_grade=bool(scope.get("whole_grade")) and eligible <= set(class_ids))
        conn.execute("update assessment_sessions set scope_json=? where id=?", (dumps(scope), exam["id"]))
        count = 0
        for cid in added:
            count += conn.execute("""insert into assessment_participants(assessment_id,student_id,status)
                select ?,id,'present' from users where school_id=? and class_id=? and role='student' and status='active'
                on conflict(assessment_id,student_id) do nothing""", (exam["id"], user["school_id"], cid)).rowcount
        _audit(conn, user, "assessment_classes_expanded", exam["id"],
               {"previous_class_ids": existing, "added_class_ids": added, "student_count": count})
        conn.commit()
        return {"message": f"已新增{len(added)}个班级、{count}名学生", "added_class_ids": added}
    except Exception:
        conn.rollback()
        raise


def confirm_missing_student(repo, user, p):
    conn = repo.conn
    conn.commit()
    conn.execute("begin immediate")
    try:
        a = assessment(repo, user, p["assessment_id"])
        if a["grading_status"] == "published":
            raise StateConflict("已发布的考试不能更改参试状态")
        student = conn.execute("""select ap.*,u.display_name from assessment_participants ap
            join users u on u.id=ap.student_id where ap.assessment_id=? and ap.student_id=?
            and u.school_id=?""", (a["id"], p.get("student_id"), user["school_id"])).fetchone()
        if not student:
            raise InvalidRequest("学生不在本次考试名单中")
        status = p.get("status")
        if status not in ("absent", "present", "not_submitted") or student["status"] not in ("absent", "present", "not_submitted"):
            raise InvalidRequest("无效的缺考或缺缴确认操作")
        if conn.execute("select 1 from student_responses where assessment_id=? and student_id=?",
                        (a["id"], student["student_id"])).fetchone():
            raise StateConflict("学生已有作答记录，请核对缺失题目，不能按无答卷确认缺考或缺缴")
        reason = str(p.get("reason") or "").strip()
        if len(reason) > 1000:
            raise InvalidRequest("缺考原因最多1000字，可不填写")
        conn.execute("update assessment_participants set status=? where assessment_id=? and student_id=?",
                     (status, a["id"], student["student_id"]))
        _audit(conn, user, "missing_submission_confirmed" if status == "not_submitted" else "missing_student_confirmed", a["id"], {
            "student_id": student["student_id"], "previous_status": student["status"],
            "status": status, "reason": reason})
        conn.commit()
        return {"message": "%s%s" % (student["display_name"],
                "已由教师确认缺缴，发布时将跳过" if status == "not_submitted" else ("已由教师确认缺考，发布时将跳过" if status == "absent" else "已恢复参试，需补齐作答后发布"))}
    except Exception:
        conn.rollback()
        raise


def publish(repo,user,p):
    conn=repo.conn
    conn.execute("begin immediate")
    try:
        a=assessment(repo,user,p["assessment_id"])
        if a["grading_status"]=="published":
            raise StateConflict("测评已发布")
        participants=conn.execute("select student_id from assessment_participants where assessment_id=? and status='present'",(a["id"],)).fetchall()
        snapshots=conn.execute("select id from question_version_snapshots where assessment_id=?",(a["id"],)).fetchall()
        if not snapshots:
            raise InvalidRequest("没有纳入题目")
        if not participants:
            raise StateConflict("没有可发布的真实作答")
        missing_count = conn.execute("""select count(*) from assessment_participants p
            cross join question_version_snapshots s left join student_responses r
            on r.assessment_id=p.assessment_id and r.student_id=p.student_id and r.snapshot_id=s.id
            where p.assessment_id=? and p.status='present' and s.assessment_id=? and r.id is null""",
            (a["id"], a["id"])).fetchone()[0]
        pending_count = conn.execute("""select count(*) from student_responses r
            join assessment_participants p on p.assessment_id=r.assessment_id and p.student_id=r.student_id
            where r.assessment_id=? and p.status='present' and (r.outcome='pending' or exists
            (select 1 from response_review_items x where x.response_id=r.id and x.status='open'))""",
            (a["id"],)).fetchone()[0]
        if missing_count or pending_count:
            raise StateConflict("尚缺%s条作答、%s条待复核。请查看考试结果管理中的缺失清单；无答卷学生须由教师确认缺缴或缺考，其他缺失需补录。" %
                                (missing_count, pending_count))
        rows=[]
        for u in participants:
            for s in snapshots:
                r=conn.execute("select * from student_responses where assessment_id=? and student_id=? and snapshot_id=?",(a["id"],u[0],s[0])).fetchone()
                if not r or r["outcome"]=="pending" or conn.execute("select 1 from response_review_items where response_id=? and status='open'",(r["id"],)).fetchone():
                    raise StateConflict("仍有缺失或待确认作答，不能发布")
                if not r["effective_decision_id"]:
                    raise StateConflict("作答缺少判定依据")
                d=conn.execute('select * from response_decisions where id=?',(r['effective_decision_id'],)).fetchone()
                snapshot=conn.execute('select * from question_version_snapshots where id=?',(r['snapshot_id'],)).fetchone()
                if d['method']!='legacy' and d['answer_version']!=snapshot_decision(conn,snapshot,user['school_id'],r['final_answer'])['answer_version']:
                    raise StateConflict('判定依据已变化，请重新导入或复核后发布')
                rows.append(r)
        for r in rows:
            _sync_wrong(conn,r)
        scope = loads(a.get('scope_json'), {})
        scope['choice_rate_policy'] = 'full_half_zero'
        conn.execute("update assessment_sessions set grading_status='published',status='published',scope_json=? where id=?",(dumps(scope),a["id"]))
        conn.execute("update response_import_batches set status='published' where assessment_id=? and status='saved'",(a["id"],))
        _publication(conn,user,a["id"],"initial")
        _audit(conn,user,"response_published",a["id"],{"count":len(rows)})
        conn.commit()
        return {"message":"已发布，学生可查看自己的结果和错题"}
    except Exception:
        conn.rollback();raise



def confirm_missing_students(repo, user, p):
    status = p.get("status", "absent")
    if status not in ("absent", "not_submitted"):
        raise InvalidRequest("无效的缺考或缺缴确认状态")
    label = "缺缴" if status == "not_submitted" else "缺考"
    ids = p.get("student_ids", [])
    if isinstance(ids, str): ids = [ids]
    if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(not isinstance(i,str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise InvalidRequest("请选择要确认缺考或缺缴的学生，最多500人")
    reason = str(p.get("reason") or "").strip()
    if len(reason) > 1000: raise InvalidRequest("确认原因最多1000字，可不填写")
    conn = repo.conn
    conn.commit(); conn.execute("begin immediate")
    try:
        a = assessment(repo,user,p["assessment_id"])
        if a["grading_status"] == "published": raise StateConflict("已发布的考试不能更改参试状态")
        students = []
        for sid in ids:
            student = conn.execute("select ap.* from assessment_participants ap join users u on u.id=ap.student_id where ap.assessment_id=? and ap.student_id=? and u.school_id=?",(a["id"],sid,user["school_id"])).fetchone()
            if not student or student["status"] != "present": raise StateConflict("名单或参试状态已变化，请刷新后重新选择")
            if conn.execute("select 1 from student_responses where assessment_id=? and student_id=?",(a["id"],sid)).fetchone():
                raise StateConflict("所选学生已有作答记录，未更改任何学生；请刷新核对")
            students.append(student)
        for student in students:
            conn.execute("update assessment_participants set status=? where assessment_id=? and student_id=?",(status,a["id"],student["student_id"]))
            _audit(conn,user,"missing_submission_confirmed" if status == "not_submitted" else "missing_student_confirmed",a["id"],{"student_id":student["student_id"],"previous_status":"present","status":status,"reason":reason,"batch":True})
        conn.commit()
        return {"message":"已确认%s人%s，记录已保存，发布时将跳过" % (len(students),label),"count":len(students)}
    except Exception:
        conn.rollback(); raise


def add_assessment_participant(repo, user, p):
    """Add an active, same-school student from the assessment's class scope."""
    conn = repo.conn
    conn.commit()
    conn.execute("begin immediate")
    try:
        a = assessment(repo, user, p["assessment_id"])
        if a["grading_status"] == "published":
            raise StateConflict("已发布的考试不能更改参试名单")
        student_id = str(p.get("student_id") or "").strip()
        if not student_id:
            raise InvalidRequest("请选择要加入考试的学生")
        student = conn.execute(
            "select id,display_name,class_id,status,school_id,role from users where id=?",
            (student_id,),
        ).fetchone()
        if (not student or student["school_id"] != user["school_id"]
                or student["role"] != "student" or student["status"] != "active"):
            raise InvalidRequest("学生账号不存在、未启用或不属于本校")
        scope = loads(a.get("scope_json"), {})
        class_ids = set(scope.get("class_ids", [])) | {a["class_id"]}
        if not student["class_id"] or student["class_id"] not in class_ids:
            raise InvalidRequest("学生所在班级不在本次考试范围内")
        existing = conn.execute(
            "select status from assessment_participants where assessment_id=? and student_id=?",
            (a["id"], student_id),
        ).fetchone()
        if existing:
            if existing["status"] == "present":
                conn.rollback()
                return {"message": "%s已在本次考试名单中" % student["display_name"], "added": False}
            raise StateConflict("学生已有参试状态，请先核对名单")
        if conn.execute(
            "select 1 from student_responses where assessment_id=? and student_id=?",
            (a["id"], student_id),
        ).fetchone():
            raise StateConflict("学生已有作答记录，不能重复加入参试名单")
        conn.execute(
            "insert into assessment_participants(assessment_id,student_id,status) values(?,?,'present')",
            (a["id"], student_id),
        )
        _audit(conn, user, "assessment_participant_added", a["id"], {
            "student_id": student_id,
            "display_name": student["display_name"],
            "class_id": student["class_id"],
            "status": "present",
        })
        conn.commit()
        return {"message": "%s已加入本次考试" % student["display_name"], "added": True}
    except Exception:
        conn.rollback()
        raise


def review_batch(repo, user, p):
    records = p.get("records")
    if not isinstance(records,list) or not 1 <= len(records) <= 200 or any(not isinstance(r,dict) for r in records):
        raise InvalidRequest("请选择要确认的作答，最多200项")
    ids = [r.get("response_id") for r in records]
    if any(not isinstance(i,str) or not i for i in ids) or len(set(ids)) != len(ids): raise InvalidRequest("作答选择无效或重复")
    key = str(p.get("request_key") or "").strip()
    if not key or len(key)>60: raise InvalidRequest("批量提交标识无效")
    conn = repo.conn
    conn.commit(); conn.execute("begin immediate")
    try:
        a = assessment(repo,user,p["assessment_id"])
        if a["grading_status"] == "published": raise StateConflict("已发布的考试请使用结果更正")
        for record in records:
            r,_ = _response(repo,user,record["response_id"])
            if r["assessment_id"] != a["id"]: raise InvalidRequest("所选作答不属于本次考试")
        for index,record in enumerate(records):
            review_or_correct(repo,user,dict(record,reason=p.get("reason",""),request_key=key+"-"+str(index)),_batch=True)
        conn.commit()
        return {"message":"已批量确认%s条作答" % len(records),"count":len(records)}
    except Exception:
        conn.rollback(); raise

def review_or_correct(repo,user,p,correction=False, _batch=False):
    conn=repo.conn
    if not _batch:
        conn.execute("begin immediate")
    try:
        r,a=_response(repo,user,p["response_id"])
        if (a["grading_status"]=="published") != correction:
            raise StateConflict("请在发布前使用复核，发布后使用结果更正")
        reason=str(p.get("reason") or "").strip()
        key=str(p.get("request_key") or "").strip()
        answer=p.get("answer",r["final_answer"] or "")
        outcome=p.get("outcome")
        code=p.get("reason_code","teacher_review")
        if code not in ("teacher_review","extraction_error","external_error","judgment_error"):
            raise InvalidRequest("此入口仅支持作答或结果更正；身份和标准答案修订需另行核对")
        if (correction and not reason) or len(reason)>2000 or not key or len(key)>100 or not isinstance(answer,str) or outcome not in ("correct","wrong","blank"):
            raise InvalidRequest("请填写答案、已确认结果及提交标识；发布后更正需填写依据")
        if outcome == 'blank' and answer.strip() == UNREADABLE_ANSWER:
            answer = ''
        score_evidence=conn.execute('select imported_score from response_evidence where response_id=? and imported_score is not null limit 1',(r['id'],)).fetchone()
        score_only=bool(score_evidence and not (r['initial_answer'] or '').strip())
        if score_only and not answer.strip() and outcome=='blank':
            raise InvalidRequest('仅得分记录不能改为空白')
        if not score_only and (outcome=="blank") != (not answer.strip()):
            raise InvalidRequest("空白结果与原始答案不一致")
        prior=conn.execute("select * from response_decisions where response_id=? and request_key=?",(r["id"],key)).fetchone()
        if prior:
            if (prior["answer"],prior["outcome"],prior["reason"],prior["reason_code"])!=(answer,outcome,reason,code):
                raise StateConflict("重复请求内容不一致")
            if not _batch: conn.rollback()
            return {"message":"已处理，未重复写入"}
        expected=p.get("expected_decision_id")
        if not expected or expected!=r["effective_decision_id"]:
            raise StateConflict("这条作答已经变化，请刷新后重新核对")
        if correction and not p.get("confirm"):
            token=digest([r["id"],expected,answer,outcome,reason,code])
            active_count=conn.execute("""select count(*) from wrong_questions where student_id=? and question_id=?
                            and is_active=1 and response_id<>?""",(r["student_id"],r["question_id"],r["id"])).fetchone()[0]
            conn.rollback()
            return dict(preview=True,preview_token=token,message="请核对更正影响后确认保存。",
                        impact=dict(initial_answer=r["initial_answer"],old_answer=r["final_answer"],new_answer=answer,
                                    old_outcome=r["outcome"],new_outcome=outcome,other_wrong_sources=active_count,
                                    practice="本来源停止到期练习；历史尝试保留" if outcome=="correct" else "保留错误来源；新增错误从生效次日安排",statistics="本次测评及标签统计同步更新"))
        if correction and p.get("preview_token")!=digest([r["id"],expected,answer,outcome,reason,code]):
            raise StateConflict("更正预览无效，请重新核对")
        s=conn.execute("select * from question_version_snapshots where id=?",(r["snapshot_id"],)).fetchone()
        decision=snapshot_decision(conn,s,user["school_id"],answer)
        previous=conn.execute("select evidence_id from response_decisions where id=?",(expected,)).fetchone()
        eid=previous[0] if previous else None
        if answer!=(r["final_answer"] or ""):
            eid=identifier("evidence")
            conn.execute("""insert into response_evidence(id,response_id,raw_answer,normalized_answer,extraction_method,created_at)
                           values(?,?,?,?,?,?)""",(eid,r["id"],answer,decision["normalized_answer"],"teacher_correction",timestamp()))
        did=_decision(conn,user,r["id"],eid,outcome,answer,decision["outcome"],None,
                      "teacher_correction" if correction else "teacher_review",code,reason,decision["answer_version"],expected,key)
        if not correction:
            conn.execute("update student_responses set initial_answer=? where id=?",(answer,r["id"]))
        elif r["outcome"] not in ("wrong","blank") and outcome in ("wrong","blank"):
            conn.execute("update student_responses set effective_from=? where id=?",(timestamp(),r["id"]))
        conn.execute("update response_review_items set status='resolved',resolved_by=?,resolved_at=?,resolution_note=? where response_id=? and status='open'",
                     (user["id"],timestamp(),reason,r["id"]))
        if correction:
            _sync_wrong(conn,conn.execute("select * from student_responses where id=?",(r["id"],)).fetchone())
            _publication(conn,user,a["id"],"correction")
        _audit(conn,user,"response_corrected" if correction else "response_reviewed",r["id"],{"decision_id":did,"reason":reason})
        if not _batch: conn.commit()
        return dict(message="更正已生效；首次记录和历史练习保留" if correction else "作答已复核",decision_id=did)
    except Exception:
        if not _batch: conn.rollback()
        raise
