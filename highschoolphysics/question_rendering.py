"""Safe Markdown rendering shared by teacher and student question views."""

import html
import re
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token


ASSET_URI_RE = re.compile(r"^asset:([A-Za-z0-9_-]{1,64})$")
ALLOWED_LINK_SCHEMES = {"http", "https", "mailto"}


def _table_cell_breaks(state):
    """Allow only a bare line break inside table text; keep other HTML escaped."""
    in_table = False
    for token in state.tokens:
        if token.type == "table_open":
            in_table = True
        elif token.type == "table_close":
            in_table = False
        elif in_table and token.type == "inline":
            children = []
            for child in token.children or []:
                parts = re.split(r"<br\s*/?>", child.content, flags=re.I) if child.type == "text" else [child.content]
                if len(parts) == 1:
                    children.append(child)
                    continue
                for index, part in enumerate(parts):
                    if index:
                        children.append(Token("hardbreak", "br", 0))
                    text = Token("text", "", 0)
                    text.content = part
                    children.append(text)
            token.children = children


def _math_inline_rule(state, silent):
    source = state.src
    start = state.pos
    if source.startswith("$$", start):
        opening = closing = "$$"
    elif source.startswith("$", start):
        opening = closing = "$"
    elif source.startswith(r"\(", start):
        opening, closing = r"\(", r"\)"
    elif source.startswith(r"\[", start):
        opening, closing = r"\[", r"\]"
    else:
        return False

    cursor = start + len(opening)
    while cursor < state.posMax:
        end = source.find(closing, cursor, state.posMax)
        if end < 0:
            return False
        backslashes = 0
        probe = end - 1
        while probe >= cursor and source[probe] == "\\":
            backslashes += 1
            probe -= 1
        if backslashes % 2 == 0:
            content = source[cursor:end]
            if not content:
                return False
            if not silent:
                token = state.push("math_inline", "", 0)
                token.content = content
                token.markup = opening
                token.info = closing
                state.pos = end + len(closing)
            return True
        cursor = end + len(closing)
    return False


def _render_math_inline(self, tokens, index, _options, _env):
    token = tokens[index]
    return html.escape(token.markup + token.content + token.info, quote=False)


def question_math_asset_tags(asset_version):
    version = html.escape(str(asset_version), quote=True)
    head = (
        '<link rel="stylesheet" href="/assets/vendor/katex/katex.min.css?v=%s">'
        '<link rel="stylesheet" href="/assets/question-rendering.css?v=%s">'
    ) % (version, version)
    scripts = (
        '<script defer src="/assets/vendor/katex/katex.min.js?v=%s"></script>'
        '<script defer src="/assets/vendor/katex/contrib/auto-render.min.js?v=%s"></script>'
        '<script defer src="/assets/question-rendering.js?v=%s"></script>'
    ) % (version, version, version)
    return head, scripts


def _allowed_image_url(value):
    return isinstance(value, str) and value.startswith("/") and not value.startswith("//")


def _make_markdown_parser(asset_url):
    parser = MarkdownIt(
        "commonmark",
        {
            "html": False,
            "linkify": False,
            "typographer": False,
            "breaks": False,
        },
    ).enable(("table", "strikethrough"))
    # Protect math before CommonMark emphasis parses LaTeX subscripts such as
    # F_{1}. The bundled KaTeX auto-render pass consumes these intact delimiters.
    parser.inline.ruler.before("escape", "math_inline", _math_inline_rule)
    parser.add_render_rule("math_inline", _render_math_inline)
    parser.core.ruler.after("inline", "table_cell_breaks", _table_cell_breaks)

    def render_image(_renderer, tokens, index, _options, _env):
        token = tokens[index]
        source = token.attrGet("src") or ""
        match = ASSET_URI_RE.fullmatch(source)
        if not match:
            return '<span class="question-image-unavailable">图片引用无效：%s</span>' % html.escape(
                token.content or "未命名图片"
            )
        resolved = asset_url(match.group(1)) if asset_url else None
        if not _allowed_image_url(resolved):
            return '<span class="question-image-unavailable">图片待复核：%s</span>' % html.escape(
                token.content or "未命名图片"
            )
        # Only a bounded, explicit image size hint is allowed from Markdown.
        hint = token.attrGet("title") or ""
        classes = "question-content-image"
        if hint == "wide":
            classes += " figure-wide"
        if re.fullmatch(r"right width=\d{2,3}", hint):
            classes += " figure-right"
        width = re.fullmatch(r"(?:right )?width=(\d{2,3})", hint)
        style = ' style="width:%dpx"' % max(80, min(720, int(width.group(1)))) if width else ""
        return (
            '<img class="%s" src="%s" alt="%s"%s '
            'loading="lazy" decoding="async">'
            % (classes, html.escape(resolved, quote=True), html.escape(token.content or "", quote=True), style)
        )

    def render_link_open(renderer, tokens, index, options, env):
        token = tokens[index]
        href = token.attrGet("href") or ""
        parsed = urlsplit(href)
        safe = (
            parsed.scheme.lower() in ALLOWED_LINK_SCHEMES
            or (not parsed.scheme and href.startswith("#"))
        )
        if not safe:
            token.attrSet("href", "#blocked-content-link")
            token.attrSet("aria-disabled", "true")
            token.attrSet("class", "blocked-content-link")
            return renderer.renderToken(tokens, index, options, env)
        if parsed.scheme.lower() in ("http", "https"):
            token.attrSet("target", "_blank")
            token.attrSet("rel", "noopener noreferrer")
        return renderer.renderToken(tokens, index, options, env)

    parser.add_render_rule("image", render_image)
    parser.add_render_rule("link_open", render_link_open)
    return parser


def _normalize_inline_html_scripts(markdown):
    text = re.sub(
        r"([A-Za-z0-9]+)\s*<sub>\s*([^<>]+?)\s*</sub>",
        lambda m: "$%s_{%s}$" % (m.group(1), m.group(2).strip()),
        markdown,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"([A-Za-z0-9]+)\s*<sup>\s*([^<>]+?)\s*</sup>",
        lambda m: "$%s^{%s}$" % (m.group(1), m.group(2).strip()),
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\$E\s*_\s*\{\s*\\?\s*:?\s*\\mathbb\s*\{\s*H\s*\}\s*\}\s*\$\s*([12])",
        lambda m: r"$E_{\text{电}%s}$" % m.group(1),
        text,
    )
    text = re.sub(
        r"E\s*_\s*\{\s*(?:\\?\s*:?\s*\\mathbb\s*\{\s*H\s*\}\s*\}\s*([12])?|\\not\s*\\parallel\s*([12])?\s*\})",
        lambda m: r"E_{\text{电}%s}" % (m.group(1) or m.group(2) or ""),
        text,
    )
    return text


def render_markdown(markdown, asset_url=None):
    if not isinstance(markdown, str):
        raise TypeError("Markdown content must be a string")
    parser = _make_markdown_parser(asset_url)
    normalized = _normalize_inline_html_scripts(markdown)
    safe_headings = re.sub(
        r"(?m)^## (题干|选项|小问|答案|解析)\s*$",
        lambda match: "### " + match.group(1),
        normalized,
    )
    rendered = parser.render(safe_headings)
    rendered = re.sub(
        r"<p>\s*((?:<img\b[^>]*>\s*)+)</p>(?:\s*<p>\s*((?:<img\b[^>]*>\s*)+)</p>)+",
        lambda m: '<p class="question-figure-row">' + "".join(re.findall(r"<img\b[^>]*>", m.group(0))) + "</p>",
        rendered,
    )
    rendered = re.sub(
        r"<p>\s*((?:<img\b[^>]*>\s*){2,})</p>",
        r'<p class="question-figure-row">\1</p>',
        rendered,
    )
    return rendered


def render_question(document, asset_url=None, include_solution=False, child_key=None, include_options=True, compact_layout=False, *, report_buttons=None):
    """Render one full question or a child with shared parent conditions."""
    report_buttons = report_buttons or {}
    title = html.escape(str(document.get("number", "")))
    parts = ['<article class="question-content%s" data-question-number="%s">' % (' question-structured' if document.get('children') or document.get('kind') in ('experiment','fill','structured','short_answer') else '', title)]
    stem_html = render_markdown(document.get("stem_md", ""), asset_url)
    image_options = bool(document.get("options")) and all(re.fullmatch(r'\s*!\[[^\]]*\]\(asset:[^)]+\)\s*', option['markdown']) for option in document['options'])
    figures = []
    if compact_layout or (document.get("options") and include_options):
        def collect_figure(match):
            figures.append(match.group(0))
            return ""
        stem_html = re.sub(r'<img\b[^>]*class="question-content-image(?: figure-right)?"[^>]*>', collect_figure, stem_html)
        stem_html = re.sub(r'<p(?:\s+class="question-figure-row")?>\s*</p>', "", stem_html)
    child_html = {}
    if compact_layout:
        for child in document.get('children', []):
            rendered = render_markdown(child['stem_md'], asset_url)
            rendered = re.sub(r'<img\b[^>]*class="question-content-image"[^>]*>', collect_figure, rendered)
            child_html[child['key']] = re.sub(r'<p(?:\s+class="question-figure-row")?>\s*</p>', '', rendered)
    parts.append('<div class="question-stem">%s</div>' % stem_html)
    multi_figures_class = " multi-choice-figures" if len(figures) > 1 else ""
    if figures:
        parts.append('<div class="choice-lower-layout%s%s">' % (' image-choice-lower-layout' if image_options else '', multi_figures_class))
        if compact_layout:
            parts.append('<div class="question-lower-text">')

    if include_options and document.get("options"):
        image_options = all(re.fullmatch(r'\s*!\[[^\]]*\]\(asset:[^)]+\)\s*', option['markdown']) for option in document['options'])
        parts.append('<ol class="question-options%s">' % (' question-image-options' if image_options else ''))
        for option in document["options"]:
            parts.append(
                '<li data-option-key="%s"><span class="option-key">%s.</span>'
                '<div>%s</div></li>'
                % (
                    html.escape(option["key"], quote=True),
                    html.escape(option["key"]),
                    render_markdown(option["markdown"], asset_url),
                )
            )
        parts.append("</ol>")

    if figures and not compact_layout:
        parts.append('<aside class="choice-figures%s">%s</aside></div>' % (multi_figures_class, "".join(figures)))
    children = document.get("children", [])
    selected = None
    if child_key is not None:
        selected = next((item for item in children if item.get("key") == child_key), None)
        if selected is None:
            raise ValueError("Unknown child key")
    display_children = [selected] if selected else children
    if display_children:
        parts.append('<ol class="question-children">')
        for child in display_children:
            parts.append(
                '<li data-child-key="%s"><strong>%s</strong><div>%s</div>'
                % (
                    html.escape(child["key"], quote=True),
                    html.escape(child["label"]),
                    child_html.get(child['key'], '') if compact_layout else render_markdown(child["stem_md"], asset_url),
                )
            )
            if include_options and child.get("options"):
                parts.append('<ol class="question-options">')
                for option in child["options"]:
                    parts.append(
                        '<li data-option-key="%s"><span class="option-key">%s.</span><div>%s</div></li>'
                        % (
                            html.escape(option["key"], quote=True),
                            html.escape(option["key"]),
                            render_markdown(option["markdown"], asset_url),
                        )
                    )
                parts.append("</ol>")
            parts.append(report_buttons.get(child["key"], ""))
            parts.append("</li>")
        parts.append("</ol>")
    else:
        parts.append(report_buttons.get("", ""))

    if figures and compact_layout:
        parts.append('</div><aside class="choice-figures%s">%s</aside></div>' % (multi_figures_class, ''.join(figures)))

    if include_solution:
        answer_parts = []
        if document.get("answer_md"):
            answer_parts.append(render_markdown(document["answer_md"], asset_url))
        if selected:
            if selected.get("answer_md"):
                answer_parts.append(render_markdown(selected["answer_md"], asset_url))
            if selected.get("analysis_md"):
                answer_parts.append(render_markdown(selected["analysis_md"], asset_url))
        elif children:
            for child in children:
                if child.get("answer_md"):
                    answer_parts.append("<h4>%s</h4>" % html.escape(child["label"]))
                    answer_parts.append(render_markdown(child["answer_md"], asset_url))
                if child.get("analysis_md"):
                    answer_parts.append(render_markdown(child["analysis_md"], asset_url))
        if document.get("analysis_md"):
            answer_parts.append(render_markdown(document["analysis_md"], asset_url))
        if answer_parts:
            answer_unit = selected or document
            if answer_unit.get('kind') in ('single_choice', 'multiple_choice') and answer_unit.get('answer_state') != 'verified':
                answer_parts.insert(0, '<p class="answer-review-note">标准答案待确认：原文答案缺失、冲突或尚未核对，暂不自动判定对错。</p>')
            parts.append('<section class="question-solution"><h3>参考答案与解析</h3>%s</section>' % "".join(answer_parts))
    parts.append("</article>")
    return "".join(parts)
