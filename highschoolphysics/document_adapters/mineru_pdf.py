"""Adapter for the MinerU cloud API result format."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

from ..document_models import validate_document_ir
from ..document_store import DocumentStoreError
from . import AdapterError


MAX_PDF_PAGES = 100


MISSING_FORMULA_LAYER_RE = re.compile(
    r"(?m)(?:[A-D][.．、][ \t]{2,}[B-D][.．、]"
    r"|(?:大小为|质量为|半径为|速度为|功率为|做功为|表达式为|处在|初速度为)[ \t]{2,}(?:[，。、；]|$)"
    r"|的[ \t]{2,}倍)"
)


def _has_missing_formula_layer(text):
    if not text:
        return False
    return bool(MISSING_FORMULA_LAYER_RE.search(text))


def _normalize_mineru_markdown(markdown):
    if not isinstance(markdown, str) or not markdown:
        return ""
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


def _select_method(source_path):
    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        return "ocr"
    try:
        result = subprocess.run(
            [pdftotext, "-f", "1", "-l", "3", "-layout", str(source_path), "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "ocr"
    extracted = result.stdout.decode("utf-8", "ignore")
    if result.returncode != 0 or len(extracted.strip()) < 40 or _has_missing_formula_layer(extracted):
        return "ocr"
    return "auto"


def _safe_bbox(raw, width, height):
    if not isinstance(raw, (list, tuple)) or len(raw) != 4 or width <= 0 or height <= 0:
        return None
    x0, y0, x1, y1 = raw
    try:
        box = [float(x0) / width, float(y0) / height, float(x1) / width, float(y1) / height]
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    box = [max(0.0, min(1.0, value)) for value in box]
    if box[0] > box[2] or box[1] > box[3]:
        return None
    return box


def _page_formula_index(middle):
    result = {}
    for page in middle.get("pdf_info", []):
        page_index = page.get("page_idx")
        formulas = []
        for block in page.get("para_blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    if span.get("type") == "inline_equation":
                        bbox = span.get("bbox") or block.get("bbox")
                        if isinstance(bbox, list) and len(bbox) == 4:
                            formulas.append([float(v) for v in bbox])
        result[page_index] = formulas
    return result


def _has_formula_for_block(item, formulas):
    bbox = item.get("bbox")
    if not isinstance(bbox, list):
        return False
    try:
        target = [float(v) for v in bbox]
    except (TypeError, ValueError):
        return False
    return any(
        min(target[2], source[2]) >= max(target[0], source[0])
        and min(target[3], source[3]) >= max(target[1], source[1])
        for source in formulas.get(item.get("page_idx"), [])
    )


def _contains_math_markup(markdown):
    """Catch editable OCR equations even when MinerU's two bbox streams miss."""
    if not isinstance(markdown, str):
        return False
    return bool(re.search(r"(?<!\\)(?:\$|\\\(|\\\[|\\begin\{(?:equation|align|gather)\})", markdown))


def convert_pdf(
    source_path,
    store,
    school_id,
    document_id,
    conversion_id,
    source_sha256,
    work_dir,
    timeout_seconds=1200,
    source_locator=None,
    cancel_event=None,
    api_config=None,
):
    if not api_config:
        raise AdapterError("provider_not_ready", "MinerU API is not configured")
    from .mineru_api import convert_pdf as convert_pdf_api

    source_path = Path(source_path).resolve()
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    input_path = work_dir / "source.pdf"
    if input_path != source_path:
        shutil.copyfile(source_path, input_path)
    api_config = dict(api_config)
    api_config["data_id"] = "doc-" + source_sha256[:24] + "-" + str(api_config.get("task_id", ""))[-64:]
    api_config["is_ocr"] = _select_method(input_path) == "ocr"
    remote = convert_pdf_api(
        input_path,
        work_dir,
        api_config,
        timeout_seconds=timeout_seconds,
        cancel_event=cancel_event,
    )
    base = remote["base"]
    markdown_path = remote["markdown_path"]
    middle_path = remote["middle_path"]
    content_path = remote["content_path"]
    method = "cloud-api-ocr" if api_config["is_ocr"] else "cloud-api-text"
    expected_backend = remote["backend"]
    adapter_name = "mineru-cloud-api"
    adapter_version = remote["version"]
    try:
        middle = json.loads(middle_path.read_text(encoding="utf-8"))
        content = json.loads(content_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AdapterError("invalid_adapter_output", "MinerU returned malformed output") from exc
    if not isinstance(middle, dict):
        raise AdapterError("invalid_adapter_output", "MinerU returned an invalid layout document")
    pages_in = middle.get("pdf_info")
    if not isinstance(pages_in, list) or not pages_in or len(pages_in) > MAX_PDF_PAGES:
        raise AdapterError("invalid_adapter_output", "MinerU returned an invalid page list")
    page_sizes = {}
    for page in pages_in:
        width, height = page.get("page_size", (0, 0))
        if not isinstance(width, (int, float)) or not isinstance(height, (int, float)) or width <= 0 or height <= 0:
            raise AdapterError("invalid_adapter_output", "MinerU returned invalid page dimensions")
        page_sizes[page.get("page_idx")] = (float(width), float(height))
    if not isinstance(content, list):
        raise AdapterError("invalid_adapter_output", "MinerU content list is not an array")

    assets = {}
    issues = []
    blocks = []
    formulas = _page_formula_index(middle)
    for index, item in enumerate(content, 1):
        page_idx = item.get("page_idx")
        if page_idx not in page_sizes:
            raise AdapterError("invalid_adapter_output", "MinerU returned a block for an unknown PDF page")
        width, height = page_sizes[page_idx]
        kind = item.get("type")
        block_issues = []
        if kind == "image":
            img_path = item.get("img_path")
            if not isinstance(img_path, str) or not img_path:
                raise AdapterError("invalid_adapter_output", "MinerU image block has no asset path")
            image_path = (base / img_path).resolve()
            if not image_path.is_relative_to(base.resolve()) or not image_path.is_file():
                raise AdapterError("unresolved_assets", "MinerU referenced an image outside its output package")
            try:
                asset = store.store_asset(school_id, image_path.read_bytes(), {"kind": "pdf", "page": page_idx + 1, "bbox": item.get("bbox"), "asset_role": "figure"})
            except DocumentStoreError as exc:
                block_issues.append({"code": "image_asset_unavailable", "severity": "blocking", "field": "p%d-b%d" % (page_idx + 1, index), "message": str(exc)})
                issues.extend(block_issues)
                markdown = ""
                asset_id = None
            else:
                assets[asset["id"]] = asset
                asset_id = asset["id"]
                markdown = "![原卷插图](asset:%s)" % asset_id
            block_type = "figure"
            asset_ids = [asset_id] if asset_id else []
        else:
            markdown = item.get("text", "") if isinstance(item.get("text", ""), str) else ""
            markdown = _normalize_mineru_markdown(markdown)
            if kind in ("footer", "page_number"):
                block_type = "footer"
            elif item.get("text_level"):
                block_type = "heading"
            else:
                block_type = "paragraph"
            asset_ids = []
            if _has_formula_for_block(item, formulas) or _contains_math_markup(markdown):
                block_issues.append({
                    "code": "formula_ocr_requires_review",
                    "severity": "review",
                    "field": "p%d-b%d" % (page_idx + 1, index),
                    "message": "OCR 公式必须与原卷逐式核对",
                })
                issues.extend(block_issues)
        markdown = markdown.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not markdown and block_type != "figure":
            continue
        page_number = page_idx + 1
        if (
            block_type == "paragraph"
            and blocks
            and blocks[-1]["type"] == "paragraph"
            and blocks[-1]["page"] == page_number
            and blocks[-1]["markdown"].rstrip().endswith("、")
            and not re.match(r"^(?:\d{1,3}\s*[.．、]|[（(]\s*\d+\s*[）)]|\(?[A-H][).．、]|[①②③④⑤⑥])", markdown)
        ):
            blocks[-1]["markdown"] = blocks[-1]["markdown"].rstrip() + markdown.lstrip()
            for bi in block_issues:
                if bi not in blocks[-1]["issues"]:
                    blocks[-1]["issues"].append(bi)
            continue
        locator = {"kind": "pdf", "page": page_number, "pdf_page": page_number, "content_list_index": index}
        if source_locator:
            locator.update(source_locator)
        block_id = "p%d-b%04d" % (page_number, index)
        blocks.append({
            "id": block_id,
            "type": block_type,
            "page": page_number,
            "column": None,
            "order": len(blocks) + 1,
            "bbox": _safe_bbox(item.get("bbox"), width, height),
            "markdown": markdown,
            "asset_ids": asset_ids,
            "source_locator": locator,
            "issues": block_issues,
        })

    output_markdown = "\n\n".join(block["markdown"] for block in blocks if block["markdown"])
    if not output_markdown.strip() or not blocks:
        raise AdapterError("empty_document", "MinerU did not recognize editable text or figure blocks")
    represented_pages = {block["page"] for block in blocks}
    missing_pages = sorted(set(range(1, len(pages_in) + 1)) - represented_pages)
    if missing_pages:
        raise AdapterError("invalid_adapter_output", "MinerU did not return content blocks for every PDF page")
    page_models = [
        {
            "page": page["page_idx"] + 1,
            "width": page_sizes[page["page_idx"]][0],
            "height": page_sizes[page["page_idx"]][1],
            "rotation_applied": 0,
        }
        for page in pages_in
    ]
    document = {
        "schema_version": 1,
        "document_id": document_id,
        "conversion_id": conversion_id,
        "source_sha256": source_sha256,
        "pages": page_models,
        "blocks": blocks,
        "assets": [{key: asset[key] for key in ("id", "sha256", "mime_type", "width_px", "height_px", "storage_key")} for asset in assets.values()],
        "issues": issues,
    }
    validate_document_ir(document, known_asset_ids=set(assets))
    formula_count = sum(len(value) for value in formulas.values())
    manifest = {
        "schema_version": 1,
        "adapter": adapter_name,
        "adapter_version": adapter_version,
        "backend": middle.get("_backend") or expected_backend,
        "method": method,
        "source_sha256": source_sha256,
        "rendered_source_sha256": hashlib.sha256(source_path.read_bytes()).hexdigest(),
        "page_count": len(pages_in),
        "block_count": len(blocks),
        "formula_count": formula_count,
        "asset_count": len(assets),
        "issues": issues,
    }
    return {
        "adapter_name": adapter_name,
        "adapter_version": adapter_version,
        "document": document,
        "markdown": output_markdown,
        "assets": list(assets.values()),
        "layout": document,
        "manifest": manifest,
    }
