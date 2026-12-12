#!/usr/bin/env python3
"""Bounded, explicitly degraded original-page edition; no OCR or model calls."""
from __future__ import annotations

import argparse
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import fitz

from extract_native_market_sources import read_manifest, _original_inventory


TITLE = "Market Views · 研究原页选读"
LEGACY_TITLE = "Market Views 备用来源版（解析服务异常）"
SCHEMA = "market-views-source-preview-v1"
MAX_PAGES = 120
MAX_BYTES = 64 * 1024 * 1024
MAX_SCAN_PAGES = 20
MARKET_WORDS = re.compile(r"market|outlook|investment|econom|equity|bond|rate|inflation|valuation|forecast|市场|展望|投资|经济|利率|估值|预测", re.I)
TEXT_FONT_NAME = "SourcePreviewCJK"


@lru_cache(maxsize=1)
def _text_font_buffer():
    # MuPDF ships this font. Embed its bytes instead of relying on a reader's
    # optional Adobe-GB1 CJK package (the built-in china-s alias is unembedded).
    return fitz.Font("cjk").buffer


def digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def context(date, run_id, sha):
    if not re.fullmatch(r"[0-9]{6,8}", date) or not re.fullmatch(r"[1-9][0-9]*", run_id) or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("Invalid source preview provenance")
    return {"date": date, "producer_run_id": run_id, "execution_sha": sha}


def _selected_pages(document, limit):
    candidates = []
    for index in range(min(len(document), MAX_SCAN_PAGES)):
        page = document[index]
        if min(page.rect.width, page.rect.height) <= 0 or max(page.rect.width, page.rect.height) > 3000:
            continue
        thumbnail = page.get_pixmap(matrix=fitz.Matrix(.3, .3), colorspace=fitz.csGRAY, alpha=False)
        # Reject genuinely blank pages without requiring a recognized text layer.
        if sum(value < 245 for value in thumbnail.samples) < 20:
            continue
        score = min(30, len(MARKET_WORDS.findall(page.get_text())))
        candidates.append((-score, index))
    return sorted(index for _, index in sorted(candidates)[:limit])


def prepare(input_dir, manifest, output_dir, expected_reports, *, date, run_id, sha):
    """Bind exact PDFs, then retain at most two readable page images per report."""
    provenance = context(date, run_id, sha)
    raw_manifest, bindings = read_manifest(Path(manifest), expected_reports)
    originals = _original_inventory(Path(input_dir))
    if set(originals) != {row["source_pdf"] for row in bindings}:
        raise ValueError("Original PDF inventory differs from the selected manifest")
    output = Path(output_dir)
    if output.exists() or output.is_symlink():
        raise ValueError("Preview destination must be new")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".source-preview-") as temporary:
        root = Path(temporary) / "preview"
        root.mkdir()
        (root / "selected_to_process_manifest.json").write_bytes(raw_manifest)
        rows, page_count, total_bytes = [], 0, 0
        limit = max(1, min(2, MAX_PAGES // expected_reports))
        for index, binding in enumerate(bindings, 1):
            original = originals[binding["source_pdf"]]
            if digest(original) != binding["content_sha256"]:
                raise ValueError("Original PDF SHA-256 differs from the selected manifest")
            row = {**binding, "pages": [], "source_page_count": 0, "status": "not_rendered"}
            if page_count >= MAX_PAGES:
                row["status"] = "page_budget"
                rows.append(row)
                continue
            try:
                document = fitz.open(original)
            except Exception:
                row["status"] = "unreadable_pdf"
                rows.append(row)
                continue
            with document:
                row["source_page_count"] = len(document)
                if document.is_encrypted or document.needs_pass or document.is_repaired or not len(document):
                    row["status"] = "unreadable_pdf"
                    rows.append(row)
                    continue
                for number in _selected_pages(document, min(limit, MAX_PAGES - page_count)):
                    page = document[number]
                    # Full page at up to 150 dpi; a bounded long edge avoids huge diagrams.
                    scale = min(150 / 72, 2400 / max(page.rect.width, page.rect.height))
                    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False)
                    raw = pixmap.tobytes("jpeg", jpg_quality=85)
                    if total_bytes + len(raw) > MAX_BYTES:
                        row["status"] = "byte_budget"
                        break
                    name = f"report_{index:04d}_page_{number + 1:04d}.jpg"
                    (root / name).write_bytes(raw)
                    row["pages"].append({"page": number + 1, "image": name,
                        "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
                        "width": pixmap.width, "height": pixmap.height})
                    total_bytes += len(raw)
                    page_count += 1
                if row["pages"]:
                    row["status"] = "selected_pages"
                elif row["status"] == "not_rendered":
                    row["status"] = "no_nonblank_page_in_scan_window"
            rows.append(row)
        if not page_count:
            raise ValueError("No readable original pages available for a source edition")
        receipt = {"schema": SCHEMA, "status": "degraded", "title": TITLE,
            "source_context": provenance, "manifest_sha256": hashlib.sha256(raw_manifest).hexdigest(),
            "report_count": expected_reports, "selected_page_count": page_count,
            "selected_image_bytes": total_bytes, "scan_pages_per_report": MAX_SCAN_PAGES,
            "max_pages": MAX_PAGES, "max_bytes": MAX_BYTES, "reports": rows}
        (root / "source_preview_receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2))
        validate(root, expected_reports, date=date, run_id=run_id, sha=sha)
        os.replace(root, output)
    return receipt


def validate(root, expected_reports, *, date, run_id, sha):
    root = Path(root)
    value = json.loads((root / "source_preview_receipt.json").read_text())
    manifest, bindings = read_manifest(root / "selected_to_process_manifest.json", expected_reports)
    if (value.get("schema") != SCHEMA or value.get("status") != "degraded" or value.get("title") not in (TITLE, LEGACY_TITLE)
            or value.get("source_context") != context(date, run_id, sha)
            or value.get("manifest_sha256") != hashlib.sha256(manifest).hexdigest()
            or value.get("report_count") != expected_reports or len(value.get("reports", [])) != expected_reports):
        raise ValueError("Source edition provenance differs")
    pages, size, images = 0, 0, set()
    for index, (row, binding) in enumerate(zip(value["reports"], bindings), 1):
        if any(row.get(key) != item for key, item in binding.items()) or len(row.get("pages", [])) > 2:
            raise ValueError("Source edition report binding differs")
        for page in row["pages"]:
            number = page.get("page")
            if type(number) is not int or not 1 <= number <= min(MAX_SCAN_PAGES, row["source_page_count"]):
                raise ValueError("Source edition page position differs")
            expected_name = f"report_{index:04d}_page_{number:04d}.jpg"
            if page.get("image") != expected_name or expected_name in images:
                raise ValueError("Source edition image path differs")
            image = root / expected_name
            if image.is_symlink() or not image.is_file() or digest(image) != page.get("sha256") or image.stat().st_size != page.get("bytes"):
                raise ValueError("Source edition image integrity differs")
            pix = fitz.Pixmap(str(image))
            if [pix.width, pix.height] != [page.get("width"), page.get("height")] or max(pix.width, pix.height) > 2401:
                raise ValueError("Source edition image geometry differs")
            pages += 1
            size += image.stat().st_size
            images.add(expected_name)
    if not 0 < pages <= MAX_PAGES or size > MAX_BYTES or pages != value.get("selected_page_count") or size != value.get("selected_image_bytes"):
        raise ValueError("Source edition coverage or size differs")
    return value


def _text(page, rect, text, size=11, color=(.12, .16, .22)):
    page.insert_font(fontname=TEXT_FONT_NAME, fontbuffer=_text_font_buffer())
    if page.insert_textbox(fitz.Rect(rect), text, fontname=TEXT_FONT_NAME, fontsize=size, color=color) < 0:
        raise ValueError("Source edition text does not fit")


def render(root, output, expected_reports, *, date, run_id, sha):
    from prepare_public_market_view_pdf import ENDING_PAGE_MARKER
    receipt = validate(root, expected_reports, date=date, run_id=run_id, sha=sha)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Number only the sources that readers can actually open. All original
    # bindings (including unrendered files) stay in the validated receipt.
    from institution_names import infer_institution_name
    shown = [row for row in receipt["reports"] if row["pages"]]
    entries = []
    for index, row in enumerate(shown, 1):
        # A fixed-list institution label is safe even for opaque filenames.
        name = infer_institution_name(row["source_pdf"])
        label = f"{index:02d}   {name or '研究原文'}"
        for selected in row["pages"]:
            entries.append((label, selected))
    per_sheet = 9
    directory_count = (len(entries) + per_sheet - 1) // per_sheet
    issue = "20" + date if len(date) == 6 else date
    display_date = f"{issue[:4]}.{issue[4:6]}.{issue[6:]}"
    navy, copper, slate = (.075, .184, .29), (.6, .286, .118), (.302, .38, .439)
    with fitz.open() as document:
        # Preallocate destinations so the index and reverse links are valid
        # before the public export removes the last (private) page.
        for _ in range(directory_count + len(entries)):
            document.new_page(width=595, height=842)
        for sheet in range(directory_count):
            page = document[sheet]
            _text(page, (43, 29, 446, 67), TITLE, 21, navy)
            _text(page, (491, 40, 572, 65), display_date, 10, slate)
            page.draw_line((43, 72), (552, 72), color=copper, width=1.1)
            _text(page, (43, 87, 552, 121),
                  "点击缩略图查看原报告节选。每页标注原文页码，便于核对图表、单位与注释。", 10.5, slate)
            if directory_count > 1:
                _text(page, (43, 796, 552, 824), f"原页目录    第 {sheet + 1} 页", 9, slate)
        for offset, (label, selected) in enumerate(entries):
            current = directory_count + offset
            sheet, slot = divmod(offset, per_sheet)
            original = f"原报告第 {selected['page']} 页"
            page = document[current]
            _text(page, (30, 20, 465, 51), f"{label}   ·   {original}", 12, navy)
            _text(page, (492, 22, 576, 49), display_date, 10, slate)
            page.draw_line((30, 47), (565, 47), color=navy, width=.65)
            image = page.insert_image(fitz.Rect(22, 55, 573, 775),
                                      filename=str(Path(root) / selected["image"]), keep_proportion=True)
            page.draw_line((30, 787), (565, 787), color=slate, width=.45)
            _text(page, (30, 798, 180, 826), "返回原页目录", 10, copper)
            _text(page, (510, 798, 582, 826), f"第 {current + 1} 页", 9, slate)
            page.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(27, 788, 140, 828), "page": sheet})
            # Reference the same JPEG in the directory to avoid a second
            # compressed copy and preserve the source edition's size bound.
            directory = document[sheet]
            count = min(per_sheet, len(entries) - sheet * per_sheet)
            columns = 1 if count == 1 else 2 if count <= 4 else 3
            pitch = 525 / columns
            row_height = 666 / columns
            x, y = 43 + (slot % columns) * pitch, 125 + (slot // columns) * row_height
            box = fitz.Rect(x, y, x + pitch - 20, y + row_height - 59)
            directory.insert_image(box, xref=image, keep_proportion=True)
            directory.draw_rect(box, color=(.8, .84, .87), width=.45)
            _text(directory, (x, box.y1 + 6, box.x1, box.y1 + 26), label, 10, navy)
            _text(directory, (x, box.y1 + 24, box.x1, box.y1 + 44), original, 9, copper)
            directory.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(x, y, box.x1, box.y1 + 44),
                                   "page": current})
        end = document.new_page(width=595, height=842)
        _text(end, (40, 80, 550, 140), TITLE, 16, navy)
        end.insert_text((40, 180), ENDING_PAGE_MARKER, fontname="helv", fontsize=16)
        document.set_metadata({"title": f"{TITLE} · {display_date}", "author": "", "subject": "degraded source-page edition"})
        temporary = output.with_name(output.name + ".tmp")
        document.subset_fonts()
        document.save(temporary, garbage=4, deflate=True)
    verify_pdf(temporary, receipt["selected_page_count"])
    os.replace(temporary, output)
    return {"status": "degraded", "source_pages": receipt["selected_page_count"], "pdf_bytes": output.stat().st_size, "pdf_sha256": digest(output)}


def _source_page_label(document):
    cover = document[0].get_text()
    return "研究原页选读" in cover or "备用来源版" in cover


def verify_pdf(path, minimum_source_pages=1):
    if not 1024 < Path(path).stat().st_size <= MAX_BYTES + 2 * 1024 * 1024:
        raise ValueError("Source edition PDF size outside bounds")
    with fitz.open(path) as document:
        if document.is_repaired or document.is_encrypted or len(document) < minimum_source_pages + 1:
            raise ValueError("Source edition PDF cannot be opened completely")
        originals = 0
        legacy = "备用来源版" in document[0].get_text()
        embedded_fonts = set()
        for page in document:
            text_fonts = [font for font in page.get_fonts() if font[4] == TEXT_FONT_NAME]
            if len(text_fonts) != 1:
                raise ValueError("Source edition portable label font is missing")
            xref = text_fonts[0][0]
            if xref not in embedded_fonts:
                if not document.extract_font(xref)[3]:
                    raise ValueError("Source edition label font is not embedded")
                embedded_fonts.add(xref)
            # Directory thumbnails do not count toward original-page coverage.
            if (legacy or "返回原页目录" in page.get_text()) and page.get_image_info():
                originals += 1
            pixmap = page.get_pixmap(matrix=fitz.Matrix(.2, .2), alpha=False)
            if not pixmap.samples:
                raise ValueError("Source edition contains an unrenderable page")
        if not _source_page_label(document):
            raise ValueError("Source edition label is missing")
        if originals < minimum_source_pages:
            raise ValueError("Source edition original images are missing")


def readable_pdf(path):
    try:
        if Path(path).stat().st_size <= 1024:
            return False
        with fitz.open(path) as document:
            if not len(document) or document.is_repaired or document.needs_pass:
                return False
            return all(page.get_pixmap(matrix=fitz.Matrix(.2, .2), alpha=False).samples for page in document)
    except (OSError, RuntimeError, ValueError):
        return False


def degraded_pdf(path):
    try:
        with fitz.open(path) as document:
            return "degraded source-page edition" in document.metadata.get("subject", "") or _source_page_label(document)
    except (OSError, RuntimeError, ValueError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "validate", "render"))
    parser.add_argument("--input-dir", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--pdf", type=Path)
    parser.add_argument("--expected-reports", type=int, required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--producer-run-id", required=True)
    parser.add_argument("--execution-sha", required=True)
    args = parser.parse_args()
    kwargs = {"date": args.date, "run_id": args.producer_run_id, "sha": args.execution_sha}
    if args.mode == "prepare":
        result = prepare(args.input_dir, args.manifest, args.source_dir, args.expected_reports, **kwargs)
    elif args.mode == "render":
        result = render(args.source_dir, args.pdf, args.expected_reports, **kwargs)
    else:
        result = validate(args.source_dir, args.expected_reports, **kwargs)
    print(json.dumps({key: result[key] for key in ("status", "report_count", "selected_page_count", "pdf_bytes", "pdf_sha256") if key in result}))


if __name__ == "__main__":
    main()
