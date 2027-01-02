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
import time
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from itertools import groupby
from pathlib import Path
from urllib.parse import urlsplit

import pymupdf as fitz
import requests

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
# First pass: 6 + 6 + 12 * 3 = 48 at most. Only broaden an empty search.
MAX_TRIES = 72
# Only spend the extra budget on exact matches with plausible page counts.
MAX_MATCHED_TRIES = 144
MAX_SEARCH_BYTES = 384 * 1024 * 1024
SEARCH_SECONDS = 17 * 60  # Leave headroom in the 20-minute Actions step.
PREFERRED_PAGES = 8
PREFERRED_CHARS = 8000
RESERVE_PAGES = 4
RESERVE_CHARS = 6000
MAX_ALTERNATES = 4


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


def prose(page, blocks: list[str], seen: set[str]) -> list[str]:
    """Commit duplicate suppression only after the page itself qualifies."""
    unique = {}
    for block in blocks:
        text = " ".join(block.split())
        if LEGAL.search(text) or LEGAL_HEADING.search(text):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            key = sentence.casefold()
            if not sentence.endswith((".", "!", "?")) or key in seen or key in unique:
                continue
            words = WORD.findall(sentence)
            if (len(words) < 10 or len(ENGLISH.findall(sentence)) < 2
                    or sum(map(len, words)) < len(sentence) * .55):
                continue
            unique[key] = sentence
    sentences = list(unique.values())
    text = " ".join(sentences)
    count = len("".join(text.split()))
    if len(sentences) < 2 or count < 350 or not page_readability(text)["accepted"]:
        return []
    index = page.get_textpage(flags=fitz.TEXTFLAGS_SEARCH)
    if not any(page.search_for(" ".join(line.split()[2:9]), textpage=index) for line in sentences):
        return []
    seen.update(unique)
    return sentences


def verified_pages(doc, body: dict[int, list[str]]) -> int:
    """Require two distinct full-sentence matches on each supporting page."""
    total = 0
    for number, sentences in body.items():
        page = doc[number - 1]
        index = page.get_textpage(flags=fitz.TEXTFLAGS_SEARCH)
        matches = 0
        for sentence in sentences:
            if page.search_for(sentence, textpage=index):
                matches += 1
                if matches == 2:
                    total += 1
                    break
    return total


def inspect_pdf(raw: bytes, stats: dict | None = None, *, allow_reserve=False) -> dict | None:
    def reject(reason):
        if stats is not None:
            stats[reason] = stats.get(reason, 0) + 1
        return None

    with fitz.open(stream=raw, filetype="pdf") as doc:
        if not doc.is_pdf or doc.needs_pass or (doc.metadata or {}).get("encryption"):
            return reject("format")
        if not 12 <= len(doc) <= 36:
            return reject("length")
        seen = set()
        excluded = []
        body = {}
        for number, page in enumerate(doc, 1):
            blocks = [b[4].strip() for b in page.get_text("blocks") if b[6] == 0]
            text = "\n".join(blocks)
            if jefferies_wechat_match(text):
                return reject("excluded")
            legal = LEGAL_HEADING.search(text) or len(LEGAL.findall(text)) >= 2
            sentences = [] if legal else prose(page, blocks, seen)
            if sentences:
                body[number] = sentences
            else:
                excluded.append(number)
        chars = sum(len("".join(s.split())) for lines in body.values() for s in lines)
        good = len(body)
        info = dict(pages=len(doc), body_pages=good, body_chars=chars, excluded_pages=excluded)
        if good >= PREFERRED_PAGES and chars >= PREFERRED_CHARS:
            return info
        if not allow_reserve or good < RESERVE_PAGES or chars < RESERVE_CHARS:
            return reject("thin_pages" if good < PREFERRED_PAGES else "thin_text")
        verified = verified_pages(doc, body)
        if verified < RESERVE_PAGES:
            return reject("insufficient_matches")
        if stats is not None:
            stats["reserves"] = stats.get("reserves", 0) + 1
        return dict(info, reserve=True, verified_pages=verified)


def reserve_rank(info):
    """Rank by the less complete of the two targets, then support and recency."""
    coverage = min(info["body_pages"] / PREFERRED_PAGES, info["body_chars"] / PREFERRED_CHARS)
    return coverage, info["verified_pages"], info["source_date"], info["body_chars"]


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


def catalog_page_hints():
    """Optional ordering hints only. Never obtain a file path or permission here."""
    origin = os.environ.get("COMMENTARY_PUBLIC_ORIGIN", "").rstrip("/")
    if not origin:
        return {}
    try:
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.netloc != parsed.hostname
                or parsed.path or parsed.query or parsed.fragment):
            return {}
        data = bytearray()
        until = time.monotonic() + 25
        with requests.get(origin + "/data/catalog.json", timeout=(4, 8),
                          stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                return {}
            for block in response.iter_content(65536):
                data.extend(block)
                if len(data) > 32 * 1024 * 1024 or time.monotonic() >= until:
                    return {}
        catalog = json.loads(data)
        if not isinstance(catalog, dict) or not isinstance(catalog.get("items"), list):
            return {}
        if catalog.get("item_count") != len(catalog["items"]):
            return {}
        hints = {}
        for item in catalog["items"]:
            if not isinstance(item, dict) or item.get("available") is not True:
                continue
            rid, size, pages = item.get("id"), item.get("size_bytes"), item.get("page_count")
            if (isinstance(rid, str) and re.fullmatch("[a-f0-9]{24}", rid)
                    and type(size) is int and 0 < size <= MAX_BYTES
                    and type(pages) is int and pages > 0):
                if (rid, size) in hints:
                    return {}
                hints[rid, size] = pages
        return hints
    except (requests.RequestException, ValueError, RecursionError):
        return {}


def candidate_batches(day, token, used, retired, stats, deadline, hints=None):
    """Sample newest days first, then revisit their untried rows without re-listing."""
    salt = os.environ.get("COMMENTARY_TIEBREAKER", "")

    def priority(row):
        tie = hashlib.sha256((salt + row[1]).encode()).hexdigest() if salt else row[1]
        return -row[0], tie

    seen = set(used)
    deferred = []
    unlikely = []
    hints = hints or {}
    folders = dated_folders(list_folder(token, DEFAULT_DROPBOX_ROOT))
    # A date may have both YYMMDD and YYYYMMDD folders. Share its quota.
    for source_date, group in groupby(folders, key=lambda row: row[0]):
        if not 0 <= (day - source_date).days < 14:
            continue
        rows = []
        for _, folder in group:
            if time.monotonic() >= deadline:
                stats["time_limit"] = 1
                return
            path = folder.get("path_lower") or folder["path_display"]
            rows.extend(candidates(list_folder(token, path, recursive=True), seen, retired))
        matched, unknown, tail = [], [], []
        for row in sorted(rows, key=priority):
            if row[1] in seen:
                continue
            seen.add(row[1])
            count = hints.get((report_id_for_content_hash(row[1]), row[2]["size"]))
            if count is None:
                unknown.append((*row, False))
            elif 12 <= count <= 36:
                matched.append((*row, True))
            else:
                tail.append((*row, False))
        if tail:
            unlikely.append((source_date, tail[:12]))
        ordered = matched + unknown
        if not ordered:
            continue
        stats["days"] = stats.get("days", 0) + 1
        limit = 6 if stats["days"] <= 2 else 3
        yield source_date, ordered[:limit], False
        if len(ordered) > limit:
            extra = ordered[limit:limit + MAX_MATCHED_TRIES]
            deferred.append((source_date, [r for i, r in enumerate(extra) if i < 12 or r[4]]))
    for source_date, rows in deferred:
        yield source_date, rows, True
    # A stale hint does not categorically disqualify a source.
    for source_date, rows in unlikely:
        yield source_date, rows, True


def select(day: date, used: set[str], stats: dict, *, alternates=None) -> tuple[dict, bytes] | None:
    deadline = time.monotonic() + SEARCH_SECONDS
    retired = retirement_floor()
    hints = catalog_page_hints()
    token = dropbox_access_token()
    transfer = 0
    pool = []

    def finish(preferred=None):
        if preferred is None and pool:
            preferred = pool.pop(0)
        if alternates is not None:
            alternates[:] = pool[:MAX_ALTERNATES]
        return preferred

    for source_date, ordered, revisit in candidate_batches(day, token, used, retired, stats, deadline, hints):
        fallback = None
        for _, digest, entry, institution, matched in ordered:
            if stats["checked"] >= MAX_MATCHED_TRIES or (not hints and stats["checked"] >= MAX_TRIES):
                stats["attempt_limit"] = 1
                return finish(fallback)
            if stats["checked"] >= MAX_TRIES and not matched:
                stats["attempt_limit"] = 1
                continue
            if transfer + entry["size"] > MAX_SEARCH_BYTES:
                stats["size_limit"] = 1
                continue
            if time.monotonic() >= deadline:
                stats["time_limit"] = 1
                return finish(fallback)
            stats["checked"] += 1
            transfer += entry["size"]
            if matched:
                stats["matched"] = stats.get("matched", 0) + 1
            if revisit:
                stats["revisited"] = stats.get("revisited", 0) + 1
            try:
                raw = download(token, entry)
                info = inspect_pdf(raw, stats, allow_reserve=True)
            except Exception:
                stats["unreadable"] += 1
                continue
            if not info:
                continue
            info.update(content_hash=digest, source_date=source_date.isoformat(),
                        title=entry["name"][:-4], institution=institution)
            # Keep only the strongest distinct candidates from the same search.
            if info.get("reserve"):
                pool.append((info, raw))
                pool.sort(key=lambda item: reserve_rank(item[0]), reverse=True)
                del pool[MAX_ALTERNATES + 1:]
                continue
            if info["pages"] <= 28:
                return finish((info, raw))
            if fallback is None:
                fallback = info, raw
        if fallback:
            return finish(fallback)
    return finish()


def stage_input(folder: Path, info: dict, raw: bytes) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.pdf").write_bytes(raw)
    (folder / "selected.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def diagnostics(stats):
    # Only numeric counters with known names may enter public runner logs.
    keys = ("checked", "unreadable", "days", "revisited", "format", "length",
            "excluded", "thin_pages", "thin_text", "insufficient_matches", "reserves",
            "time_limit", "attempt_limit", "matched", "size_limit")
    return " ".join(f"{key}={stats[key]}" for key in keys)


def main(argv=None) -> int:
    stats = Counter()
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
            alternates = []
            selected = select(args.day, used, stats, alternates=alternates)
            stage = "eligibility"
            if selected is None:
                raise ValueError("No eligible source")
            info, raw = selected
            stage = "output"
            # Local to this runner. Only the declared slots can be consumed.
            for index, (other, payload) in enumerate(alternates, 1):
                stage_input(args.output_dir / "alternates" / str(index), other, payload)
            stage_input(args.output_dir, dict(info, alternate_count=len(alternates)), raw)
    except (Exception, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code == 0:
            return 0
        print(f"Selection failed ({stage}). {diagnostics(stats)}", file=sys.stderr)
        return 1
    tier = f"reserve=1 verified_pages={info['verified_pages']}" if info.get("reserve") else "reserve=0"
    print(f"Selected 1 PDF. {diagnostics(stats)} pages={info['pages']} "
          f"body_pages={info['body_pages']} body_chars={info['body_chars']} {tier} "
          f"alternates={len(alternates)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
