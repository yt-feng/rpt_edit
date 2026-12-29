"""Keep generated institution and consulting translation PDFs in private R2 after handoff cleanup."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from private_workflow_handoff import upload_directory
from sensitive_content_guard import is_nomura_fixing_translation
from wechat_jefferies import SKIP_REASON as JEFFERIES_SKIP_REASON


def retain_pdfs(source: Path, run_id: str, attempt: str) -> str:
    from kc_commentary import KC_COMMENTARY_START
    scope, folder = source.parent.name, source.name
    if scope not in {"consulting", "institutions"} or not re.fullmatch(r"[0-9]{6}", folder):
        raise ValueError("Unknown translation publication folder")
    edition = datetime.strptime(folder, "%y%m%d").date()
    if edition < KC_COMMENTARY_START or not all(re.fullmatch(r"[1-9][0-9]*", value) for value in (run_id, attempt)):
        raise ValueError("Invalid translation archive edition or run")
    summary = json.loads((source / "translation_summary.json").read_bytes())
    rows = summary["reports"]
    if not rows or summary["date_folder"] != folder or summary["successful_count"] != len(rows):
        raise ValueError("Translation summary does not identify the completed PDFs")
    key = f"_private-report-translations/{scope}/{folder}/{run_id}/attempt-{attempt}/translated.tar.gz"
    with tempfile.TemporaryDirectory(prefix="retained-translation-pdfs-") as temp:
        stage = Path(temp)
        entries = []
        for row in rows:
            index = row["global_index"]
            if type(index) is not int or index < 1:
                raise ValueError("Invalid completed PDF report number")
            report = Path(row["output_dir"])
            if report.parent.resolve() != source.resolve() or report.is_symlink():
                raise ValueError("Completed PDF report is outside its edition")
            status = json.loads((report / "translation_status.json").read_bytes())
            name = f"portal_translated_report_{index:02d}.pdf"
            pdf = report / name
            fields = ("global_index", "title", "source_title", "pdf", "translated_pdf_sha256")
            if status.get("wechat_skip_reason") == JEFFERIES_SKIP_REASON or is_nomura_fixing_translation(status):
                fields += ("wechat_skip_reason", "translated_markdown_sha256")
                markdown = report / "translated.md"
                if (markdown.is_symlink() or not markdown.is_file() or (report / "wechat_article.md").exists()
                        or hashlib.sha256(markdown.read_bytes()).hexdigest() != status["translated_markdown_sha256"]):
                    raise ValueError("Completed PDF translation differs from the excluded report")
                markdown_digest = status["translated_markdown_sha256"]
            else:
                fields += ("wechat_edition_files",)
                markdown_digest = status["wechat_edition_files"]["translated.md"]
            if (status["pdf"] != name or any(status[field] != row[field] for field in fields)
                    or not status["title"] or not status["source_title"] or pdf.is_symlink()):
                raise ValueError("Completed PDF identity differs from translation summary")
            target = stage / f"{index:02d}"
            target.mkdir()  # Duplicate report numbers cannot overwrite an accepted item.
            copy = target / name
            shutil.copyfile(pdf, copy)
            with copy.open("rb") as translated_pdf:
                digest = hashlib.file_digest(translated_pdf, "sha256").hexdigest()
            if digest != status["translated_pdf_sha256"]:
                raise ValueError("Completed PDF differs from translated renderer output")
            entry = {"title": status["title"], "source_title": status["source_title"],
                     "pdf": copy.relative_to(stage).as_posix(), "sha256": digest,
                     "translated_markdown_sha256": markdown_digest}
            entries.append(entry)
            (target / "translation_status.json").write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        catalog = {"edition_date": edition.isoformat(), "scope": scope, "run_id": run_id,
                   "run_attempt": attempt, "reports": entries}
        (stage / "index.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
        upload_directory(stage, key, include_translated_pdfs=True)
    return key


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    args = parser.parse_args()
    key = retain_pdfs(args.source, os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"])
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            output.write("Translated documents and their index were archived privately.\n")
