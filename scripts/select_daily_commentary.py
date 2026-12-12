#!/usr/bin/env python3
"""Choose one recent, text-searchable research PDF for private video production."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path

import pymupdf as fitz

from build_bank_report_catalog import detect_bank, dropbox_access_token, dropbox_post_with_retry, list_folder
from download_dropbox_latest_pdfs import DROPBOX_CONTENT, dated_folders
from extract_native_market_sources import page_readability
from portal_report_visibility import member_only_report, retirement_floor
from restore_deleted_catalog_pdfs import DEFAULT_DROPBOX_ROOT, report_id_for_content_hash
from wechat_jefferies import jefferies_wechat_match

HASH = re.compile(r"[0-9a-f]{64}")
FEATURE = re.compile(
    r"\b(?:deep dive|outlook|primer|initiat\w+|in depth|thematic|strategy|industry|"
    r"long term|structural|framework|sector|landscape|white paper|investor guide)\b", re.I)
LEGAL_HEADING = re.compile(
    r"^(?:appendix\s*\d*[:.\- ]*)?(?:(?:important|other|additional|regulatory|general|"
    r"legal|company.specific|global|research|analyst|required)\s+)*(?:disclosures?|"
    r"disclaimers?|analyst certifications?|certification of analysts?|ratings? definitions?|"
    r"distribution of ratings?|analyst compensation)\b", re.I | re.M)
LEGAL = re.compile(
    r"\b(?:all rights reserved|investment banking services|conflicts? of interest|"
    r"analyst certification|important disclosures|for informational purposes|"
    r"does not constitute|hereby certif\w+|investment advice|redistribut\w+|"
    r"past performance|financial conduct authority|this (?:research )?report (?:is|was) "
    r"(?:prepared|distributed|published)|not an offer|member (?:sipc|finra))\b", re.I)
ENGLISH = re.compile(
    r"\b(?:the|and|are|was|is|will|can|has|have|that|this|for|from|with|would|"
    r"could|should|our|we|their|to|of|in|by|as|on|while|than|which)\b", re.I)
WORD = re.compile(r"[a-zA-Z]{2,}")
MAX_BYTES = 32 * 1024 * 1024
MAX_TRIES = 48


def previous_hashes(path: Path | None) -> set[str]:
    if path is None or not path.exists():
        return set()
    history = json.loads(path.read_bytes())
    if not isinstance(history, dict) or any(
        date.fromisoformat(key).isoformat() != key or not isinstance(value, str)
        or not HASH.fullmatch(value) for key, value in history.items()
    ):
        raise ValueError("Invalid history")
    return set(history.values())


def download(token: str, entry: dict) -> bytes:
    """Verify Dropbox's 4 MiB block digest even if the path changed after listing."""
    path = entry.get("path_lower") or entry["path_display"]
    with dropbox_post_with_retry(
        "PDF", f"{DROPBOX_CONTENT}/files/download", timeout=90,
        headers={"Authorization": f"Bearer {token}", "Dropbox-API-Arg": json.dumps({"path": path})},
    ) as response:
        raw = response.content
    if len(raw) != entry["size"]:
        raise ValueError("Size changed")
    digest = hashlib.sha256()
    block = 4 * 1024 * 1024
    for start in range(0, len(raw), block):
        digest.update(hashlib.sha256(raw[start:start + block]).digest())
    if digest.hexdigest() != entry["content_hash"]:
        raise ValueError("Content changed")
    return raw


def prose(page, blocks: list[str], seen: set[str]) -> int:
    """Count complete, distinct English prose, with a searchable anchor on every page."""
    sentences = []
    for block in blocks:
        text = " ".join(block.split())
        if LEGAL.search(text) or LEGAL_HEADING.search(text):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            if not sentence.endswith((".", "!", "?")) or sentence in seen:
                continue
            words = WORD.findall(sentence)
            if (len(words) < 10 or len(ENGLISH.findall(sentence)) < 2
                    or sum(map(len, words)) < len(sentence) * .55):
                continue
            sentences.append(sentence)
            seen.add(sentence)
    text = " ".join(sentences)
    count = len("".join(text.split()))
    if len(sentences) < 2 or count < 350 or not page_readability(text)["accepted"]:
        return 0
    if not any(page.search_for(" ".join(line.split()[2:9])) for line in sentences[:5]):
        return 0
    return count


def inspect_pdf(raw: bytes) -> dict | None:
    with fitz.open(stream=raw, filetype="pdf") as doc:
        if (not doc.is_pdf or doc.needs_pass or (doc.metadata or {}).get("encryption")
                or not 12 <= len(doc) <= 36):
            return None
        seen = set()
        excluded = []
        chars = 0
        for number, page in enumerate(doc, 1):
            blocks = [b[4].strip() for b in page.get_text("blocks") if b[6] == 0]
            text = "\n".join(blocks)
            if jefferies_wechat_match(text):
                return None
            legal = LEGAL_HEADING.search(text) or len(LEGAL.findall(text)) >= 2
            count = 0 if legal else prose(page, blocks, seen)
            if not count:
                excluded.append(number)
            chars += count
        good = len(doc) - len(excluded)
        if good < 8 or chars < 8000:
            return None
        return dict(pages=len(doc), body_pages=good, body_chars=chars, excluded_pages=excluded)


def candidates(entries: list[dict], used: set[str], retired: set[str]):
    for entry in entries:
        name = entry.get("name", "")
        digest = entry.get("content_hash", "")
        if (entry.get(".tag") != "file" or not name.lower().endswith(".pdf")
                or not HASH.fullmatch(digest) or digest in used
                or not 0 < entry.get("size", 0) <= MAX_BYTES
                or report_id_for_content_hash(digest) in retired):
            continue
        source = entry.get("path_display") or entry.get("path_lower") or name
        code, institution = detect_bank(source)
        if (code == "Other_IB" or not re.search(r"[\u4e00-\u9fff]", institution)
                or member_only_report({"filename": name, "bank_code": code})
                or jefferies_wechat_match(name, source)):
            continue
        feature = bool(FEATURE.search(re.sub(r"[-_]+", " ", name)))
        # Many very large files are brief image-heavy updates. Actual page and
        # character counts always decide eligibility after this cheap ordering.
        weight = 2 * feature + (1_000_000 <= entry["size"] <= 4_000_000)
        yield weight, digest, entry, institution


def select(day: date, used: set[str], stats: dict) -> tuple[dict, bytes] | None:
    retired = retirement_floor()
    token = dropbox_access_token()
    for source_date, folder in dated_folders(list_folder(token, DEFAULT_DROPBOX_ROOT)):
        if not 0 <= (day - source_date).days < 14:
            continue
        path = folder.get("path_lower") or folder["path_display"]
        entries = list_folder(token, path, recursive=True)
        # Recovery schedules can try a different source of equal priority if
        # one report repeatedly fails editorial review. Never relax eligibility.
        salt = os.environ.get("COMMENTARY_TIEBREAKER", "")
        def priority(row):
            tie = hashlib.sha256((salt + row[1]).encode()).hexdigest() if salt else row[1]
            return -row[0], tie
        ordered = sorted(candidates(entries, used, retired), key=priority)
        fallback = None
        attempts = 0
        for _, digest, entry, institution in ordered:
            if digest in used:
                continue
            if attempts >= 12 or stats["checked"] >= MAX_TRIES:
                break
            attempts += 1
            stats["checked"] += 1
            used.add(digest)
            try:
                raw = download(token, entry)
                info = inspect_pdf(raw)
            except Exception:
                stats["unreadable"] += 1
                continue
            if not info:
                continue
            info.update(content_hash=digest, source_date=source_date.isoformat(),
                        title=entry["name"][:-4], institution=institution)
            if info["pages"] <= 28:
                return info, raw
            if fallback is None:
                fallback = info, raw
        if fallback or stats["checked"] >= MAX_TRIES:
            return fallback
    return None


def main(argv=None) -> int:
    stats = {"checked": 0, "unreadable": 0}
    # Existing API helpers may print source paths on retry. Neither those logs
    # nor untrusted exception strings should reach a public Actions console.
    stage = "arguments"
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--day", required=True, type=date.fromisoformat)
        parser.add_argument("--output-dir", required=True, type=Path)
        parser.add_argument("--history", type=Path)
        with redirect_stderr(io.StringIO()):
            args = parser.parse_args(argv)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            fitz.TOOLS.mupdf_display_errors(False)
            fitz.TOOLS.mupdf_display_warnings(False)
            stage = "history"
            used = previous_hashes(args.history)
            stage = "source"
            selected = select(args.day, used, stats)
            stage = "eligibility"
            if selected is None:
                raise ValueError("No eligible source")
            info, raw = selected
            stage = "output"
            args.output_dir.mkdir(parents=True, exist_ok=True)
            (args.output_dir / "report.pdf").write_bytes(raw)
            (args.output_dir / "selected.json").write_text(
                json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (Exception, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code == 0:
            return 0
        print(f"Selection failed ({stage}). checked={stats['checked']} unreadable={stats['unreadable']}",
              file=sys.stderr)
        return 1
    print(f"Selected 1 PDF. checked={stats['checked']} pages={info['pages']} "
          f"body_pages={info['body_pages']} body_chars={info['body_chars']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
