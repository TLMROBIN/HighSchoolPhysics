"""Server-rendered teacher pages for whole-document import and review."""

from __future__ import annotations

import hashlib
import html
import json
from collections import Counter

from .document_models import canonical_json
from .question_content import serialize_question_md
from .question_rendering import render_question, render_markdown


def _e(value):
    return html.escape("" if value is None else str(value), quote=True)


def _issue_identity(issue):
    return hashlib.sha256(canonical_json(issue).encode("utf-8")).hexdigest()[:20]


def _status(status):
    return {
        "queued": "排队中",
        "running": "转换中",
        "parsed": "待复核",
        "partially_parsed": "部分完成",
        "failed": "转换失败",
        "cancelled": "已取消",
    }.get(status, status)


def documents_home(user, tasks):
    rows = []
    for task in tasks:
        task_id = task["id"]
        review = '<a href="/documents/review?task_id=%s">打开复核</a> <button type="button" class="document-task-delete" data-task-id="%s" data-file-name="%s">删除任务</button>' % (_e(task_id), _e(task_id), _e(task["file_name"]))
        rows.append(
            "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
            % (
                _e(task["file_name"]),
                "试卷" if task.get("document_role", "paper") == "paper" else "答案与解析",
                _e(_status(task["status"])),
                _e(task.get("phase", "")),
                _e(task.get("created_at", "")),
                review,
            )
        )
    task_table = (
        "<table class='document-task-table'><thead><tr><th>文件</th><th>类别</th><th>状态</th><th>阶段</th><th>创建时间</th><th></th></tr></thead><tbody>%s</tbody></table>"
        % "".join(rows)
        if rows
        else "<p class='document-empty'>还没有导入任务。</p>"
    )
    return """<section class="document-page" data-document-home data-actor-id="%s">
  <div class="document-heading"><div><p class="eyebrow">题库内容入库</p><h1>导入试卷或答案</h1><p>选择 Word 或 PDF 原件。系统保存原卷，自动转换和拆题，再由教师集中复核。</p></div><a class="button-secondary" href="/teacher">返回教师工作台</a></div>
  <form class="document-upload-form" id="document-upload-form">
    <label>导入类别<select id="document-role"><option value="paper">试卷</option><option value="answers">答案与解析</option></select></label>
    <label id="document-import-mode-label">入库方式<select id="document-import-mode"><option value="paper">整张试卷（入库后自动保存为一套试卷）</option><option value="questions">零散题目（仅加入题库）</option></select></label>
    <label id="document-paper-label" hidden>对应试卷<select id="document-paper"><option value="">请选择对应试卷</option>%s</select></label>
    <label>文档文件<input id="document-file" type="file" accept=".docx,.doc,.pdf,application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document" required></label>
    <label>文档名称<input id="document-title" type="text" maxlength="240" placeholder="可留空，使用文件名"></label>

    <p class="document-limits">支持 DOCX、旧 DOC、PDF，单文件最大 50 MiB。DOCX 由服务器直接读取正文。上传 PDF 或旧 DOC 即授权将 PDF 原件或旧 DOC 的转换版发送到 MinerU 官方 API。</p>
    <button type="submit">上传并开始转换</button>
    <div class="document-upload-progress" id="document-upload-progress" aria-live="polite"></div>
  </form>
  <section class="document-task-section"><h2>我的导入任务</h2><div id="document-task-list">%s</div></section>
</section>""" % (_e(user.get("id", "")), "".join('<option value="%s">%s</option>' % (_e(t["original_paper_id"]), _e(t["file_name"])) for t in tasks if t.get("document_role", "paper") == "paper"), task_table)


def _issue_list(item):
    issues = item.get("issues", [])
    if not any(issue.get("severity") in ("review", "blocking") and issue.get("state") != "resolved" for issue in issues):
        return ""
    return "<p class='document-issues'>题目解析可能有问题，需对照原卷核对。</p>"


def _source_pages(document):
    pages = []
    for span in document.get("source_spans", []):
        locator = span.get("source_locator") or {}
        raw_page = locator.get("page")
        if isinstance(raw_page, bool):
            continue
        if isinstance(raw_page, int):
            page = raw_page
        elif isinstance(raw_page, str) and raw_page.strip().isdigit():
            page = int(raw_page.strip())
        else:
            continue
        if page > 0 and page not in pages:
            pages.append(page)
    return pages


def _source_mapping_controls(items):
    candidates = [item for item in items if not item.get("published_revision_id")]
    if len(candidates) < 2:
        return ""
    candidate_labels = {
        item["id"]: "%s 题（%s）" % (
            (item.get("document") or {}).get("number", "未编号"),
            item["id"][-8:],
        )
        for item in candidates
    }
    source_groups = {}
    for item in items:
        document = item.get("document") or {}
        for span in document.get("source_spans", []):
            fingerprint = hashlib.sha256(canonical_json(span).encode("utf-8")).hexdigest()
            group = source_groups.setdefault(fingerprint, {"span": span, "owners": [], "locked": False})
            if item["id"] not in group["owners"]:
                group["owners"].append(item["id"])
            group["locked"] = group["locked"] or bool(item.get("published_revision_id"))
    rows = []
    for fingerprint, group in source_groups.items():
        span = group["span"]
        locator = span.get("source_locator") or {}
        page = locator.get("page")
        label = "第 %s 页" % page if page else "原卷位置"
        select_options = []
        for item_id, candidate_label in candidate_labels.items():
            selected = " selected" if item_id in group["owners"] else ""
            select_options.append(
                '<option value="%s"%s>%s</option>'
                % (_e(item_id), selected, _e(candidate_label))
            )
        disabled = " disabled" if group["locked"] else ""
        rows.append(
            '<label class="source-mapping-row"><span>%s · <code>%s</code></span>'
            '<select multiple size="2" data-source-owner data-source-locked="%s" data-source-fingerprint="%s" '
            'data-source-span="%s" data-initial-owners="%s" aria-label="来源块归属"%s>%s</select></label>'
            % (
                _e(label),
                _e(span.get("block_id", "")),
                "true" if group["locked"] else "false",
                _e(fingerprint),
                _e(canonical_json(span)),
                _e(",".join(group["owners"])),
                disabled,
                "".join(select_options),
            )
        )
    if not rows:
        return ""
    return (
        '<details class="source-mapping-tools"><summary>原卷块归属（%d 项）</summary>'
        '<p>可把原卷文字块分配到其他草稿题；每项至少保留一个归属。图片在下方插入题目 Markdown 后可随正文移动。</p>'
        '<div class="source-mapping-list">%s</div>'
        '<button type="button" data-save-source-mapping>保存来源块调整</button>'
        '<span data-source-mapping-status aria-live="polite"></span></details>'
        % (len(rows), "".join(rows))
    )


def _source_asset_gallery(task_id, assets):
    if not assets:
        return ""
    figures = []
    for asset in assets:
        locators = asset.get("source_locators") or [{}]
        pages = sorted({str(item.get("page")) for item in locators if item.get("page")})
        page_label = " · 第 %s 页" % "、".join(pages) if pages else ""
        src = "/api/documents/assets/%s?task_id=%s" % (_e(asset["id"]), _e(task_id))
        figures.append(
            '<figure class="source-asset"><img src="%s" alt="原卷图片资源%s" loading="lazy">'
            '<figcaption><code>%s</code>%s</figcaption>'
            '<button type="button" data-insert-source-asset="%s">插入到当前题目</button></figure>'
            % (src, _e(page_label), _e(asset["id"]), _e(page_label), _e(asset["id"]))
        )
    return (
        '<details class="source-asset-tools"><summary>可编辑的原卷图片资源（%d 张）</summary>'
        '<p>先把光标放到目标题目的 Markdown 编辑框，再插入图片；图片仍是独立资源，不会变成截图正文。</p>'
        '<div class="source-asset-list">%s</div></details>'
        % (len(figures), "".join(figures))
    )


def _structure_controls(document, published):
    from .question_types import BANK_TYPES, bank_type
    category_options = ''.join('<option value="%s" %s>%s</option>' % (key, 'selected' if key == bank_type(document.get('kind'), document=document) else '', label) for key, label in BANK_TYPES.items() if key != 'unknown')
    structure = {"kind": document.get("kind", "short_answer"),
                 "options": [{"key": item["key"]} for item in document.get("options", [])],
                 "children": [{"key": child["key"], "label": child["label"], "kind": child["kind"],
                               "options": [{"key": item["key"]} for item in child.get("options", [])]}
                              for child in document.get("children", [])]}
    return '''<details class="question-structure-tools" data-question-structure="%s">
      <summary>调整题型、选项和小问</summary>
      <fieldset %s><label>题库整题类型<select data-bank-kind>%s</select></label><label>编辑对象<select data-structure-target><option value="">整题</option></select></label>
      <label>题型<select data-structure-kind><option value="single_choice">单选</option><option value="multiple_choice">多选</option><option value="fill">填空</option><option value="short_answer">简答</option><option value="structured">综合</option><option value="experiment">实验</option></select></label>
      <button type="button" data-structure-action="add_child">增加小问</button>
      <button type="button" data-structure-action="remove_child">删除所选小问</button>
      <button type="button" data-structure-action="move_child" data-direction="up">小问上移</button>
      <button type="button" data-structure-action="move_child" data-direction="down">小问下移</button>
      <label>选项<select data-structure-option></select></label>
      <button type="button" data-structure-action="add_option">增加选项</button>
      <button type="button" data-structure-action="remove_option">删除所选选项</button>
      <button type="button" data-structure-action="move_option" data-direction="up">选项上移</button>
      <button type="button" data-structure-action="move_option" data-direction="down">选项下移</button>
      <p>结构调整先保留在本页；保存草稿后生效。剩余小问与选项的 ID 保持不变，请核对顺序与答案。</p>
      </fieldset></details>''' % (_e(json.dumps(structure, ensure_ascii=False)), "disabled" if published else "", category_options)


def _document_retry_control(task):
    if task.get("status") not in ("failed", "cancelled") or task.get("conversion_id"):
        return ""
    cloud = str(task.get("file_name", "")).lower().endswith((".pdf", ".doc"))
    return (
        '<p data-document-retry-status aria-live="polite">%s</p>'
        '<button type="button" data-document-retry="%s" data-cloud="%s">%s</button>'
        % (_e(task.get("failure_reason") or task.get("error_code") or ""), _e(task["id"]),
           "true" if cloud else "false", "使用 MinerU 云端重试" if cloud else "重试转换")
    )


def document_review_page(task, items, source_assets=(), answer_groups=None, linked_paper_task=None):
    if task.get("document_role") in ("answers", "rubric"):
        asset_url = lambda asset_id: "/api/question-assets/%s" % asset_id
        entries = []
        for number, groups in (answer_groups or {}).items():
            for group in groups:
                entries.append('<article class="question-card"><h3>第 %s 题答案与解析</h3><div class="question-preview">%s</div></article>' % (_e(number), render_markdown(group["markdown"], asset_url)))
        link = ('<a class="button-secondary" href="/documents/review?task_id=%s#answer-review">前往对应试卷核对、编辑答案与解析</a>' % _e(linked_paper_task)) if linked_paper_task else '<p>上传答案后，请在对应试卷的答案核对区选择本任务，核对和编辑解析。</p>'
        return '<section class="document-review-page" data-answer-document-task="%s" data-task-status="%s"><header class="review-heading"><div><a href="/documents">← 返回导入任务</a><h1>答案与解析</h1><p>%s · %s</p>%s</div><a href="/api/documents/tasks/%s/source">下载原文件</a></header><div class="document-review-workspace"><section class="source-panel"><h2>答案原件</h2><iframe title="答案原件 PDF 预览" src="/api/documents/tasks/%s/preview"></iframe></section><section class="candidate-panel"><h2>解析结果</h2>%s%s</section></div></section>' % (_e(task["id"]), _e(task["status"]), _e(task["file_name"]), _e(_status(task["status"])), link, _e(task["id"]), _e(task["id"]), _document_retry_control(task), "".join(entries) or '<p class="document-empty">尚未生成答案解析结果，请转换完成后刷新页面。</p>')

    cards = []
    source_url = "/api/documents/tasks/%s/preview" % _e(task["id"])
    reordering_locked = any(item.get("published_revision_id") for item in items) or int(task.get("item_count", len(items))) > len(items)
    source_numbers = [
        str((item.get("document") or {}).get("number") or "").strip()
        for item in items
    ]
    source_number_counts = Counter(number for number in source_numbers if number)
    for index, item in enumerate(items):
        document = item.get("document") or {}
        item_id = item["id"]
        source_number = str(document.get("number") or "").strip()
        number_warning = ""
        if not source_number:
            number_warning = '<span class="question-number-warning">原卷题号待确认</span>'
        elif source_number_counts[source_number] > 1:
            number_warning = '<span class="question-number-warning">本卷题号重复，请核对</span>'
        markdown = serialize_question_md(document) if document else ""
        asset_url = lambda asset_id, tid=task["id"]: "/api/documents/assets/%s?task_id=%s" % (_e(asset_id), _e(tid))
        preview = render_question(document, asset_url=asset_url, include_solution=True) if document else "<p>没有可预览的可编辑题目内容。</p>"
        published = bool(item.get("published_revision_id"))
        export_links = (
            '<a href="/api/documents/items/%s/export.zip">下载本题离线包</a> · '
            '<a href="/api/documents/items/%s/export.zip?include_solution=1">含答案包</a>' % (_e(item_id), _e(item_id))
            if published else ""
        )
        move_disabled = "disabled" if reordering_locked or published else ""
        source_spans = document.get("source_spans", [])
        split_block_id = next((span.get("block_id") for span in source_spans if span.get("block_id")), "")
        order_controls = (
            '<span class="candidate-order-actions" aria-label="调整题目顺序">'
            '<button type="button" data-candidate-move="up" aria-label="上移题目" %s>上移</button>'
            '<button type="button" data-candidate-move="down" aria-label="下移题目" %s>下移</button>'
            "</span>"
            % (
                "disabled" if move_disabled or index == 0 else "",
                "disabled" if move_disabled or index == len(items) - 1 else "",
            )
        )
        restructure_controls = (
            '<span class="candidate-restructure-actions" aria-label="拆分或合并草稿题目">'
            '<button type="button" data-restructure-split data-source-block-id="%s" %s>在题干光标处分题</button>'
            '<button type="button" data-restructure-merge %s>与下一题合并</button>'
            '</span>'
            % (
                _e(split_block_id),
                "disabled" if move_disabled or not split_block_id else "",
                "disabled" if move_disabled or published or index == len(items) - 1 else "",
            )
        )
        pages = _source_pages(document)
        source_label = "原卷定位：%s" % ("、".join(str(page) for page in pages) + " 页" if pages else "Word 段落/表格位置")
        source_link = (
            ' · <a href="%s?jump_page=%d#page=%d" target="document-source-preview">跳转到第 %d 页</a>'
            % (_e(source_url), pages[0], pages[0], pages[0])
            if pages else ""
        )
        cards.append(
            """<article class="document-question-card" data-document-item="%s" data-revision="%s" data-published="%s">
  <header class="question-card-heading"><label class="question-select"><input type="checkbox" data-publish-select %s>纳入本次批量入库</label><strong>候选题目 %s · 原卷题号 <span data-question-number>%s</span></strong>%s<label class="question-number-field">题号<input type="text" maxlength="32" required data-question-number-edit value="%s" %s></label><span>稳定 ID <code>%s</code></span><span>复核版本 <span data-revision-label>%s</span></span><span class="publish-state">%s</span>%s</header>
  <div class="question-source-link">%s%s</div>
  %s
  <button type="button" data-edit-question aria-expanded="false">编辑题目</button>
  <div class="question-editor" hidden>
  %s
  <label class="markdown-editor-label">整题 Markdown（含稳定选项和小问 ID）<textarea class="question-markdown" rows="18" spellcheck="false" %s>%s</textarea></label>
  <div class="question-card-actions"><button type="button" data-preview-item>更新预览</button><button type="button" data-save-item>保存草稿</button>%s%s<span class="save-status" aria-live="polite"></span></div>
  </div>
  <div class="question-preview"><h3>题目</h3><div data-preview-body>%s</div></div>
</article>"""
            % (
                _e(item_id),
                _e(item.get("review_revision", 1)),
                "true" if published else "false",
                "disabled checked" if published else "",
                index + 1,
                _e(source_number or "待确认"),
                number_warning,
                _e(source_number),
                "disabled" if published else "",
                _e(item_id[-12:]),
                _e(item.get("review_revision", 1)),
                "已入库" if published else "草稿",
                order_controls,
                _e(source_label),
                source_link,
                _issue_list(item),
                _structure_controls(document, published),
                "readonly" if published else "",
                html.escape(markdown, quote=False),
                restructure_controls,
                export_links,
                preview,
            )
        )
    if task.get("status") not in ("parsed", "partially_parsed"):
        source_panel = "<div class='source-unavailable'>转换完成后显示原卷预览。当前任务：%s</div>" % _e(_status(task.get("status", "")))
        source_panel += _document_retry_control(task)
    else:
        source_panel = '<iframe title="原卷 PDF 预览" name="document-source-preview" src="%s" loading="lazy"></iframe>' % source_url
    answer_attachment = ""
    if task.get("document_role") == "paper" and task.get("original_paper_id") and task.get("paper_review_confirmed"):
        answer_attachment = """<section class="answer-attachment" id="answer-review" data-answer-attachment data-paper-id="%s">
  <h2>上传并核对答案解析</h2>
  <p>整卷题目已确认。上传答案解析后，按题号左右对照题目与解析结果，再勾选确认。</p>
  <form data-answer-upload-form><label>答案/解析文件<input type="file" accept=".docx,.doc,.pdf,application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document" required></label><button type="submit">上传答案文件</button></form>
  <p>上传 PDF 或旧 DOC 即授权将 PDF 原件或旧 DOC 的转换版发送到 MinerU 官方 API。</p>
  <label class="answer-task-select-label">已上传的本卷答案任务<select data-answer-task-select><option value="">正在查找可用答案任务…</option></select></label>
  <button type="button" data-answer-preview-existing>读取所选答案任务</button>
  <span data-answer-status aria-live="polite"></span>
  <button type="button" data-answer-preview-task hidden>生成题号匹配预览</button>
  <div data-answer-match-preview hidden><p data-answer-match-summary></p><ul data-answer-match-list></ul><ul data-answer-match-issues></ul><button type="button" data-answer-apply disabled>确认所选匹配并保存为待复核答案</button></div>
</section>""" % _e(task["original_paper_id"])
    if answer_attachment:
        saved_pairs = []
        for item in items:
            doc = item["document"]
            if not (doc.get("answer_md") or doc.get("analysis_md") or any(part.get("answer_md") for part in doc.get("children", []))):
                continue
            asset_url = lambda aid: "/api/documents/assets/%s?task_id=%s" % (aid, task["id"])
            solution = render_markdown(doc.get("answer_md", ""), asset_url) + render_markdown(doc.get("analysis_md", ""), asset_url)
            if not doc.get("answer_md"):
                for part in doc.get("children", []):
                    solution += "<h4>%s</h4>%s%s" % (_e(part["label"]), render_markdown(part.get("answer_md", ""), asset_url), render_markdown(part.get("analysis_md", ""), asset_url))
            saved_pairs.append('<div class="answer-match-entry"><div class="answer-question-comparison"><section><h3>第 %s 题</h3>%s</section><section><h3>答案与解析</h3>%s<button type="button" data-edit-saved-answer="%s">编辑答案与解析</button></section></div></div>' % (_e(doc.get("number")), render_question(doc, asset_url), solution, _e(item["id"])))
        answer_attachment += '<section class="saved-answer-comparisons">%s</section>' % "".join(saved_pairs)
    review_export_link = (
        '<a class="button-secondary" data-review-draft-export href="/api/documents/tasks/%s/review-export.zip">下载未审核校对稿（含未解决事项）</a>'
        '<small class="review-export-hint">下载前会先保存本页尚未保存的题目修改。</small>'
        % _e(task["id"])
        if any(not item.get("published_revision_id") for item in items)
        else ""
    )
    tag_jobs = task.get("automatic_tagging", [])
    tag_pending = sum(1 for job in tag_jobs if job.get("status") in ("queued", "running"))
    tag_failed = sum(1 for job in tag_jobs if job.get("status") == "failed")
    tag_done = sum(1 for job in tag_jobs if job.get("status") in ("tagged", "no_confident_tags", "skipped"))
    tag_status = (
        "自动标签：%d 道处理中，%d 道已完成，%d 道失败" % (tag_pending, tag_done, tag_failed)
        if tag_jobs else ""
    )
    publication_disabled = "" if task.get("paper_review_confirmed") else " disabled"
    return """<section class="document-review-page" data-document-review data-task-id="%s" data-task-status="%s" data-candidate-count="%s">
  <header class="review-heading"><div><a href="/documents">← 返回导入任务</a><p class="eyebrow">%s · %s</p><h1>整卷复核</h1><p>候选完整大题 %s 道；请核对题干、公式、选项、小问和图片，确认整卷无误后，再上传并核对答案解析。</p></div><a class="button-secondary" href="/api/documents/tasks/%s/source">下载原文件</a></header>
  <div class="document-review-workspace"><section class="source-panel"><h2>原卷对照</h2>%s</section><section class="candidate-panel"><div class="candidate-toolbar"><h2>题目编辑与预览</h2><span data-batch-status aria-live="polite"></span><span data-auto-tagging-status aria-live="polite">%s</span>%s%s</div>%s<div class="question-card-list">%s</div></section></div>
  <section class="paper-confirmation"><button type="button" data-confirm-paper>确认整卷题目无误，进入答案核对</button></section>
  %s
  <section class="answer-publication"%s><div class="publication-selection"><label><input type="checkbox" data-publish-select-all>全选题目</label><button type="button" data-publish-select-all-button>全选</button><span data-publish-selection-count aria-live="polite"></span></div><button type="button" data-confirm-items%s>答案与解析对照无误，入库选中题目</button></section>
</section>
""" % (
        _e(task["id"]),
        _e(task.get("status", "")),
        _e(task.get("item_count", len(items))),
        _e(task["file_name"]),
        _e(_status(task["status"])),
        _e(len(items)),
        _e(task["id"]),
        source_panel,
        _e(tag_status),
        ('<a class="button-secondary" href="/api/documents/tasks/%s/export.zip">下载已入库整卷包</a> · <a class="button-secondary" href="/api/documents/tasks/%s/export.zip?include_solution=1">含答案整卷包</a>' % (_e(task["id"]), _e(task["id"]))) if task.get("published_count") else "",
        review_export_link,
        _source_asset_gallery(task["id"], source_assets),
        "".join(cards) if cards else "<p class='document-empty'>尚未生成题目候选。任务可能是答案文件，或转换未发现题号边界。</p>",
        answer_attachment,
        "" if task.get("paper_review_confirmed") else " hidden",
        publication_disabled,
    )
