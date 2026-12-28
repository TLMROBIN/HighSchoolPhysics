"""Local answer-card evidence and question-grouped marking for daily training."""
from collections import Counter
import hashlib
import io
import json
import math
import os
from pathlib import Path
import tempfile

from . import response_workflow as responses
from .choice_answers import CHOICE_TYPES
from .errors import InvalidRequest, StateConflict
from .ingestion_pipeline import atomic_json, digest_file
from .repository import loads
from .response_scans import _pages

CARD_VERSION = 1


def _write_image(path, image):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".image-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(image)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def render_cards(folder, sources, directory, issues):
    """Reuse the scan worker's PDF/image normalization; cache independently per file."""
    import base64

    pages = []
    for source in sources:
        name, sha = source["path"], source["sha"]
        source_dir = directory / "pages" / sha
        manifest = source_dir / "pages.json"
        if not manifest.exists():
            try:
                path = folder / name
                if path.stat().st_size > 20 * 1024 * 1024:
                    raise InvalidRequest("scan_size_limit")
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != sha:
                    raise StateConflict("scan_changed_during_read")
                if not raw.startswith((b"%PDF-", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                    raise InvalidRequest("scan_format_invalid")
                extracted = []
                with tempfile.TemporaryDirectory(prefix="hsp-daily-card-") as temp:
                    for number, page in enumerate(_pages([{"data": base64.b64encode(raw).decode()}], Path(temp)), 1):
                        data = page.read_bytes()
                        output = source_dir / f"{number}.png"
                        _write_image(output, data)
                        extracted.append(dict(page=number, sha=hashlib.sha256(data).hexdigest(),
                                              image=str(output.relative_to(directory))))
                if not extracted:
                    raise InvalidRequest("empty_scan")
                atomic_json(manifest, extracted)
            except (InvalidRequest, StateConflict, OSError):
                issues.append(dict(file=name, code="scan_unreadable"))
                continue
        for page in json.loads(manifest.read_text()):
            if digest_file(directory / page["image"]) != page["sha"]:
                raise StateConflict("缓存页图与指纹不一致")
            pages.append(dict(page, file=name, source_sha=sha))
    return pages


def snapshot_units(snapshot_inputs, school_id):
    rows, content = snapshot_inputs
    units = []
    for row in sorted(rows, key=lambda row: row["position"]):
        binding = content.get(row["id"])
        if binding and binding["school_id"] != school_id:
            binding = None
        if not binding or binding["answer_state"] != "verified":
            continue
        doc = binding["document"]
        child = next((child for child in doc["children"] if child["key"] == binding["child_key"]), doc)
        label = str(doc["number"]) + str(binding["child_label"])
        rule = loads(row["grading_rule_json"], {})
        units.append(dict(label=label, snapshot_id=row["id"], rule=rule, options=loads(row["options_json"], {}),
                          question_sha=responses.digest([doc["stem_md"], child["stem_md"], child["options"],
                                                         child["answer_md"], child["analysis_md"],
                                                         child["source_spans"], binding["revision_id"], rule])))
    counts = Counter(unit["label"] for unit in units)
    if any(count != 1 for count in counts.values()):
        raise StateConflict("真实考试快照的原卷题号或小问标识不唯一")
    return {unit["label"]: unit for unit in units}


def _crop(image, box):
    if (not isinstance(box, list) or len(box) != 4
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in box)):
        raise InvalidRequest("invalid_crop")
    x1, y1, x2, y2 = box
    if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
        raise InvalidRequest("invalid_crop")
    width, height = image.size
    result = image.crop((round(x1 * width), round(y1 * height), round(x2 * width), round(y2 * height)))
    if min(result.size) < 3:
        raise InvalidRequest("invalid_crop")
    return result


def _ink(image):
    bins = image.convert("L").histogram()
    return sum(bins[:150]) / (image.width * image.height)


def _choice(image, unit, cell):
    bubbles = cell.get("bubbles")
    if not isinstance(bubbles, dict) or set(bubbles) != set(unit["options"]) or not bubbles:
        raise InvalidRequest("choice_layout_pending")
    levels, regions = {}, []
    x1, y1, x2, y2 = cell["box"]
    for label, box in bubbles.items():
        bubble = _crop(image, box)
        bx1, by1, bx2, by2 = box
        if not (x1 <= bx1 < bx2 <= x2 and y1 <= by1 < by2 <= y2):
            raise InvalidRequest("bubble_outside_question")
        for ox1, oy1, ox2, oy2 in regions:
            if max(bx1, ox1) < min(bx2, ox2) and max(by1, oy1) < min(by2, oy2):
                raise InvalidRequest("bubble_regions_overlap")
        regions.append(box)
        levels[label] = _ink(bubble)
    marked = "".join(sorted(label for label, level in levels.items() if level >= .55))
    # A gray/intermediate signal includes erasure, light fill, or a poor scan.
    if cell.get("ambiguous") is True or any(.15 < level < .55 for level in levels.values()):
        return marked, "ambiguous_mark"
    if not marked:
        return "", "blank_needs_review"
    if unit["rule"]["type"] == "single_choice" and len(marked) != 1:
        return marked, "multiple_marks_on_single_choice"
    return marked, ""


def _png(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _participants(conn, aid, school, class_ids):
    return [dict(row) for row in conn.execute(
        """select u.id,u.student_no,u.display_name,u.class_id from assessment_participants p
           join users u on u.id=p.student_id where p.assessment_id=? and p.status='present'
           and u.school_id=? and u.status='active' order by u.id""", (aid, school))
        if row["class_id"] in class_ids]


def build_records(batch, aid, sources, directory, receipt, issues, *, units):
    from PIL import Image

    conn, actor = batch.conn, batch.actor
    if not units:
        raise StateConflict("没有可批改的已核验考试快照")
    roster = _participants(conn, aid, actor["school_id"], batch.scope)
    pages = render_cards(batch.folder, sources, directory, issues)
    atomic_json(directory / "cards.json", dict(
        assessment=aid, units=units, pages=pages,
        classes=[dict(id=group["id"], name=group["name"]) for group in batch.classes]))
    layouts, identities = receipt.get("layouts", {}), receipt.get("pages", {})
    grades, rubrics = receipt.get("grades", {}), receipt.get("rubrics", {})
    packet, candidates = {}, {}
    seen_pages = set()
    for page in pages:
        page_sha = page["sha"]
        if page_sha in seen_pages:
            issues.append(dict(page=page, code="duplicate_scan_page"))
            continue
        seen_pages.add(page_sha)
        identity = identities.get(page_sha, {})
        if identity.get("checked_source") is True and (identity.get("side") == "back" or identity.get("skip") is True):
            continue
        class_id = identity.get("class_id")
        student_id_hint = str(identity.get("student_id") or "").strip()
        number = str(identity.get("student_no") or "").strip()
        name = str(identity.get("observed_name") or "").strip()
        class_roster = [entry for entry in roster if not class_id or entry["class_id"] == class_id]
        if student_id_hint:
            names = [entry for entry in class_roster if entry["id"] == student_id_hint]
        elif number:
            names = [entry for entry in class_roster if number == (entry["student_no"] or "").strip()]
        elif name:
            names = [entry for entry in class_roster if name == (entry["display_name"] or "").strip()]
        else:
            names = []
        if identity.get("checked_source") is not True or len(names) != 1 or (name and name != names[0]["display_name"]):
            issues.append(dict(page=page, code="awaiting_student"))
            continue
        student = names[0]["id"]
        layout = layouts.get(identity.get("layout"), {})
        cells = {**layout, **identity.get("cells", {})}
        if not cells:
            issues.append(dict(page=page, code="card_layout_pending"))
            continue
        with Image.open(directory / page["image"]) as image:
            for label, cell in sorted(cells.items()):
                unit = units.get(label)
                if unit is None:
                    issues.append(dict(page=page, number=label, code="snapshot_unit_missing"))
                    continue
                try:
                    if not isinstance(cell, dict):
                        raise InvalidRequest("invalid_card_cell")
                    crop = _crop(image, cell.get("box"))
                    cropped = _png(crop)
                    crop_sha = hashlib.sha256(cropped).hexdigest()
                    rubric = rubrics.get(label, "")
                    token = batch_key("mark", page_sha, label, unit["question_sha"], crop_sha, cell, rubric)
                    record = dict(snapshot_id=unit["snapshot_id"], student_id=student, answer="",
                                  source_row=page["page"], reason=f"日常训练页图 {page_sha}，题号 {label}")
                    choice = unit["rule"]["type"] in CHOICE_TYPES
                    if choice:
                        # Keep a versioned cache of mark detection, independent of the answer key.
                        cache_key = batch_key("omr", page_sha, sorted(unit["options"]),
                                              unit["rule"]["type"], cell)
                        cache_path = directory / "marks" / f"{cache_key}.json"
                        found = read_cached(cache_path)
                        if found is None:
                            try:
                                found = list(_choice(image, unit, cell))
                            except InvalidRequest as exc:
                                found = ["", str(exc)]
                            atomic_json(cache_path, found)
                        record["answer"], pending = found
                    else:
                        crop_path = directory / "crops" / f"{crop_sha}.png"
                        if not crop_path.exists():
                            _write_image(crop_path, cropped)
                        elif digest_file(crop_path) != crop_sha:
                            raise StateConflict("缓存裁片与指纹不一致")
                        group = packet.setdefault(label, dict(question=unit, rubric=rubric, cards=[]))
                        group["cards"].append(dict(token=token, crop=str(crop_path.relative_to(directory))))
                        verdict = grades.get(token, {})
                        score, reason = verdict.get("score"), str(verdict.get("reason") or "").strip()
                        pending = "subjective_review_pending"
                        if (isinstance(rubric, str) and rubric.strip() and verdict.get("checked_source") is True
                                and type(score) in (int, float) and math.isfinite(score)
                                and 0 <= score <= unit["rule"]["points"] and reason
                                and cell.get("ambiguous") is not True and _ink(crop) > .005
                                and verdict.get("state") == "graded"
                                and (unit["rule"]["bank_type"] in {"experiment", "solution"}
                                     or unit["rule"]["type"] in {"experiment", "short_answer", "structured"})):
                            record.update(score=score, max_score=unit["rule"]["points"],
                                          reason=record["reason"] + "；" + reason[:1000])
                            pending = ""
                    if pending:
                        record.update(supplied_outcome="pending", reason=record["reason"] + "；" + pending)
                        issues.append(dict(page=page, number=label, code=pending))
                    record["source_asset_id"] = batch_key("card-daily", aid, student, page_sha)
                    record["reason"] += "；版本 " + token
                    pair = (student, unit["snapshot_id"])
                    candidates.setdefault(pair, []).append((record, page))
                except InvalidRequest as exc:
                    issues.append(dict(page=page, number=label, code=str(exc)))
    atomic_json(directory / "marking.json", packet)
    records, assets = {}, {}
    for pair, matches in sorted(candidates.items()):
        if len(matches) != 1:
            issues.append(dict(student_id=pair[0], snapshot_id=pair[1], code="duplicate_card_unit",
                               pages=[page for _, page in matches]))
            continue
        record, page = matches[0]
        records[pair] = record
        assets[record["source_asset_id"]] = (pair[0], page)
    for student in roster:
        missing = [label for label, unit in units.items()
                   if (student["id"], unit["snapshot_id"]) not in records]
        if missing:
            issues.append(dict(student_id=student["id"], units=missing, code="no_card_or_missing_units"))
    return records, assets, responses.digest(roster)


def batch_key(prefix, *parts):
    return prefix + "-" + responses.digest([CARD_VERSION, *parts])[:40]


def read_cached(path):
    return json.loads(path.read_text()) if path.exists() else None


def preprocess_card_pages(raw_bytes, filename, *, max_pages=100, preview_max_edge=1400):
    """Split PDF/image scans, normalize pale pages, and score front/back heuristics."""
    import base64
    from PIL import Image, ImageOps

    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        raise InvalidRequest("扫描文件内容为空")
    raw = bytes(raw_bytes)
    if len(raw) > 20 * 1024 * 1024:
        raise InvalidRequest("单个扫描文件不能超过 20MB")
    if not raw.startswith((b"%PDF-", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
        raise InvalidRequest("扫描文件仅支持 PDF、PNG 或 JPEG")
    results = []
    with tempfile.TemporaryDirectory(prefix="hsp-preprocess-") as temp:
        page_paths = list(_pages([{"data": base64.b64encode(raw).decode()}], Path(temp)))
        if len(page_paths) > max_pages:
            raise InvalidRequest(f"单次最多预处理 {max_pages} 页")
        for number, path in enumerate(page_paths, 1):
            page_bytes = path.read_bytes()
            page_sha = hashlib.sha256(page_bytes).hexdigest()
            with Image.open(io.BytesIO(page_bytes)) as opened:
                gray = ImageOps.exif_transpose(opened).convert("L")
                w, h = gray.size
                hist = gray.histogram()
                total = max(1, w * h)
                dark_ratio = sum(hist[:180]) / total
                # Light-scan contrast stretch using 1st/99th percentiles when content is pale.
                lo = next((i for i in range(256) if sum(hist[:i + 1]) >= total * 0.01), 0)
                hi = next((i for i in range(255, -1, -1) if sum(hist[i:]) >= total * 0.01), 255)
                normalized = False
                if dark_ratio < 0.025 and hi > lo and hi - lo < 180:
                    scale = 255.0 / max(1, hi - lo)
                    gray = gray.point(lambda p: max(0, min(255, int((p - lo) * scale))))
                    normalized = True
                top_strip = gray.crop((0, 0, w, max(1, int(h * 0.12))))
                bot_strip = gray.crop((0, max(0, int(h * 0.88)), w, h))
                top_ink = _ink(top_strip)
                bot_ink = _ink(bot_strip)
                # Front answer sheets typically carry a denser header and bottom barcode strip.
                likely_front = top_ink >= 0.025 or bot_ink >= 0.025
                preview = gray.convert("RGB")
                if max(preview.size) > preview_max_edge:
                    preview.thumbnail((preview_max_edge, preview_max_edge))
                buf = io.BytesIO()
                preview.save(buf, format="JPEG", quality=78, optimize=True)
                preview_bytes = buf.getvalue()
                results.append(dict(
                    page=number,
                    filename=filename,
                    sha256=page_sha,
                    width=w,
                    height=h,
                    dark_ratio=round(dark_ratio, 4),
                    top_ink=round(top_ink, 4),
                    bottom_ink=round(bot_ink, 4),
                    contrast_normalized=normalized,
                    likely_side="front" if likely_front else "back_or_blank",
                    preview_mime="image/jpeg",
                    preview_bytes=len(preview_bytes),
                    preview_base64=base64.b64encode(preview_bytes).decode("ascii"),
                ))
    return results
