"""Accessible, outcome-only student and teacher workspaces."""
from collections import Counter, defaultdict
import hashlib
import json
import re
from urllib.parse import quote
from .document_models import ASSET_URI_RE
from .repository import loads
from .exam_views import esc, image_html
from .learning import LABELS, progress, snapshot
from .question_content import render_snapshot_options, render_snapshot_solution, snapshot_content
from .question_rendering import render_question
from .question_difficulty import statistics, badge, badges
from .fill_rules import UNITS, instructions, reference_answer
from .teacher_workspace import navigation, overview
from .exam_workflow import classes as exam_classes, scope_label
from .exam_statistics import question_statistics, is_confirmed, choice_answer, choice_result_label


QUESTION_TYPE_LABELS = {
    "single_choice": "单选",
    "multiple_choice": "多选",
    "fill": "填空",
    "short_answer": "简答",
    "structured": "解答题",
    "experiment": "实验题",
}


def _question_document_asset_url(conn, rows, document, school_id):
    question_ids = [row["id"] for row in rows]
    placeholders = ",".join("?" for _ in question_ids)
    assets = conn.execute(
        "select id,question_id from exam_assets where school_id=? and student_id is null and question_id in (%s)"
        % placeholders,
        [school_id, *question_ids],
    ).fetchall()
    assets_by_question = defaultdict(set)
    for asset in assets:
        assets_by_question[asset["question_id"]].add(asset["id"])

    markdown_fields = [document.get("stem_md", "")]
    markdown_fields.extend(item.get("markdown", "") for item in document.get("options", []))
    for child in document.get("children", []):
        markdown_fields.append(child.get("stem_md", ""))
        markdown_fields.extend(item.get("markdown", "") for item in child.get("options", []))
    source_asset_ids = {
        asset_id
        for value in markdown_fields
        for asset_id in ASSET_URI_RE.findall(value or "")
    }
    legacy_ids = {}
    for row in rows:
        for asset_id in source_asset_ids:
            legacy_id = "docmedia-" + hashlib.sha256(
                (row["id"] + ":" + asset_id).encode("utf-8")
            ).hexdigest()[:32]
            if legacy_id in assets_by_question[row["id"]]:
                legacy_ids.setdefault(asset_id, legacy_id)

    return lambda asset_id: (
        "/exam-media?id=" + quote(legacy_ids[asset_id], safe="")
        if asset_id in legacy_ids
        else None
    )


def _question_tags_for_rows(repo, rows):
    by_question = []
    combined = {"knowledge": set(), "ability": set(), "literacy": set()}
    for row in rows:
        tags = repo.tags_for_question(row["id"])
        by_question.append((row, tags))
        for tag in tags:
            if tag["tag_type"] in combined:
                combined[tag["tag_type"]].add(tag["tag_id"])
    return by_question, combined


def _question_tag_pills(tags):
    labels = {"knowledge": "知识点", "ability": "能力", "literacy": "素养"}
    if not tags:
        return '<span class="question-tag-empty">尚未标注</span>'
    return "".join(
        '<span class="pill %s">%s · %s</span>'
        % (esc(tag["tag_type"]), labels.get(tag["tag_type"], "标签"), esc(tag["name"]))
        for tag in tags
    )


def _legacy_question_preview(conn, row, school_id):
    options = loads(row["options_json"], {})
    if isinstance(options, list):
        options = {chr(65 + index): value for index, value in enumerate(options)}
    option_html = ""
    if isinstance(options, dict) and options:
        option_html = '<ol class="question-options">%s</ol>' % "".join(
            '<li><span class="option-key">%s.</span> %s</li>'
            % (esc(key), esc(value))
            for key, value in options.items()
        )
    image_ids = conn.execute(
        "select id from exam_assets where question_id=? and school_id=? and student_id is null order by rowid",
        (row["id"], school_id),
    ).fetchall()
    return (
        '<article class="question-content"><div class="question-stem">%s</div>%s%s</article>'
        % (esc(row["stem"]), option_html, "".join(image_html(item["id"]) for item in image_ids))
    )


def _teacher_question_groups(repo, user):
    c = repo.conn
    rows = c.execute(
        """select q.*,binding.group_id,binding.child_key,revision.document_json,
                  revision.review_state as content_review_state
           from questions q
           left join question_content_bindings binding on binding.question_id=q.id
           left join question_content_groups content_group
             on content_group.id=binding.group_id and content_group.school_id=q.school_id
           left join question_content_revisions revision
             on revision.id=content_group.current_revision_id and revision.group_id=content_group.id
           where q.school_id=?
           order by q.created_at desc,q.id""",
        (user["school_id"],),
    ).fetchall()
    grouped = {}
    for row in rows:
        item = dict(row)
        item["options"] = loads(item.get("options_json"), {})
        item["media"] = loads(item.get("media_json"), [])
        item["group_key"] = item.get("group_id") or item["id"]
        grouped.setdefault(item["group_key"], []).append(item)

    def source_number(rows):
        raw_document = rows[0].get("document_json")
        try:
            document = loads(raw_document, None) if raw_document else None
        except (TypeError, ValueError):
            document = None
        return str(
            (document or {}).get("number")
            or next(
                (row.get("original_question_number") for row in rows if row.get("original_question_number")),
                "",
            )
            or ""
        ).strip()

    source_number_counts = Counter(source_number(rows) for rows in grouped.values())
    difficulty = statistics(c, [row['id'] for row in rows])
    cards = []
    for group_index, (group_key, group_rows) in enumerate(grouped.items(), start=1):
        raw_document = group_rows[0].get("document_json")
        try:
            document = loads(raw_document, None) if raw_document else None
        except (TypeError, ValueError):
            document = None
        if not isinstance(document, dict) or not isinstance(document.get("children", []), list):
            document = None

        if document and document.get("children"):
            child_order = {child.get("key"): index for index, child in enumerate(document["children"])}
            child_labels = {child.get("key"): child.get("label", "") for child in document["children"]}
            group_rows.sort(key=lambda row: child_order.get(row.get("child_key"), len(child_order)))
            for row in group_rows:
                row["child_label"] = child_labels.get(row.get("child_key"), "")
            expected_keys = set(child_order)
            actual_keys = {row.get("child_key") for row in group_rows}
            complete = expected_keys == actual_keys and len(group_rows) == len(expected_keys)
        else:
            complete = len(group_rows) == 1

        by_question, tag_ids = _question_tags_for_rows(repo, group_rows)
        question_ids = [row["id"] for row in group_rows]
        from .question_bank import tags_ready
        tagged = all(tags_ready(repo,row['id'],tags) for row,tags in by_question)
        content_verified = not document or group_rows[0].get("content_review_state") == "verified"
        selectable = complete and content_verified and tagged
        number = source_number(group_rows)
        title = "题库题目 %02d" % group_index
        source_label = "原卷题号：第%s题" % number if number else "原卷题号：待确认"
        number_warning = ""
        if not number:
            number_warning = "题号待确认，入卷前请对照原卷补齐。"
        elif source_number_counts[number] > 1:
            number_warning = "原卷题号重复，答案导入可能无法唯一匹配；请对照原卷核对。"
        stable_id = str(group_key)[-12:]
        child_count = len((document or {}).get("children", [])) or len(group_rows)
        type_ids = sorted({row["question_type"] for row in group_rows})
        type_text = "、".join(QUESTION_TYPE_LABELS.get(kind, kind) for kind in type_ids)
        all_text = " ".join(
            [title, source_label, stable_id]
            + [row["stem"] for row in group_rows]
            + [tag["name"] for _, tags in by_question for tag in tags]
        )
        if document:
            preview = render_question(
                document,
                asset_url=_question_document_asset_url(c, group_rows, document, user["school_id"]),
            )
        else:
            preview = "".join(_legacy_question_preview(c, row, user["school_id"]) for row in group_rows)

        difficulty_html = '<div class="question-difficulty-list">' + ''.join(badge(difficulty[row['id']], row.get('child_label', '')) for row in group_rows) + '</div>'

        if not complete:
            disabled_reason = "这道大题仍有小问未完整入库，暂不能加入试卷。"
        elif not content_verified:
            disabled_reason = "原题结构尚未完成复核，暂不能加入试卷。"
        elif not tagged:
            disabled_reason = "请先在题库确认每个小问的标签，至少选择一个知识点；能力和素养可按依据留空。"
        else:
            disabled_reason = ""

        warning_html = (
            '<p class="question-pick-warning">%s</p>' % esc(number_warning)
            if number_warning
            else ""
        )

        labels = "".join(
            '<li><strong>%s</strong><div class="question-tag-list">%s</div></li>'
            % (
                esc((row.get("child_label") or row.get("original_question_number") or "本题")),
                _question_tag_pills(tags),
            )
            for row, tags in by_question
        )
        hidden_ids = "".join(
            '<input type="hidden" name="questions" value="%s" disabled>' % esc(question_id)
            for question_id in question_ids
        )
        cards.append(
            '<article class="question-pick-card" data-question-card data-group-key="%s" '
            'data-search="%s" data-knowledge-ids="%s" data-ability-ids="%s" '
            'data-literacy-ids="%s" data-type-ids="%s" data-question-ids="%s" '
            'data-title="%s" data-child-count="%s" data-selectable="%s">'
            '<header class="question-pick-heading"><label class="question-pick-toggle-label">'
            '<input type="checkbox" data-group-toggle aria-label="将%s整题加入试卷" %s %s>'
            '<span>整题加入试卷</span></label><div><h3>%s</h3><p>%s · %s · %s 个小问</p><p class="question-pick-meta">稳定 ID <code>%s</code></p></div></header>'
            '%s<details class="question-pick-preview-details"><summary>展开题干与全部小问</summary><div class="question-pick-preview" data-question-preview-body>%s</div></details>'
            '<details class="question-tag-details"><summary>各小问标签</summary><ol class="question-tag-breakdown">%s</ol></details>'
            '<p class="question-pick-disabled"%s>%s</p>%s</article>'
            % (
                esc(group_key),
                esc(all_text.lower()),
                esc(" ".join(sorted(tag_ids["knowledge"]))),
                esc(" ".join(sorted(tag_ids["ability"]))),
                esc(" ".join(sorted(tag_ids["literacy"]))),
                esc(" ".join(type_ids)),
                esc(json.dumps(question_ids, ensure_ascii=False)),
                esc(title + " · " + source_label),
                child_count,
                "true" if selectable else "false",
                esc(title),
                "" if selectable else "disabled",
                "" if selectable else "aria-describedby=\"pick-note-%s\"" % esc(group_key),
                esc(title),
                esc(source_label),
                esc(type_text or "未分类"),
                child_count,
                stable_id,
                warning_html + difficulty_html,
                difficulty_html + preview,
                labels,
                "" if selectable else ' id="pick-note-%s"' % esc(group_key),
                esc(disabled_reason),
                '<div class="question-pick-hidden-ids" hidden>%s</div>' % hidden_ids,
            )
        )
    return cards


def form(action, body):
    method = ' method="post"' if action == 'answers' else ''
    return '<form class="learning-form" data-action="%s"%s>%s<div role="status"></div></form>' % (action, method, body)

def hidden(k,v): return '<input type="hidden" name="%s" value="%s">'%(esc(k),esc(v))
def select(name, rows, selected=None): return '<select name="%s" required><option value="">请选择</option>%s</select>'%(name,''.join('<option value="%s"%s>%s</option>'%(esc(k),' selected' if k == selected else '',esc(v)) for k,v in rows))
def tags(s, user=None):
    labels = {'knowledge': '知识点', 'ability': '能力', 'literacy': '素养'}
    items = []
    for t in loads(s['tag_snapshot_json'], []):
        kind = t.get('tag_type')
        if kind not in labels:
            continue
        name = t.get('name') or ''
        tid = t.get('tag_id') or ''
        if user and tid:
            href = (
                'app?module=bank&%s=%s' % (kind, quote(tid))
                if user.get('role') == 'student'
                else 'question-bank?tag_family=%s&tag_id=%s' % (kind, quote(tid))
            )
            items.append(
                '<a class="pill %s" href="%s" title="前往题库查看相关题目">%s：%s</a> '
                % (esc(kind), esc(href), labels[kind], esc(name))
            )
        else:
            items.append('<span class="pill">%s：%s</span> ' % (labels[kind], esc(name)))
    return '<p>' + ''.join(items) + '</p>'
def images(c,q): return ''.join(image_html(r[0]) for r in c.execute('select id from exam_assets where question_id=?',(q,)))
def question_fragment(c, snapshot_row, user, base_path="", include_solution=False, include_options=True, whole_group=False, *, difficulty_stats=None, content=None, report_source='', report_context=''):
    from .question_content import _snapshot_asset_url
    from .question_reports import button, revision_units

    binding = content if content is not None else snapshot_content(c, snapshot_row['id'], user['school_id'])
    members = [(snapshot_row, binding['child_key'] if binding else '')]
    labels = {}
    if binding:
        labels = {part['key']: part.get('label', part['key']) for part in binding['document'].get('children', [])}
        if whole_group:
            related = c.execute("""select s.id,s.question_id,s.assessment_id,s.question_version,s.position,
                       coalesce(correction.child_key,b.child_key,'') child_key
                from question_version_snapshots s
                left join snapshot_content_bindings b on b.snapshot_id=s.id
                left join historical_content_corrections correction on correction.snapshot_id=s.id and correction.state='active'
                where coalesce(correction.revision_id,b.revision_id)=? and s.assessment_id=? order by s.position""",
                (binding['revision_id'], snapshot_row['assessment_id'])).fetchall()
            by_child = {r['child_key']: r for r in related}
            by_child[binding['child_key']] = snapshot_row
            members = [(r, key) for key, r in by_child.items()]
    units = [(r['question_id'], labels.get(key, '')) for r, key in members]
    scoped_stats = difficulty_stats if (difficulty_stats is not None and all(qid in difficulty_stats for qid, _ in units)) else None
    difficulty = badges(c, units, stats=scoped_stats)
    reports = {}
    if report_source and user['role'] == 'student':
        for row, key in members:
            reports[key] = button(
                c, user, report_source, row['question_id'], row['question_version'],
                revision=binding['revision_id'] if binding else '', child=key,
                label=labels.get(key, '') or '作答序号 %s' % row['position'],
                context=report_context, snapshot=row['id'], assessment=row['assessment_id'],
            )
        # A partial paper may show siblings via the parent document that have
        # no separate snapshot in this assessment. Preserve the visible parent
        # revision, using its anchor snapshot for assessment access and location.
        if whole_group and binding and set(labels).difference(reports):
            for unit in revision_units(c, user['school_id'], binding['revision_id']):
                key = unit['child_key']
                if key in labels and key not in reports:
                    reports[key] = button(
                        c, user, report_source, unit['question_id'], None,
                        revision=binding['revision_id'], child=key, label=labels[key],
                        context=report_context, snapshot=snapshot_row['id'],
                        assessment=snapshot_row['assessment_id'],
                        visible_question_id=snapshot_row['question_id'],
                    )
    if binding:
        return difficulty + render_question(
            binding["document"],
            asset_url=_snapshot_asset_url(snapshot_row["id"], base_path, include_solution, whole_group),
            include_solution=include_solution,
            child_key=None if whole_group else binding["child_key"] or None,
            include_options=include_options,
            compact_layout=True,
            report_buttons=reports,
        )
    options=loads(snapshot_row['options_json'],{})
    if isinstance(options,list): options={chr(65+i):v for i,v in enumerate(options)}
    document=dict(number='',kind=snapshot_row['question_type'] if 'question_type' in snapshot_row.keys() else 'fill',stem_md=snapshot_row['stem'],children=[],options=[dict(key=k,markdown=v) for k,v in options.items()])
    old = render_question(document,include_options=include_options,compact_layout=True,report_buttons=reports) + '<div class="legacy-question-images">'+images(c,snapshot_row['question_id'])+'</div>'
    return difficulty + old


def _unmatched_answer_cards(c, assessment_id):
    cards = c.execute(
        "select * from unmatched_answer_cards where assessment_id=? order by created_at,id",
        (assessment_id,),
    ).fetchall()
    if not cards:
        return ""
    students_by_class = defaultdict(list)
    for row in c.execute("""select u.id,u.display_name,u.student_no,g.name class_name
        from assessment_participants p join users u on u.id=p.student_id
        join class_groups g on g.id=u.class_id
        where p.assessment_id=? and p.status='present' and u.status='active'
        order by g.name,u.display_name""", (assessment_id,)):
        students_by_class[row["class_name"]].append((row["id"], "%s · %s%s" % (
            row["class_name"], row["display_name"],
            (" · " + row["student_no"]) if row["student_no"] else "")))
    pending = [card for card in cards if card["status"] == "awaiting_student"]
    assigned = len(cards) - len(pending)
    body = ['<section class="unmatched-answer-cards"><h3>待指定学生的答题卡（%s）</h3>' % len(pending)]
    body.append('<p>这些答卷已独立保存作答和评分，尚未关联学生；指定后会通过作答导入流程加入考试。%s</p>' %
                ("已指定 %s 份。" % assigned if assigned else ""))
    if not pending:
        body.append('<p>当前没有等待指定学生的答题卡。</p>')
    for card in pending:
        records = loads(card["records_json"], [])
        body.append('<article class="unmatched-answer-card"><h4>%s · 原 PDF 正面第%s页、背面第%s页</h4>' %
                    (esc(card["class_name"]), card["front_page"], card["back_page"]))
        body.append('<p>来源：%s；卷面姓名识别：%s。%s</p>' %
                    (esc(card["source_file"]), esc(card["detected_name"] or "未识别"), esc(card["identity_note"])))
        front_url = 'exam-unmatched-card-media?id=%s&side=front' % quote(card["id"])
        back_url = 'exam-unmatched-card-media?id=%s&side=back' % quote(card["id"])
        body.append('<details><summary>查看原始答题卡正反面</summary><div class="unmatched-card-images">'
                    '<img src="%s" alt="答题卡正面，第%s页" loading="lazy">'
                    '<img src="%s" alt="答题卡背面，第%s页" loading="lazy">'
                    '</div></details>' % (front_url, card["front_page"], back_url, card["back_page"]))
        body.append('<table><tr><th>题号 / 小问</th><th>识别到的作答</th><th>批改得分</th><th>核分说明</th></tr>')
        for item in records:
            answer = item.get("answer", "")
            score = "—" if item.get("score") is None else "%s / %s" % (item["score"], item.get("max_score", "—"))
            body.append('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
                esc(item.get("label", item.get("number", ""))), esc(answer or "空白"), esc(score), esc(item.get("marking_note", ""))))
        body.append('</table>')
        body.append(form('unmatched-cards', hidden('operation', 'assign') +
                         hidden('card_id', card["id"]) +
                         '<label>指定学生%s</label>' % select('student_id', students_by_class[card["class_name"]]) +
                         '<button>指定并导入作答</button>'))
        body.append(form('unmatched-cards', hidden('operation', 'delete') +
                         hidden('card_id', card["id"]) +
                         '<button data-delete-unmatched-card="%s">删除这张答题卡</button>' %
                         esc(card["detected_name"] or "未识别姓名")))
        body.append('</article>')
    body.append('</section>')
    return ''.join(body)


def _student_answer_cards(c, assessment_id):
    from .response_workflow import student_answer_fingerprint
    students = [dict(r) for r in c.execute("""select u.id,u.display_name,g.name class_name,
        (select count(*) from student_responses r where r.assessment_id=p.assessment_id and r.student_id=u.id) response_count
        from assessment_participants p join users u on u.id=p.student_id
        join class_groups g on g.id=u.class_id where p.assessment_id=? and p.status='present'
        and u.status='active' order by g.name,u.display_name""", (assessment_id,))]
    body = ['<section class="student-answer-cards"><h3>查看学生答题卡 / 重新指定作答</h3>'
            '<p>先选择班级或搜索姓名，再选择学生查看答题卡和作答记录。</p>']
    class_names = sorted({student["class_name"] for student in students})
    body.append('<div class="student-card-filters"><label>班级筛选<select data-card-class>'
                '<option value="">全部班级</option>%s</select></label>' % ''.join(
                    '<option value="%s">%s</option>' % (esc(name), esc(name)) for name in class_names))
    body.append('<label>搜索姓名<input type="search" data-card-search placeholder="输入学生姓名" autocomplete="off"></label>'
                '<label>学生姓名<select data-card-student><option value="">请选择学生</option></select></label></div>'
                '<p data-card-selection-status role="status">请选择学生查看答题卡。</p>')
    for student in students:
        uid = student["id"]
        rows = c.execute("""select r.*,s.position from student_responses r
            join question_version_snapshots s on s.id=r.snapshot_id
            where r.assessment_id=? and r.student_id=? order by s.position""", (assessment_id, uid)).fetchall()
        body.append('<article class="unmatched-answer-card student-card-panel" id="student-card-%s" '
                    'data-student-id="%s" data-student-name="%s" data-class-name="%s" hidden>'
                    '<h4>%s · %s · %s条作答</h4>' %
                    (esc(uid), esc(uid), esc(student["display_name"]), esc(student["class_name"]),
                     esc(student["class_name"]), esc(student["display_name"]), len(rows)))
        if not rows:
            body.append('<p>该学生尚无作答记录。</p></article>')
            continue
        cards = c.execute("select * from unmatched_answer_cards where assessment_id=? and assigned_student_id=? and status='assigned'",
                          (assessment_id, uid)).fetchall()
        if cards:
            body.append(_review_card_viewer(c, assessment_id, rows[0], {'position': 11}))
        if not cards:
            body.append('<p>尚未保存关联的答题卡图片。</p>')
        body.append('<table><tr><th>作答序号</th><th>学生答案</th><th>得分 / 满分</th></tr>')
        for row in rows:
            evidence = c.execute("select * from response_evidence where response_id=? order by rowid desc limit 1", (row["id"],)).fetchone()
            score = '—'
            if evidence and evidence["imported_score"] is not None:
                score = '%s / %s' % (evidence["imported_score"], evidence["imported_max_score"] or '—')
            body.append('<tr><td>%s</td><td>%s</td><td>%s</td></tr>' % (row["position"], esc(row["final_answer"] or '空白 / 仅得分'), esc(score)))
        body.append('</table>')
        targets = [(t["id"], t["display_name"]) for t in students if t["class_name"] == student["class_name"] and t["id"] != uid and not t["response_count"]]
        body.append(form('unmatched-cards', hidden('operation', 'reassign') + hidden('assessment_id', assessment_id) +
                         hidden('source_student_id', uid) + hidden('response_fingerprint', student_answer_fingerprint(rows)) +
                         '<label>重新指定给%s</label>' % select('student_id', targets) +
                         '<label>更正原因<input name="reason" required maxlength="1000" placeholder="核对原卡姓名后填写"></label>' +
                         '<label><input type="checkbox" required>已核对原卡，确认转移以上全部作答</label><button>确认重新指定作答</button>'))
        body.append('</article>')
    body.append('</section>')
    return ''.join(body)


def answer_controls(c, snapshot_row, user, base_path=""):
    option_rows = render_snapshot_options(c, snapshot_row["id"], user["school_id"], base_path)
    multiple = snapshot_row["question_type"] == "multiple_choice"
    control_type = "checkbox" if multiple else "radio"
    if option_rows is not None:
        if option_rows:
            return "".join(
                '<label style="display:block;padding:10px"><input type="%s" name="answer" value="%s"> %s. %s</label>'
                % (control_type, esc(option["key"]), esc(option["key"]), option["html"])
                for option in option_rows
            )
        return '<p>%s</p><label>我的作答<textarea name="answer" rows="3"></textarea></label>' % esc(instructions(loads(snapshot_row['grading_rule_json'],{})))
    options = loads(snapshot_row["options_json"], {})
    if isinstance(options, list):
        options = {chr(65 + index): value for index, value in enumerate(options)}
    if snapshot_row["question_type"] in ("single_choice", "multiple_choice"):
        return "".join(
            '<label style="display:block;padding:10px"><input type="%s" name="answer" value="%s"> %s. %s</label>'
            % (control_type, esc(key), esc(key), esc(value))
            for key, value in options.items()
        )
    return '<p>%s</p><label>我的作答<textarea name="answer" rows="3"></textarea></label>' % esc(instructions(loads(snapshot_row['grading_rule_json'],{})))
def fill_question_context(s):
    try:
        question_type = s.get('question_type') if hasattr(s, 'get') else s['question_type']
    except (KeyError, IndexError):
        return ''
    if question_type != 'fill': return ''
    return '<p class="fill-question-context"><strong>完整填空题：</strong>本题按空拆分统计；下方原题展示完整大题题干、图示和全部空，本条记录对应其中当前错空。</p>'

def question_part_context(c, snapshot_row, school_id):
    content = snapshot_content(c, snapshot_row["id"], school_id)
    if not content or not content.get("child_label"):
        return ''
    label = esc(content["child_label"])
    return '<p class="question-part-context"><strong>本次作答对应：%s小问。</strong>完整题干和其他小问一并展示。</p>' % label
def footer(): return '<link rel="stylesheet" href="assets/learning-responses.css?v=20261216"><script src="assets/learning.js?v=20261230-webview83-v3" defer></script>'
def base(user,title="错题与学习记录"):
    if user['role']=='student':
        return '<section class="panel learning"><h1>历史考试与作答</h1><nav><a href="app">学生首页</a> · <a href="app?module=history">历史测试</a></nav><p>这里保留考试首次作答与导入得分，后续练习不会覆盖这些记录。</p>'
    return '<section class="panel learning"><h1>%s</h1><nav><a href="teacher">教师工作台</a> · <a href="exams">周测与首次作答</a></nav><p>知识点、能力标签用于关联练习，不能凭一道题判断已经掌握。</p>'%esc(title)


def practice_history(c, user, wrong):
    rows = c.execute("""select a.answer,a.outcome,a.submitted_at from redo_attempts a
        join wrong_questions w on w.id=a.wrong_question_id
        where a.student_id=? and w.question_id=? and a.school_id=?
        order by a.submitted_at,a.id""", (user['id'],wrong['question_id'],user['school_id'])).fetchall()
    if not rows:
        return '<p>尚无后续复习记录。</p>'
    return '<h4>后续复习记录</h4><ol>' + ''.join('<li>%s · 选择：%s · %s</li>' %
        (esc(r['submitted_at']),esc(r['answer']) or '空白',LABELS[r['outcome']]) for r in rows) + '</ol>'

def student(repo,user,params,base_path=""):
    from .student_learning import page
    return page(repo,user,params,base_path)


def first_answer_label(conn, response_id, answer):
    if answer:
        return esc(answer)
    scored=conn.execute('select 1 from response_evidence where response_id=? and imported_score is not null limit 1',(response_id,)).fetchone()
    return '未导入答案（仅得分）' if scored else '空白'


def metrics(repo,uid):
    c=repo.conn;groups=defaultdict(lambda:dict(q=set(),attempts=0,correct=0,wrong=0,blank=0))
    rows=c.execute("select r.question_id,r.outcome,s.tag_snapshot_json from student_responses r join question_version_snapshots s on s.id=r.snapshot_id join assessment_sessions a on a.id=r.assessment_id join assessment_participants participant on participant.assessment_id=r.assessment_id and participant.student_id=r.student_id where participant.status='present' and r.student_id=? and a.grading_status='published' union all select w.question_id,a.outcome,s.tag_snapshot_json from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id join student_responses r on r.id=w.response_id join question_version_snapshots s on s.id=r.snapshot_id where a.student_id=? and a.purpose='verify'",(uid,uid)).fetchall()
    for r in rows:
        if r['outcome']=='pending': continue
        seen=set()
        for t in loads(r['tag_snapshot_json'],[]):
            key=(t['tag_type'],t['tag_id'])
            if key in seen or t['tag_type'] not in ('knowledge','ability'): continue
            seen.add(key);g=groups[(t['tag_type'],t['name'])];g['q'].add(r['question_id']);g['attempts']+=1;g[r['outcome']]+=1
    graph=['<details><summary>展开知识点与能力关联图</summary><div style="overflow:auto"><svg role="img" aria-label="知识点和能力与练习题关联图" width="900" height="%s" xmlns="http://www.w3.org/2000/svg">'%max(150,45*len(groups)+60)]
    for i,(key,g) in enumerate(groups.items()):
        y=45*i+35
        graph.append('<path d="M100 %s H260" stroke="#65a5a2"/><text x="12" y="%s" fill="#183c48">%s</text><a href="app?tag=%s#wrong"><rect x="260" y="%s" width="600" height="34" rx="8" fill="#e8f5f3"/><text x="274" y="%s" fill="#164b49">%s · %s 道题</text></a>'%(y,y+5,'知识点' if key[0]=='knowledge' else '能力',quote(key[1]),y-20,y+3,esc(key[1]),len(g['q'])))
    graph.append('</svg></div></details>')
    return ''.join(graph)+'<p>原测与每次独立验证均计入尝试；看过解析后的学习练习单独保留，不计入正确率。</p><table><tr><th>关联标签</th><th>不同题数</th><th>作答次数</th><th>正确率</th></tr>'+''.join('<tr><td>%s</td><td>%s</td><td>%s</td><td>%.1f%%</td></tr>'%('<a href="app?tag='+quote(k[1])+'#wrong">'+esc(k[1])+'</a>',len(g['q']),g['attempts'],100*g['correct']/g['attempts']) for k,g in groups.items())+'</table>'


def _teacher_learning_evidence(repo, assessments):
    """Use published snapshots and independent redo evidence in the teacher's scope."""
    c=repo.conn
    students={}
    knowledge={}
    for assessment in assessments:
        if assessment['grading_status'] != 'published':
            continue
        rows=c.execute("""select r.*,u.display_name,u.student_no,student_class.name student_class_name,s.tag_snapshot_json from student_responses r
            join users u on u.id=r.student_id
            join class_groups student_class on student_class.id=u.class_id
            join question_version_snapshots s on s.id=r.snapshot_id
            join assessment_participants p on p.assessment_id=r.assessment_id and p.student_id=r.student_id
            where r.assessment_id=? and p.status='present'""",(assessment['id'],)).fetchall()
        wrongs={w['response_id']:dict(w) for w in c.execute('select * from wrong_questions where assessment_id=? and is_active=1',(assessment['id'],))}
        attempts_by_wrong=defaultdict(list)
        for attempt in c.execute("select a.wrong_question_id,a.outcome from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id where w.assessment_id=? and w.is_active=1 and a.purpose='verify'",(assessment['id'],)):
            attempts_by_wrong[attempt['wrong_question_id']].append(attempt)
        for row in rows:
            student=students.setdefault((row['student_class_name'],row['student_id']),
                dict(name=row['display_name'],student_no=row['student_no'] or '',wrong=0,due=0,pending=0,consolidated=0,stages=[0,0,0,0]))
            wrong=wrongs.get(row['id'])
            state=progress(c,dict(wrong)) if wrong else None
            if state:
                student['wrong']+=1
                if state.get('is_mastered'):
                    student['stages'][3]+=1
                elif state['count']>=2:
                    student['stages'][2]+=1
                elif state['count']==1:
                    student['stages'][1]+=1
                else:
                    student['stages'][0]+=1
                student['due']+=int(state['available'])
                student['pending']+=int(state['pending'])
                student['consolidated']+=int(bool(state.get('is_mastered')))
            attempts=attempts_by_wrong[wrong['id']] if wrong else []
            seen=set()
            for tag in loads(row['tag_snapshot_json'],[]):
                if tag['tag_type'] != 'knowledge' or tag['tag_id'] in seen:
                    continue
                seen.add(tag['tag_id'])
                key=(row['student_class_name'],row['student_id'],tag['tag_id'])
                evidence=knowledge.setdefault(key,dict(name=row['display_name'],tag=tag['name'],questions=set(),initial=0,correct=0,verify=0,verified=0,pending=0,consolidated=set()))
                evidence['questions'].add(row['question_id'])
                if row['outcome'] != 'pending':
                    evidence['initial']+=1
                    evidence['correct']+=int(row['outcome']=='correct')
                else:
                    evidence['pending']+=1
                evidence['verify']+=sum(a['outcome']!='pending' for a in attempts)
                evidence['verified']+=sum(a['outcome']=='correct' for a in attempts)
                evidence['pending']+=sum(a['outcome']=='pending' for a in attempts)
                if state and state.get('is_mastered'):
                    evidence['consolidated'].add(row['question_id'])
    from .teacher_progress import workspace
    return workspace(students, knowledge)

def teacher(repo,user,params,document_import_enabled=False):
    c=repo.conn
    module=(params.get('module') or [''])[0]
    titles={'intake':'题目入库','exams':'考试管理','progress':'学生复习进度','starmap':'知识星图','regions':'知识星图','graph':'诊断卡审核','review':'诊断卡审核'}
    nav_module = 'starmap' if module == 'regions' else 'graph' if module == 'review' else module
    body=['<section class="panel learning"><h1>%s</h1>' % titles.get(module,'教师工作台'), navigation(nav_module if nav_module in titles else '')]
    if module in ('starmap', 'regions'):
        from .starmap import page as starmap_page
        body[0] = body[0].replace('class="panel learning"', 'class="panel learning teacher-map-workspace"')
        body[1] = '<details class="map-module-switcher" open><summary>切换工作台模块</summary>' + body[1] + '</details>'
        return ''.join(body)+starmap_page(repo,user,params)+'</section>'+footer()
    if module in ('graph', 'review'):
        from .learning_graph import review_page
        body[0] = body[0].replace('class="panel learning"', 'class="panel learning teacher-graph-workspace"')
        body[1] = '<details class="atlas-module-switcher" open><summary>切换工作台模块</summary>' + body[1] + '</details>'
        return ''.join(body)+review_page(repo,user,params)+'</section>'+footer()
    if module not in titles:
        return ''.join(body)+overview()+'</section>'+footer()
    school_classes={row[0] for row in c.execute('select id from class_groups where school_id=?',(user['school_id'],))}
    assessments=[a for a in repo.assessment_overview(user['id']) if a['class_id'] in school_classes]
    if module == "exams":
        body.append(_assessment_list(assessments, '#new-exam'))

    nodes=c.execute('select id,name from knowledge_nodes where school_id=? and enabled=1 and deleted_at is null order by level,name',(user['school_id'],)).fetchall()
    abilities=c.execute('select id,name from ability_tags where school_id=? and enabled=1 and deleted_at is null order by name',(user['school_id'],)).fetchall()
    literacy=c.execute('select id,name from literacy_tags where school_id=? and enabled=1 and deleted_at is null order by level,name',(user['school_id'],)).fetchall()
    classes=c.execute('select id,name from class_groups where school_id=? order by name',(user['school_id'],)).fetchall()
    if user['role']=='teacher':
        classes=[r for r in classes if c.execute('select 1 from teacher_classes where teacher_id=? and class_id=?',(user['id'],r[0])).fetchone()]

    if module == "exams":
        from .question_bank import list_papers
        papers=list_papers(repo,user)
        available=exam_classes(c,user['school_id'])
        grades=list(dict.fromkeys(row['grade'] for row in available))
        grade_select='<select name="grade" data-exam-grade>'+''.join('<option value="%s"%s>%s</option>' % (esc(grade),' selected' if grade=='高三' else '',esc(grade)) for grade in grades)+'</select>'
        class_picker='<fieldset data-exam-classes><legend>班级（可多选，不选则为全年级）</legend><div class="exam-class-picker">'+''.join('<label data-grade="%s"><input type="checkbox" name="class_ids" value="%s">%s</label>' % (esc(row['grade']),esc(row['id']),esc(row['name'])) for row in available)+'</div><p data-exam-scope>未选择班级，默认全年级全部学生参加考试。</p></fieldset>'
        body.append('<section class="panel" id="new-exam"><h2>新建考试</h2><p>选择已保存的整套试卷。<a href="/question-bank">进入题库选题组卷</a></p>'+form('assessment','<label>试卷'+select('paper_id',[(p['id'],p['title']+' · '+str(p['question_count'])+' 道小题') for p in papers])+'</label><label>考试名称<input name="title" required maxlength="160"></label><label>年级'+grade_select+'</label>'+class_picker+'<label>日期<input name="date" type="date"></label><button>使用整套试卷创建考试</button>')+'</section>')


    if module == "intake":
        body.append('<section id="create" class="teacher-intake-section"><h2>题目入库</h2><p class="section-intro">按整份试卷导入，或手动录入一道题。导入后的题目会先进入复核，再纳入题库。</p><div class="teacher-intake-grid">')
        if document_import_enabled:
            body.append(
                '<article class="teacher-intake-card teacher-import-card"><p class="eyebrow">整卷导入</p>'
                '<h3>导入题目与答案文件</h3><p>上传题目与答案 DOCX 或 PDF，对照原件复核题目、图片和答案匹配，再批量入库。</p>'
                '<a class="button-link" href="/documents">导入文件与匹配答案</a></article>'
            )
        body.append(
            '<article class="teacher-intake-card"><p class="eyebrow">单题录入</p><h3>手动录入一道题</h3>'
            + form('question',
                '<label>完整题干<textarea name="stem" rows="4" required></textarea></label>'
                '<label>题型'+select('question_type',[('single_choice','单选'),('multiple_choice','多选'),('fill','填空')])+'</label>'
                '<label>选项（每行一项；填空题留空）<textarea name="options" rows="3"></textarea></label>'
                '<label>标准答案<textarea name="answer" rows="2" required></textarea></label>'
                '<fieldset data-fill-rule hidden disabled><legend>填空核对规则</legend>'
                '<label>核对方式'+select('fill_match',[('exact','原文匹配'),('aliases','多个可接受答案（每行一个）'),('numeric_quantity','数值与单位')]).replace('<option value="">请选择</option>','')+'</label>'
                '<p>规则无法确定的答案交教师复核；只影响这道新题，已发布周测不改判。</p>'
                '<div data-quantity-rule hidden><label>标准单位'+select('unit',[(u,u or '纯数值（无单位）') for u in UNITS]).replace(' required','').replace('<option value="">请选择</option>','')+'</label>'
                '<label><input type="checkbox" name="unit_required">学生必须填写单位</label>'
                '<label><input type="checkbox" name="allow_unit_conversion">允许同量纲单位换算</label>'
                '<label>绝对容差（按标准单位）<input name="absolute_tolerance" value="0" inputmode="decimal"></label>'
                '<label>相对容差（0—1，例如 0.01 表示 1%）<input name="relative_tolerance" value="0" inputmode="decimal"></label>'
                '<label>有效数字位数（可选，1—12）<input name="significant_figures" type="number" min="1" max="12"></label>'
                '<p>支持小数、数值分数和 e 科学计数；未知单位与表达式待复核。整数末尾零的精度不明确时也待复核。</p>'
                '</div></fieldset>'
                '<label>解析（可选）<textarea name="analysis" rows="3"></textarea></label>'
                '<label>原题图片（可选）<input type="file" class="question-image" accept="image/*"></label>'
                '<label>知识点'+select('knowledge',nodes)+'</label>'
                '<label>能力'+select('ability',abilities)+'</label>'
                '<label>素养'+select('literacy',literacy)+'</label>'
                '<button class="button-primary">保存单题</button>'
            )
            + '</article></div></section>'
        )

    if module != "progress":
        return ''.join(body)+'</section>'+footer()
    from .teacher_progress import page as progress_page
    body.append(progress_page(repo, user, params))
    allowed={a['id'] for a in assessments}
    pending=c.execute("select a.*,w.assessment_id,w.question_id,u.display_name,r.initial_answer,s.stem,s.grading_rule_json from redo_attempts a join wrong_questions w on w.id=a.wrong_question_id join users u on u.id=a.student_id join student_responses r on r.id=w.response_id join question_version_snapshots s on s.id=r.snapshot_id where w.is_active=1 and a.outcome='pending' order by a.submitted_at").fetchall()
    scoped_pending=[a for a in pending if a['assessment_id'] in allowed]
    body.append('<details class="review-secondary" id="review"><summary>待确认的重做 · %s 条</summary>' % len(scoped_pending))
    if not scoped_pending: body.append('<p>当前没有待确认的重做。</p>')
    for a in pending:
        if a['assessment_id'] not in allowed: continue
        body.append('<article><h3>%s</h3><p>%s</p><p>实际作答：%s</p><p>标准答案：%s</p>%s</article>'%(esc(a['display_name']),badge(statistics(c,[a['question_id']])[a['question_id']])+esc(a['stem']),esc(a['answer']),esc(reference_answer(loads(a['grading_rule_json'],{}))),form('review',hidden('attempt_id',a['id'])+select('outcome',[('correct','正确'),('wrong','错误'),('blank','空白')])+'<label>反馈（可选）<input name="feedback"></label><button>确认结果</button>')))
    body.append('</details><details class="review-secondary"><summary>按考试查看复习进度</summary><div class="teacher-evidence-table"><table><tr><th>班级 / 周测</th><th>到期题</th><th>待确认</th><th>三次已巩固</th></tr>')
    for a in assessments:
        ps=[progress(c,dict(w)) for w in c.execute('select * from wrong_questions where is_active=1 and assessment_id=?',(a['id'],))]
        body.append('<tr><td>%s / %s</td><td>%s</td><td>%s</td><td>%s</td></tr>'%(esc(scope_label(a)),esc(a['title']),sum(p['available'] for p in ps),sum(p['pending'] for p in ps),sum(bool(p.get('is_mastered')) for p in ps)))
    body.append('</table></div></details>')
    return ''.join(body)+'</section>'+footer()

def _exam_non_submission_records(c, assessment_id, participants, editable=True):
    students = [p for p in participants if p['status'] == 'not_submitted']
    if not students:
        return ''
    confirmations = {}
    for event in c.execute("""select a.detail_json, datetime(a.created_at, '+8 hours') confirmed_at,
        u.display_name confirmed_by from audit_events a left join users u on u.id=a.actor_id
        where a.resource_id=? and a.action='missing_submission_confirmed'
        order by a.created_at desc, a.rowid desc""", (assessment_id,)):
        detail = json.loads(event['detail_json'])
        confirmations.setdefault(detail['student_id'], {**dict(event), 'reason': detail.get('reason', '')})
    body = ['<details class="exam-non-submissions" open><summary>已确认缺缴（%s人，发布时跳过）</summary><table><tr><th>班级 / 学生</th><th>确认人</th><th>确认时间（北京时间）</th><th>备注</th><th>操作</th></tr>' % len(students)]
    for p in students:
        event = confirmations.get(p['student_id'], {})
        action = form('missing-student', hidden('assessment_id', assessment_id) + hidden('student_id', p['student_id']) + hidden('status', 'present') + '<button>撤销缺缴，恢复待录入</button>') if editable else '已发布'
        body.append('<tr><td>%s · %s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (esc(p['class_name']), esc(p['display_name']), esc(event.get('confirmed_by') or '—'), esc(event.get('confirmed_at') or '—'), esc(event.get('reason') or '—'), action))
    return ''.join(body) + '</table></details>'


def _exam_missing_records(c, assessment_id, participants, responses, questions):
    recorded = defaultdict(set)
    for response in responses:
        recorded[response['student_id']].add(response['snapshot_id'])
    present = [p for p in participants if p['status'] == 'present']
    missing = [(p, [q['position'] for q in questions if q['id'] not in recorded[p['student_id']]]) for p in present]
    no_cards = [p for p, positions in missing if not recorded[p['student_id']]]
    partial = [(p, positions) for p, positions in missing if positions and recorded[p['student_id']]]
    absent = [p for p in participants if p['status'] == 'absent']
    body = ['<section class="exam-missing-records"><h3>考试结果管理 · 缺失作答确认</h3>'
            '<p>勾选未交答卷的学生，确认后记为“缺缴”，保存确认人、时间及备注，发布时跳过这些学生。已有部分作答的学生需补齐缺失题目。</p>']
    body.append('<h4>没有作答记录，待教师确认（%s人）</h4>' % len(no_cards))
    if no_cards:
        items = ['<div class="exam-bulk-toolbar"><label class="exam-check"><input type="checkbox" data-bulk-all>全选</label><span data-bulk-count>已选0人</span></div><ul class="exam-confirm-list">']
        for p in no_cards:
            items.append('<li><label class="exam-check"><input type="checkbox" name="student_ids" value="%s" data-bulk-item><span>%s · %s</span></label></li>' % (esc(p['student_id']),esc(p['class_name']),esc(p['display_name'])))
        items.append('</ul><label>缺缴备注（选填）<input name="reason" maxlength="1000" placeholder="可以不填写"></label><button type="submit" data-bulk-submit disabled>确认所选学生缺缴</button>')
        body.append(form('missing-students-batch',hidden('assessment_id',assessment_id)+hidden('status','not_submitted')+''.join(items)))
    else:
        body.append('<p>当前没有缺少全部作答记录的学生。</p>')
    body.append(_exam_non_submission_records(c, assessment_id, participants))
    if absent:
        body.append('<details><summary>已确认缺考（%s人，发布时跳过）</summary><table>' % len(absent))
        for p in absent:
            body.append('<tr><td>%s · %s</td><td>%s</td></tr>' % (esc(p['class_name']), esc(p['display_name']),
                form('missing-student', hidden('assessment_id', assessment_id) + hidden('student_id', p['student_id']) +
                     hidden('status', 'present') + '<button>撤销缺考，恢复参试</button>')))
        body.append('</table></details>')
    body.append('<details><summary>已有答卷但缺少题目记录（%s人，共%s条）</summary>' %
                (len(partial), sum(len(positions) for p, positions in partial)))
    body.append('<table><tr><th>班级 / 学生</th><th>缺失作答序号</th><th>查看答卷</th></tr>')
    for p, positions in partial:
        body.append('<tr><td>%s · %s</td><td>%s</td><td><a href="#student-card-%s" data-show-student-card="%s">查看答题卡</a></td></tr>' %
                    (esc(p['class_name']), esc(p['display_name']), ', '.join(map(str, positions)), esc(p['student_id']), esc(p['student_id'])))
    body.append('</table></details>')
    students = {p['student_id']: p for p in present}
    question_map = {q['id']: q for q in questions}
    pending = [r for r in responses if r['outcome'] == 'pending' and r['student_id'] in students]
    body.append('<section id="exam-pending-reviews" class="exam-pending-reviews" tabindex="-1"><h4>待确认作答（%s项）</h4>' % len(pending))
    if pending:
        body.append('<p>勾选要确认的作答，核对每项答案和结果后批量保存。答题卡点击后展开，核对依据可不填写。</p>')
        items = ['<div class="exam-bulk-toolbar"><label class="exam-check"><input type="checkbox" data-bulk-all>全选</label><span data-bulk-count>已选0项</span></div><ul class="exam-confirm-list">']
        for r in pending:
            p = students[r['student_id']]
            q = question_map[r['snapshot_id']]
            content = snapshot_content(c, q['id'], r['school_id']) or {}
            number = (content.get('document') or {}).get('number') or q['original_question_number'] or q['position']
            label = '第%s题 %s' % (number, content.get('child_label', ''))
            items.append('<li data-review-row data-response-id="%s" data-decision-id="%s"><label class="exam-check"><input type="checkbox" data-bulk-item><span>%s · %s · %s</span></label><div class="exam-review-fields">%s</div><details class="exam-card-details"><summary>查看答题卡</summary>%s</details></li>' % (esc(r['id']),esc(r['effective_decision_id']),esc(p['class_name']),esc(p['display_name']),esc(label),response_controls(r,False,batch=True),_review_card_viewer(c,assessment_id,r,q)))
        items.append('</ul><label>核对依据（选填）<textarea name="reason" maxlength="2000" placeholder="可以不填写"></textarea></label><button type="submit" data-bulk-submit disabled>批量确认待复核作答</button>')
        body.append(form('response-review-batch',hidden('assessment_id',assessment_id)+''.join(items)))
    else:
        body.append('<p>当前没有等待复核的作答。</p>')
    body.append('</section></section>')
    return ''.join(body)


def _review_card_viewer(c, assessment_id, response, question):
    cards = c.execute("select id,source_file,front_page,back_page from unmatched_answer_cards where assessment_id=? and assigned_student_id=? and status='assigned' order by rowid", (assessment_id, response['student_id'])).fetchall()
    sources = []
    preferred = 'back' if question['position'] >= 20 else 'front'
    for card in cards:
        for side, label in (('front', '正面'), ('back', '背面')):
            sources.append(('exam-unmatched-card-media?id=%s&side=%s' % (quote(card['id']), side),
                            '%s · %s第%s页' % (card['source_file'], label, card[side + '_page']), side == preferred))
    if not sources:
        evidence = c.execute('select source_asset_id from response_evidence where response_id=? and source_asset_id is not null order by rowid desc limit 1', (response['id'],)).fetchone()
        if evidence and evidence['source_asset_id']:
            sources.append(('exam-media?id=' + quote(evidence['source_asset_id']), '原始答题卡', True))
    if not sources:
        return '<p>这条作答尚未关联答题卡图片。</p>'
    initial = next((url for url, label, chosen in sources if chosen), sources[0][0])
    return ('<div class="review-card-viewer" data-card-viewer><div class="review-card-toolbar">'
            '<label>答题卡页面<select data-viewer-page>%s</select></label>'
            '<button type="button" data-viewer-zoom="out" aria-label="缩小答题卡">−</button>'
            '<output data-viewer-scale>100%%</output><button type="button" data-viewer-zoom="in" aria-label="放大答题卡">＋</button>'
            '<button type="button" data-viewer-reset>适合窗口</button></div>'
            '<div class="review-card-viewport" tabindex="0" aria-label="可拖动和缩放的答题卡，方向键移动，加减键缩放">'
            '<img loading="lazy" src="%s" alt="原始答题卡" draggable="false"></div></div>') % (
                ''.join('<option value="%s"%s>%s</option>' % (esc(url), ' selected' if url == initial else '', esc(label)) for url, label, chosen in sources), esc(initial))


def _exam_answer_category(question, response):
    """Use the effective first-exam answer; redo attempts never enter these statistics."""
    if not is_confirmed(dict(response)):
        return '待确认'
    answer = str(response['final_answer'] or '').strip()
    if response['outcome'] == 'blank':
        return '空白'
    if not answer:
        return '待确认' if response['outcome'] == 'pending' else '未导入答案（仅得分）'
    if loads(question['grading_rule_json'],{}).get('type') in ('single_choice', 'multiple_choice'):
        normalized = choice_answer(dict(question), dict(response))
        return '选 ' + normalized if normalized else '选项未知'
    # Long written answers are grouped by outcome rather than creating one group per student.
    return LABELS[response['outcome']]


def _exam_response_distribution(question, rows, participants, rendered_rows, choice_rate_policy=None):
    buckets = defaultdict(list)
    if loads(question['grading_rule_json'],{}).get('type') == 'single_choice':
        options = loads(question['options_json'], {})
        keys = options.keys() if isinstance(options, dict) else [chr(65+i) for i in range(len(options))]
        for key in keys:
            buckets['选 ' + str(key)] = []
    for row in rows:
        buckets[_exam_answer_category(question, row)].append(rendered_rows[row['id']])
    recorded = {row['student_id'] for row in rows}
    missing = [p for p in participants if p['student_id'] not in recorded]
    if missing:
        buckets['缺失作答'] = ['<tr><td data-label="学生">%s · %s</td><td colspan="3">尚未录入作答</td></tr>' %
                              (esc(p['display_name']), esc(p['class_name'] or '未分班')) for p in missing]
    total = len(participants)
    stats = question_statistics(dict(question), [dict(r) for r in rows], total, choice_rate_policy)
    out = ['<div class="answer-distribution"><p>作答分布 · %s 人。选项比例按已确认且选项可辨识的作答计算（含确认空白）；待确认、缺失与选项未知另列覆盖情况。多选题同时展示各选项与完整组合。</p>' % total]
    if not total:
        return ''.join(out) + '<p class="teacher-empty-note">当前范围没有实到学生，请选择班级。</p></div>'
    if stats['options']:
        if stats['choice_score_rate'] is not None:
            out.append('<p>多选得分率 %.1f%%：全对按1、漏选且无错选按0.5、错选和空白按0；半对 %s 人。待确认、缺失及选项未知不计入分母。</p>' % (100*stats['choice_score_rate'], stats['partial_count']))
        out.append('<p>选项统计分母 %s 人；已确认但选项未知 %s 人。多选题各选项比例之和可超过100%%。</p><ul>' % (stats['option_denominator'],stats['option_unknown_count']))
        for option in stats['options']:
            value='%.1f%%' % (100*option['rate']) if option['rate'] is not None else '—'
            out.append('<li>%s：%s 人 · %s</li>' % (esc(option['key']),option['count'],value))
        out.append('</ul>')
    for label, items in sorted(buckets.items()):
        option_bucket=label.startswith('选 ') or label=='空白'
        denominator=stats['option_denominator'] if option_bucket and stats['options'] else total
        percent = 100 * len(items) / denominator if denominator else 0
        value = ('%.1f%%' % percent) if denominator else '—'
        if not option_bucket:
            value += '（占实到）'
        out.append('<details class="answer-category" name="answers-%s"><summary><span>%s</span><span class="exam-stat-track" aria-hidden="true"><span style="width:%.2f%%"></span></span><strong>%s</strong><span>%s 人</span></summary><div class="answer-students"><h5>%s · 学生名单</h5>' %
                   (esc(question['id']), esc(label), percent, value, len(items), esc(label)))
        out.append('<table class="response-table"><tr><th>学生 / 班级</th><th>首次作答记录</th><th>当前有效结果</th><th>答题卡 / 复核</th></tr>' + ''.join(items) + '</table>' if items else '<p>暂无此类作答。</p>')
        out.append('</div></details>')
    return ''.join(out) + '</div>'


def _exam_tag_charts(groups):
    out = ['<section class="exam-tag-statistics" id="exam-tag-statistics"><h2>标签统计（首次作答）</h2><p>按错误率从高到低排列。错误率＝非空错误 / 已确认非空作答；空白率＝空白 / 已确认作答；受影响学生＝至少一次错误或空白 / 该标签已有确认作答的学生。缺失和待确认不进入分母。</p>']
    colors = ['#b7791f', '#64748b', '#08766f']
    metrics = ['错误率', '空白率', '受影响学生']
    for kind, title in (('knowledge', '知识点'), ('ability', '能力'), ('literacy', '素养')):
        out.append('<section class="exam-tag-category" id="exam-tags-%s" data-tag-panel="%s"%s><h3>%s</h3>' % (kind,kind,'' if kind == 'knowledge' else ' hidden',title))
        entries = [g for key, g in groups.items() if key[0] == kind]
        entries.sort(key=lambda g: (-g['wrong'] / (g['total'] - g['blank']) if g['total'] != g['blank'] else 1, g['name']))
        if not entries:
            out.append('<p class="teacher-empty-note">当前范围暂无%s的已确认作答。</p></section>' % title)
            continue
        width = max(640, 60 + len(entries)*112)
        out.append('<div class="tag-chart-legend">%s</div><div class="tag-chart-scroll" tabindex="0" aria-label="%s统计柱状图，可横向滚动">'
                   '<svg width="%s" height="460" viewBox="0 0 %s 460" role="img" aria-label="%s各标签百分比，按错误率降序">' % (
                       ''.join('<span><i style="background:%s"></i>%s</span>' % (color, metric) for color, metric in zip(colors,metrics)),title,width,width,title))
        for value in range(0,101,20):
            y = 310 - value*2.6
            out.append('<line x1="52" y1="%s" x2="%s" y2="%s" stroke="#dbe2ea"/><text x="44" y="%s" text-anchor="end">%s%%</text>' % (y,width-12,y,y+4,value))
        out.append('<text x="8" y="24">百分比</text>')
        slot = (width-64)/len(entries)
        for index, g in enumerate(entries):
            center = 52 + slot*(index+0.5)
            counts = [(g['wrong'],g['total']-g['blank']), (g['blank'],g['total']), (len(g['affected']),len(g['students']))]
            for j, (numerator, denominator) in enumerate(counts):
                percent = 100*numerator/denominator if denominator else 0
                x = center-33+j*22
                value = '%.1f%%（%s / %s）' % (percent,numerator,denominator) if denominator else '暂无非空作答'
                out.append('<g><title>%s · %s：%s</title><rect x="%.2f" y="%.2f" width="18" height="%.2f" fill="%s"/><text x="%.2f" y="%.2f" text-anchor="middle" class="tag-chart-value">%s</text></g>' % (
                    esc(g['name']),metrics[j],esc(value),x,310-percent*2.6,percent*2.6,colors[j],x+9,max(42,304-percent*2.6),'%.0f' % percent if denominator else '—'))
            out.append('<text transform="translate(%.2f 332) rotate(40)" class="tag-chart-label">%s</text>' % (center-25,esc(g['name'])))
        out.append('</svg></div><div class="tag-chart-scroll-controls"><button type="button" data-chart-scroll="left" aria-label="向左滚动图表">←</button><label>横向滚动<input type="range" data-chart-scroll-range min="0" max="0" value="0" step="1" aria-label="横向滚动图表"></label><button type="button" data-chart-scroll="right" aria-label="向右滚动图表">→</button></div></section>')
    return ''.join(out) + '</section>'


def _assessment_list(rows, create_url):
    items = []
    for row in rows:
        status = '已发布' if row['grading_status'] == 'published' else '未发布'
        date = (row['scheduled_at'] or '')[:10]
        items.append('<li><a href="exams?id=%s"><time>%s</time><strong>%s</strong><span>%s</span>%s</a></li>' % (
            quote(row['id']), esc(date), esc(row['title']), esc(scope_label(row)), status))
    search = ('<input type="search" data-exam-search aria-label="搜索考试" placeholder="名称、班级、日期或发布状态">'
              '<span role="status"></span>') if items else ''
    listing = ('<ul class="teacher-assessment-list">%s</ul>' % ''.join(items)) if items else '<p>暂无考试。</p>'
    return ('<section class="teacher-assessments"><header><h2>考试记录</h2>%s'
            '<a class="button-link" href="%s">新建考试</a></header>%s</section>') % (search, esc(create_url), listing)


def _exam_expansion(repo, user, exam):
    from .response_workflow import available_expansion_classes

    current = set(loads(exam["scope_json"], {}).get("class_ids", [])) | {exam["class_id"]}
    choices = [cls for cls in available_expansion_classes(repo.conn, user, exam) if cls["id"] not in current]
    if not choices:
        return ''
    options = ''.join('<label><input type="checkbox" name="class_ids" value="%s">%s</label>' %
                      (esc(cls["id"]), esc(cls["name"])) for cls in choices)
    notice = '新增班级学生可查看已发布试卷和可见的讲解视频。' if exam["grading_status"] == "published" else ''
    return '<details class="exam-review-entry"><summary>扩充班级</summary>%s</details>' % form(
        'assessment-expand', hidden('assessment_id', exam['id']) +
        '<p>当前范围：%s。%s</p><fieldset><legend>新增班级</legend><div class="exam-class-picker">%s</div>'
        '</fieldset><button type="submit">加入所选班级</button>' % (esc(scope_label(exam)), notice, options))


def _exam_append_rollback(conn, user, aid):
    batch = conn.execute("""select b.id,b.source_name,e.detail_json from response_publications p
        join audit_events e on e.action='response_appended' and e.school_id=?
            and json_extract(e.detail_json,'$.publication_id')=p.id
        join response_import_batches b on b.id=e.resource_id
        where p.assessment_id=? and b.created_by=? and b.status='published'
        and p.version=(select max(version) from response_publications where assessment_id=?)""",
        (user["school_id"], aid, user["id"], aid)).fetchone()
    if not batch:
        return ''
    count = loads(batch['detail_json'], {})['count']
    return '<details class="exam-review-entry"><summary>撤销最近一次追加</summary>%s</details>' % form(
        'response-append-rollback', hidden('assessment_id', aid) + hidden('batch_id', batch['id']) +
        '<p>%s · %s 条作答</p><button type="submit">检查可否撤销</button>'
        '<button type="button" class="confirm-answers" hidden>确认撤销这批作答</button>' %
        (esc(batch['source_name']), count))


def exams(repo,user,aid=None,base_path="",class_ids=None):
    c=repo.conn;staff=user['role'] in ('teacher','admin')
    body = ['<section class="panel learning">', navigation('exams')] if staff else [base(user)]
    if not aid:
        body.append('<p><a href="videos">▶ 视频讲解</a></p>')
        if staff:
            body.append(_assessment_list(repo.assessment_overview(user['id']), '/teacher?module=exams#new-exam'))
        else:
            rows = [dict(r) for r in c.execute("select a.*,c.name class_name from assessment_sessions a join class_groups c on c.id=a.class_id join assessment_participants p on p.assessment_id=a.id where p.student_id=? and p.status='present' and a.grading_status='published'",(user['id'],))]
            body.append('<h2>周测记录</h2><ul class="student-records">'+''.join('<li><a href="exams?id=%s">%s · %s</a></li>'%(quote(a['id']),esc(scope_label(a)),esc(a['title'])) for a in rows)+'</ul>')
        return ''.join(body)+'</section>'+footer()
    a=repo.assessment_detail(user['id'],aid)
    if not staff and a['grading_status']!='published':
        from .errors import PermissionDenied
        raise PermissionDenied('尚未发布')
    if not staff:
        body[0]=body[0].replace('class="panel learning"','class="panel learning student-exam-workspace"',1)
    if staff:
        body.append('<h1>%s</h1>' % esc(a['title']))
    else:
        body.append('<h2>%s</h2>' % esc(a['title']))
    from . import exam_video
    videos = {} if staff else exam_video.links(repo, user, aid)
    if staff or videos:
        body.append('<p><a href="videos?exam=%s">▶ %s</a></p>' % (esc(aid), '管理视频讲解' if staff else '整卷视频讲解'))
    qs=c.execute('''select s.*,q.original_question_number,
                           binding.revision_id as content_revision_id,
                           binding.child_key as content_child_key,
                           revision.group_id as content_group_id
                    from question_version_snapshots s
                    join questions q on q.id=s.question_id
                    left join snapshot_content_bindings binding on binding.snapshot_id=s.id
                    left join question_content_revisions revision on revision.id=binding.revision_id
                    where s.assessment_id=? order by s.position''',(aid,)).fetchall()
    sealed = set()
    if not staff:
        from .question_seal import StudentSeal
        seal = StudentSeal(c, user['school_id'])
        sealed = {q['id'] for q in qs if seal.blocks(q['question_id'], snapshot=dict(q))}
    question_groups=[]
    groups_by_key={}
    for question in qs:
        group_key=question['content_group_id'] or ('snapshot:'+question['id'])
        if group_key not in groups_by_key:
            groups_by_key[group_key]=[]
            question_groups.append(groups_by_key[group_key])
        groups_by_key[group_key].append(question)
    participant_filter = '' if staff else ' and p.student_id=?'
    response_filter = '' if staff else ' and r.student_id=?'
    exam_args = (aid,) if staff else (aid, user['id'])
    participants = c.execute('''select p.*,u.display_name,u.class_id,c.name class_name
        from assessment_participants p join users u on u.id=p.student_id
        left join class_groups c on c.id=u.class_id
        where p.assessment_id=?''' + participant_filter + ' order by c.name,u.display_name', exam_args).fetchall()
    rs = [dict(r) for r in c.execute('''select r.*,u.display_name,c.name class_name
        from student_responses r join users u on u.id=r.student_id
        left join class_groups c on c.id=u.class_id
        where r.assessment_id=?''' + response_filter + ' order by c.name,u.display_name', exam_args)]
    published = a['grading_status'] == 'published'
    if staff:
        from .exam_review_views import entry_panel as review_entry
        links = ['<strong>已发布</strong>' if published else '<strong>未发布</strong>']
        if not published:
            present_ids = {p['student_id'] for p in participants if p['status'] == 'present'}
            pending = sum(r['student_id'] in present_ids and r['outcome'] == 'pending' for r in rs)
            links.append('<a href="#exam-pending-reviews">待确认作答（%s）</a>' % pending)
        else:
            links.append('<a href="#exam-append">追加作答</a>')
        links.append('<a href="#exam-results">逐题统计</a>')
        body.append('<nav class="exam-jumps" aria-label="考试操作">%s</nav>' % ''.join(links))
        body.append(_exam_expansion(repo, user, a))
        body.append(review_entry(repo,user,aid,class_ids))
        if published:
            body.append('<details id="exam-append" class="exam-review-entry"><summary>追加作答</summary>'
                        '<p>适用于补考、补交和漏录。请提交每位学生的完整答卷。已有作答请使用「结果更正」。</p>')
        else:
            body.append('<p>考试范围：%s · 默认范围内全部学生参加考试（%s 人）。</p>' % (esc(scope_label(a)),sum(p['status']=='present' for p in participants)))
            body.append('<h3>作答情况导入</h3>')
        body.append('<div class="response-import-entries"><section class="response-import-entry"><h4>表格文件导入</h4><p>支持 CSV / XLSX。列名：学生姓名、题号、学生答案、得分；可增加满分、班级、结果。实验题和解答题可以只填得分。仅得分记录如需判定对错，请同时填写满分；没有满分时保留得分并待复核。重名学生请填写班级或学号。</p>')
        import_fields = hidden('assessment_id', aid) + (hidden('append', 'true') if published else '')
        confirm_label = '确认追加并发布' if published else '确认保存'
        numbering='<label>题号对应方式<select name="numbering"><option value="position">作答序号（下方小问序号）</option><option value="paper">原卷题号与小问标签</option></select></label>'
        body.append(form('answers',import_fields+hidden('source_type','answers')+hidden('source_name','教师表格导入')+numbering+'<label>选择表格文件<input type="file" class="answers-file" accept=".csv,.xlsx"></label><button type="button" data-response-template>下载 CSV 模板</button><label>表格内容<textarea name="csv" rows="6" placeholder="学生姓名,题号,学生答案,得分,满分,班级&#10;张三,1,A,,,"></textarea></label><button type="submit" data-preview-answers disabled>预览表格</button><div class="response-preview"></div><button type="button" class="confirm-answers" hidden>%s</button>' % confirm_label))
        from .providers import model_provider
        scan_enabled = model_provider(c,user['school_id'],'answer_card_vision') is not None
        body.append('</section><section class="response-import-entry"><h4>答题卡扫描件导入</h4>')
        if scan_enabled:
            body.append('<p>上传 PDF、PNG 或 JPEG。识别后请核对学生身份与作答预览。每批最多 30 个文件、100 页、20MB。</p>')
        else:
            body.append('<p class="teacher-empty-note">当前配置未授权视觉模型识别答题卡。请通过表格导入外部识别结果。</p>')
        upload_controls = '<div%s><label>选择答题卡扫描件<input type="file" class="response-scan-files" accept=".pdf,.png,.jpg,.jpeg" multiple required></label><button>识别与自动批改</button></div>' % ('' if scan_enabled else ' hidden')
        body.append(form('scan-upload',import_fields+upload_controls+'<div class="scan-progress" hidden><label class="scan-progress-label">等待后台识别</label><progress max="100" aria-label="答题卡识别进度"></progress><p class="scan-progress-count" aria-live="polite"></p></div><div class="response-preview"></div><button type="button" class="confirm-answers" hidden>%s</button>' % confirm_label))
        body.append('</section></div>')
        if published:
            body.append('</details>')
            body.append(_exam_append_rollback(c, user, aid))
    if staff and not published:
        body.append(_unmatched_answer_cards(c, aid))
        body.append(_student_answer_cards(c, aid))
        expected=len(present_ids)*len(qs)
        actual=sum(r['student_id'] in present_ids for r in rs)
        body.append('<p data-exam-response-summary>应有 %s 条，已录入 %s 条，待确认 %s 条。缺失不能当作空白。</p>'%(expected,actual,sum(r['outcome']=='pending' for r in rs)))
        body.append(_exam_missing_records(c, aid, participants, rs, qs))
        body.append(form('publish',hidden('assessment_id',aid)+'<button>发布作答结果到错题本</button>'))
    groups=defaultdict(lambda:dict(total=0,wrong=0,blank=0,students=set(),affected=set()))
    if staff and published:
        body.append(_exam_non_submission_records(c, aid, participants, editable=False))
    present=[p for p in participants if p['status']=='present' and (staff or p['student_id']==user['id'])]
    if staff:
        scope_ids=set(loads(a.get('scope_json'),{}).get('class_ids',[])) | {a['class_id']}
        scope_ids.update(p['class_id'] for p in participants if p['class_id'])
        classes=[r for r in c.execute('select id,name from class_groups where school_id=? order by name',(user['school_id'],)) if r['id'] in scope_ids]
        selected={r['id'] for r in classes} if class_ids is None else set(class_ids) & {r['id'] for r in classes}
        present=[p for p in present if p['class_id'] in selected]
        tag_nav = '<nav class="exam-tag-tabs" aria-label="标签统计模块"><h3>标签统计</h3>'+''.join('<button type="button" data-tag-tab="%s" aria-controls="exam-tags-%s" aria-pressed="%s">%s</button>' % (kind,kind,'true' if kind=='knowledge' else 'false',title) for kind,title in (('knowledge','知识点'),('ability','能力'),('literacy','素养')))+'</nav>'
        body.append('<div class="exam-results-layout"><aside id="exam-results" class="exam-results-sidebar" aria-label="题目正确率">'+tag_nav+'<h3>题目正确率</h3><form method="get" action="exams" class="exam-stat-filter">'+hidden('id',aid)+hidden('classes','__none__')+'<fieldset><legend>统计班级（可多选）</legend><div class="exam-class-picker">')
        for cls in classes:
            body.append('<label><input type="checkbox" name="classes" value="%s"%s>%s</label>' % (esc(cls['id']),' checked' if cls['id'] in selected else '',esc(cls['name'])))
        body.append('</div></fieldset><div class="exam-filter-actions"><button type="button" data-exam-select-all>全选班级</button><button type="submit">更新统计</button></div></form><p>当前实到 %s 人。多选题正确率按全对1、漏选0.5、错选和空白0统计；其他题按正确人数 / 已确认作答统计。缺失、待确认不计入。</p><nav class="exam-question-nav" aria-label="按题目查看作答">' % len(present))
        included={p['student_id'] for p in present}
        if any(loads(q['grading_rule_json'],{}).get('type') == 'multiple_choice' for q in qs):
            body.append('<p>本次多选题按得分率统计：全对1、漏选且无错选0.5、错选及空白0；下方“正确人数”为全对人数。选择题不计入卷面分。</p>')

        for question_group in question_groups:
            first=question_group[0]
            first_content=snapshot_content(c,first['id'],user['school_id'])
            number=(first_content['document'] if first_content else {}).get('number') or first['original_question_number'] or first['position']
            for q in question_group:
                content=snapshot_content(c,q['id'],user['school_id'])
                child=content.get('child_label','') if content else ''
                label='第%s题%s' % (number,(' · '+child) if child else '')
                question_rows=[r for r in rs if r['snapshot_id']==q['id'] and r['student_id'] in included]
                stats=question_statistics(dict(q),question_rows,len(present),loads(a.get('scope_json'),{}).get('choice_rate_policy'))
                correct,pending=stats['correct_count'],stats['pending_count']
                rate=100*stats['correct_rate'] if stats['correct_rate'] is not None else 0
                value='%.1f%%' % rate if stats['correct_rate'] is not None else '—'
                body.append('<a href="#exam-question-%s" data-exam-question><span>%s <small>作答序号 %s</small></span><strong>%s</strong><span class="exam-stat-track" aria-hidden="true"><span style="width:%.2f%%"></span></span><small>正确 %s / 已确认 %s · 待确认 %s · 缺失 %s</small></a>' % (q['position'],esc(label),q['position'],value,rate,correct,stats['confirmed_count'],pending,stats['missing_count']))
        body.append('</nav></aside><div class="exam-results-main">')
    if not staff:
        response_by_snapshot={r['snapshot_id']:r for r in rs}
        headings=[];results=[]
        for question_group in question_groups:
            first=question_group[0]
            sealed_group=any(q['id'] in sealed for q in question_group)
            content=snapshot_content(c,first['id'],user['school_id'])
            number=(content['document'] if content else {}).get('number') or first['original_question_number'] or first['position']
            for q in question_group:
                content=snapshot_content(c,q['id'],user['school_id'])
                child=content.get('child_label','') if content else ''
                label='第%s题%s' % (number,(' · '+child) if child else '')
                if q['id'] in videos:
                    label += ' ▶'
                r=response_by_snapshot.get(q['id'])
                state=r['outcome'] if r else 'missing'
                if not r:
                    result='缺失记录'
                elif loads(q['grading_rule_json'],{}).get('type') in ('single_choice','multiple_choice'):
                    result={'correct':'正确','wrong':'错误','blank':'空白','pending':'待确认'}.get(r['outcome'],LABELS[r['outcome']])
                    normalized_result=choice_result_label(dict(q),dict(r))
                    if normalized_result:
                        result=normalized_result
                    elif loads(q['grading_rule_json'],{}).get('type') == 'single_choice':
                        evidence=c.execute('select imported_score from response_evidence where response_id=? order by rowid desc limit 1',(r['id'],)).fetchone()
                        score=evidence['imported_score'] if evidence and evidence['imported_score'] is not None else r['score']
                        if r['outcome']=='wrong' and score is not None and score>0:
                            result='部分正确'
                else:
                    evidence=c.execute('select imported_score,imported_max_score from response_evidence where response_id=? order by rowid desc limit 1',(r['id'],)).fetchone()
                    score=evidence['imported_score'] if evidence and evidence['imported_score'] is not None else r['score']
                    maximum=evidence['imported_max_score'] if evidence and evidence['imported_score'] is not None else r['max_score']
                    result=('%g%s 分' % (score,(' / %g' % maximum) if maximum is not None else '')) if score is not None else '未导入得分'
                    if r['outcome']=='pending': result+=' · 待确认'
                if sealed_group:
                    headings.append('<th scope="col">%s</th>' % esc(label))
                else:
                    headings.append('<th scope="col"><a href="#exam-question-%s" data-exam-question aria-controls="student-exam-group-%s" aria-expanded="false">%s</a></th>' % (q['position'],first['position'],esc(label)))
                results.append('<td data-outcome="%s">%s</td>' % (esc(state),esc(result)))
        note = '本次考试结果 · 部分题目详情暂不可查看' if sealed else '本次考试结果 · 点击题号查看题目、正确答案与解析及首次作答'
        body.append('<nav class="student-exam-nav" aria-label="本次考试题号与结果"><p>%s</p><div class="student-exam-nav-scroll"><table><thead><tr><th scope="row">题号</th>%s</tr></thead><tbody><tr><th scope="row">结果</th>%s</tr></tbody></table></div></nav><p class="student-exam-empty" role="status">请选择上方题号查看详情。</p>' % (note,''.join(headings),''.join(results)))
    included={p['student_id'] for p in present}
    visible_groups = [group for group in question_groups if not any(q['id'] in sealed for q in group)]
    difficulty_stats = statistics(c, [q['question_id'] for group in visible_groups for q in group])
    for group_index, question_group in enumerate(visible_groups):
        first=question_group[0]
        first_content=snapshot_content(c,first['id'],user['school_id'])
        document=first_content['document'] if first_content else {}
        question_number=(document or {}).get('number') or first['original_question_number'] or first['position']
        group_preview=videos.get(first['id'], '') + question_fragment(c,first,user,base_path,whole_group=True,difficulty_stats=difficulty_stats,report_source='assessment')
        body.append('<article class="assessment-question-group"%s><details class="assessment-question-details"%s><summary><h3>测评题目 %02d · 原卷题号 第%s题 · %s个小问</h3><span>%s</span></summary>%s'%(
            '' if staff else ' id="student-exam-group-%s" hidden' % first['position'],
            " open" if staff and group_index == 0 else "", group_index + 1, esc(question_number), len(question_group),
            '题干与作答分布' if staff else '题目、正确答案与解析及首次作答', group_preview
        ))
        for q in question_group:
            content=snapshot_content(c,q['id'],user['school_id'])
            child_label=content.get('child_label','') if content else ''
            part_title=('小问 '+child_label) if child_label else ('整题作答' if len(question_group)==1 else '作答单元 '+str(q['position']))
            rows=[r for r in rs if r['snapshot_id']==q['id'] and r['student_id'] in included]
            body.append('<section class="assessment-subquestion" id="exam-question-%s" tabindex="-1"><h4>%s · 作答序号 %s</h4>%s%s%s'%(
                q['position'],esc(part_title),q['position'],badge(difficulty_stats[q['question_id']])+fill_question_context(q),tags(q, user),
                '<details%s><summary>本小问标准答案与解析</summary>%s</details>' % (
                    '' if staff else ' open',
                    render_snapshot_solution(c,q['id'],user['school_id'],base_path)
                    or '<p>标准答案：%s</p>' % esc(reference_answer(loads(q['grading_rule_json'],{})) or '尚未导入，暂不能自动核对')
                )
            ))
            if not staff and rows:
                from .student_learning import original_link
                body.append(original_link('response', rows[0]['id'], 'exam'))
            rendered_rows={}
            for r in rows:
                evidence=c.execute('select * from response_evidence where response_id=? order by rowid desc limit 1',(r['id'],)).fetchone()
                media=(evidence['source_asset_id'] if staff and evidence else '') or loads(r.get('ocr_payload_json'),{}).get('media_id','')
                correction_note = ('<p>经更正的作答：%s</p>' % (esc(r['final_answer']) or '空白')) if r['initial_answer']!=r['final_answer'] else ''
                operations = ('<a href="exam-media?id=%s">答题卡</a>' % quote(media)) if media else ''
                if evidence and evidence['imported_score'] is not None:
                    correction_note += '<p>得分：%s%s</p>' % (esc(str(evidence['imported_score'])),(' / '+esc(str(evidence['imported_max_score']))) if evidence['imported_max_score'] is not None else '')
                if staff:
                    operations += response_controls(r, a['grading_status']=='published')
                else:
                    latest=c.execute('select method,reason from response_decisions where id=?',(r['effective_decision_id'],)).fetchone()
                    if latest and latest['method']=='teacher_correction':
                        correction_note += '<p>教师更正说明：%s</p>' % esc(latest['reason'])
                rendered_rows[r['id']]='<tr><td data-label="学生">%s</td><td data-label="首次作答记录">%s%s</td><td data-label="当前有效结果">%s</td><td data-label="答题卡 / 复核">%s</td></tr>'%(esc(r['display_name'] + (' · '+(r['class_name'] or '未分班') if staff else '')),(first_answer_label(c,r['id'],r['initial_answer']) if staff or loads(q['grading_rule_json'],{}).get('type') in ('single_choice','multiple_choice') else ''),correction_note,choice_result_label(dict(q),dict(r)) or LABELS[r['outcome']],operations)
                if r['outcome']=='pending': continue
                seen=set()
                for t in loads(q['tag_snapshot_json'],[]):
                    key=(t['tag_type'],t['tag_id'])
                    if key in seen or t['tag_type'] not in ('knowledge','ability','literacy'): continue
                    seen.add(key);g=groups[key];g['name']=t['name'];g['total']+=1;g['wrong']+=r['outcome']=='wrong';g['blank']+=r['outcome']=='blank';g['students'].add(r['student_id'])
                    if r['outcome']!='correct':g['affected'].add(r['student_id'])
            if staff:
                body.append(_exam_response_distribution(q,rows,present,rendered_rows,loads(a.get('scope_json'),{}).get('choice_rate_policy')))
            else:
                body.append('<table class="response-table"><tr><th>学生</th><th>首次作答记录</th><th>当前有效结果</th><th>答题卡</th></tr>'+''.join(rendered_rows.values())+'</table>')
            body.append('</section>')
        body.append('</details></article>')
    if staff:
        body.append(_exam_tag_charts(groups))
        body.append('</div></div>')
    return ''.join(body)+'</section>'+footer()

def export_wrong_book(repo,user,aid,student_id=None,class_id=None,base_path=""):
    c=repo.conn;repo.assessment_detail(user['id'],aid)
    rows=c.execute('select w.*,u.display_name,u.class_id from wrong_questions w join users u on u.id=w.student_id where w.is_active=1 and w.assessment_id=? order by u.display_name,w.id',(aid,)).fetchall()
    seal = None
    if user['role']=='student':
        from .question_seal import StudentSeal
        student_id=user['id'];class_id=None
        seal = StudentSeal(c, user['school_id'])
    rows=[r for r in rows if (not student_id or r['student_id']==student_id) and (not class_id or r['class_id']==class_id)]
    out=['<section class="panel learning"><h1>错题学习单</h1><p>首次作答与复习记录分开保存。请先尝试回想，再参考答案。</p>']
    for w in rows:
        s=snapshot(c,w)
        if seal and seal.blocks(w['question_id'], snapshot=s):
            continue
        content = question_fragment(c,s,user,base_path,include_solution=True,whole_group=True,report_source='study_sheet',report_context=w['id'])
        out.append('<article><h2>%s</h2>%s%s%s%s<p>首次作答：%s</p><p>参考答案：%s</p></article>'%(esc(w['display_name']),question_part_context(c,s,user['school_id']),content,fill_question_context(s),tags(s, user),first_answer_label(c,w['response_id'],w['wrong_answer']),esc(reference_answer(loads(s['grading_rule_json'],{})))))
        if user['role']=='student':
            from .learning import now
            c.execute('insert into learning_views values(?,?,?) on conflict(student_id,question_id) do update set viewed_at=excluded.viewed_at',(user['id'],w['question_id'],now()))
    c.commit()
    return ''.join(out)+'</section>'


def response_controls(r, published, expanded=False, batch=False):
    if not published and r['outcome']!='pending':
        return ''
    action='response-correct' if published else 'response-review'
    label='更正作答或结果' if published else '确认待复核作答'
    outcome_select=select('outcome',[('correct','正确'),('wrong','错误'),('blank','空白')],selected='wrong' if r['outcome']=='pending' else None)
    body=hidden('response_id',r['id'])+hidden('expected_decision_id',r['effective_decision_id'])
    body+='<label>核对后的答案<textarea name="answer">%s</textarea></label>' % esc(r['final_answer'])
    body+='<label>核对后的结果'+outcome_select+'</label>'
    if published:
        body+='<label>更正类型'+select('reason_code',[('extraction_error','识别或转录错误'),('external_error','外部结果错误'),('judgment_error','判定错误')])+'</label>'
    if batch:
        return '<label>核对后的答案<textarea name="answer">%s</textarea></label><label>核对后的结果%s</label>' % (esc(r['final_answer']),outcome_select.replace(' required',''))
    body+='<label>核对依据（%s）<textarea name="reason"%s maxlength="2000"></textarea></label>' % ('必填' if published else '选填',' required' if published else '')
    body+='<button>%s</button><div class="response-preview"></div>' % ('预览更正影响' if published else '确认复核')
    if published:
        body+='<button type="button" class="confirm-answers" hidden>确认更正并更新统计</button>'
    return '<details%s><summary>%s</summary>%s</details>' % (' open' if expanded else '',label,form(action,body))
