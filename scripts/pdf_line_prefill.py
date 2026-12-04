"""Populate private translation memos in parallel without producing a partial report."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from report_extraction_source import resolve_extraction_source


def estimate_parts(report_dir: Path) -> int:
    """Estimate inference work from distinct lines, allowing for sentence splits on long rows."""
    source = resolve_extraction_source(report_dir).path.read_text(encoding="utf-8", errors="ignore")
    lines = {line.strip() for line in source.splitlines() if re.search(r"[A-Za-z]", line)}
    units = sum(math.ceil(len(line) / 180) for line in lines)
    # A few hundred fragments can use an entire hosted worker on dense financial tables.
    return 1 if units <= 400 else min(32, math.ceil(units / 250))


def prepare_document(report_dir: Path) -> str:
    """Run on the complete original report, including all images, before shipping text to workers."""
    from build_portal_translated_reports import prepare_report_document, report_title

    source = resolve_extraction_source(report_dir).path
    with TemporaryDirectory() as temp:
        return prepare_report_document(report_dir, Path(temp), source, report_title(report_dir))[0]


def prefill(markdown: str, cache_dir: Path, part: int, parts: int, *, engine_factory=None) -> dict:
    from offline_translation import OfflineTranslator

    if not 0 <= part < parts:
        raise ValueError("Invalid translation partition")
    if os.environ.get("REPORT_REUSE_RETAINED_LINES") != "1":
        raise ValueError("Prefill requires retained line checkpoints")
    if not markdown.strip():
        raise ValueError("Empty report text")

    class PartitionTranslator(OfflineTranslator):
        def translate(self, text, target, source=None, *, markdown=True):
            # The normal Markdown parser still sees every line, including fences and raw HTML.
            # Identical line bodies share a worker. Unassigned lines never write a checkpoint.
            owner = int.from_bytes(hashlib.sha256(text.strip().encode()).digest()[:8], "big") % parts
            if owner != part:
                return text
            self.assigned = getattr(self, "assigned", 0) + 1
            if self.assigned % 50 == 0:
                print(f"Part {part + 1}/{parts} reached assigned line {self.assigned}", flush=True)
            return super().translate(text, target, source, markdown=markdown)

    translator = PartitionTranslator(cache_dir=cache_dir, engine_factory=engine_factory)
    retained = 0

    def record(_event):
        nonlocal retained
        retained += 1

    # Discard the partial text. Only the ordinary whole-report renderer can produce a
    # delivery. It revalidates each cached translation and regenerates the diagnostics.
    translator.translate_markdown(markdown, target="zh", source=None, source_fallback=record)
    return dict(translator.stats, retained=retained)


def run(plan: Path, date_dir: Path, report: int, part: int, parts: int) -> dict:
    import portal_translation_shards as shards

    frozen = shards.load_plan(plan)
    if not 1 <= report <= frozen["selected_count"]:
        raise ValueError("Report outside translation plan")
    _, directory = shards.selected_report(frozen, frozen["reports"][report - 1], date_dir)
    extraction = resolve_extraction_source(directory)
    clean = directory / "prefill_clean.md"
    receipt = directory / "prefill_clean.sha256"
    if clean.exists() or receipt.exists():
        if clean.is_symlink() or receipt.is_symlink():
            raise ValueError("Invalid prefill source")
        raw = clean.read_bytes()
        if hashlib.sha256(raw).hexdigest() != receipt.read_text(encoding="ascii").strip():
            raise ValueError("Prefill text checksum mismatch")
        markdown = raw.decode("utf-8")
    else:
        markdown = prepare_document(directory)
    cache = Path(os.environ["REPORT_TRANSLATION_CACHE_DIR"]) / extraction.cache_namespace() / "hymt"
    return prefill(markdown, cache, part, parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--date-dir", required=True, type=Path)
    parser.add_argument("--report", required=True, type=int)
    parser.add_argument("--part", required=True, type=int)
    parser.add_argument("--parts", required=True, type=int)
    args = parser.parse_args()
    print(json.dumps(run(**vars(args)), sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
