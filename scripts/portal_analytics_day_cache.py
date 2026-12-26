"""Reuse a closed Beijing day's input without changing any cross-day calculation.

The only persistent copy is inside the same private R2 bucket as the sources.
No cache path or raw content enters a report, runner file, or workflow artifact.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterator

from portal_analytics_records import read_analytics_records, read_bounded_object

BJT = timezone(timedelta(hours=8))
SOURCES = ("_analytics/events", "_analytics_backup/events")
CACHE_ROOT = "_analytics/private-day-cache/v1"
CHUNK_BYTES = 4 * 1024 * 1024
MAX_INDEX_BYTES = 2 * 1024 * 1024
READ_BATCH = 1000
Progress = Callable[[dict[str, Any]], None]


def list_entries(client: Any, bucket: str, prefix: str) -> Iterator[dict[str, Any]]:
    seen: set[str] = set()
    token = ""
    while True:
        if token in seen or len(seen) >= 10000:
            raise RuntimeError("R2 listing did not advance within its page bound")
        seen.add(token)
        kwargs = {"ContinuationToken": token} if token else {}
        page = client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1000, **kwargs)
        for entry in page.get("Contents", []):
            if not entry.get("Key") or not entry["Key"].startswith(prefix):
                raise RuntimeError("Invalid R2 listing")
            yield entry
        if not page.get("IsTruncated"):
            return
        token = str(page.get("NextContinuationToken") or "").strip()
        if not token:
            raise RuntimeError("R2 listing was truncated without a continuation token")


def _inventory(client: Any, bucket: str, day: str) -> tuple[list[list[str]], str]:
    """Hash both mirrors, including backup-only additions and same-size replacements."""
    keys: dict[str, list[str]] = {}
    digest = hashlib.sha256()
    complete = True
    for root in SOURCES:
        prefix = f"{root}/{day}/"
        for item in list_entries(client, bucket, prefix):
            key = item["Key"]
            suffix = key[len(prefix):]
            if not suffix:
                continue
            keys.setdefault(suffix, []).append(key)
            size, etag = item.get("Size"), item.get("ETag")
            if type(size) is not int or size <= 0 or not etag:
                complete = False
            digest.update(json.dumps([key, size, etag], separators=(",", ":")).encode() + b"\n")
    return list(keys.values()), digest.hexdigest() if complete and keys else ""


def _restore(client: Any, bucket: str, base: str, source: str, objects: int) -> list[dict] | None:
    try:
        index = json.loads(read_bounded_object(client, bucket, base + "index.json", MAX_INDEX_BYTES))
        if (index["source"] != source or index["objects"] != objects
                or not 0 < len(index["parts"]) <= objects or index["events"] < objects):
            return None
        rows = []
        for number, part in enumerate(index["parts"]):
            packed = read_bounded_object(client, bucket, f"{base}{number:05}.json.gz", CHUNK_BYTES + 65536)
            if hashlib.sha256(packed).hexdigest() != part["sha256"]:
                return None
            with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
                raw = stream.read(CHUNK_BYTES + 1)
            if len(raw) > CHUNK_BYTES:
                return None
            chunk = json.loads(raw)
            if (not isinstance(chunk, list) or len(chunk) != part["events"]
                    or not all(isinstance(row, dict) and row.get("type") for row in chunk)):
                return None
            rows.extend(chunk)
        return rows if len(rows) == index["events"] else None
    except Exception:  # The source mirrors are authoritative even during a concurrent refresh.
        return None


def _store(client: Any, bucket: str, base: str, source: str, objects: int, rows: list[dict]) -> None:
    def put(name: str, body: bytes, content_type: str) -> None:
        client.put_object(Bucket=bucket, Key=base + name, Body=body,
                          ContentType=content_type, CacheControl="private, no-store")

    parts = []

    def flush(block: list[bytes]) -> None:
        packed = gzip.compress(b"[" + b",".join(block) + b"]", compresslevel=1, mtime=0)
        put(f"{len(parts):05}.json.gz", packed, "application/gzip")
        parts.append({"sha256": hashlib.sha256(packed).hexdigest(), "events": len(block)})

    block: list[bytes] = []
    size = 2
    for row in rows:
        raw = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
        if len(raw) + 2 > CHUNK_BYTES:
            raise ValueError("Oversize event")
        if block and size + len(raw) + 1 > CHUNK_BYTES:
            flush(block)
            block, size = [], 2
        block.append(raw)
        size += len(raw) + 1
    if block:
        flush(block)
    # Fixed day-local names bound storage. A partial replacement cannot pass all
    # checksums against the previous index. Commit only after every part succeeds.
    index = json.dumps({"source": source, "objects": objects, "events": len(rows), "parts": parts}).encode()
    if len(index) > MAX_INDEX_BYTES:
        raise ValueError("Oversize private day index")
    put("index.json", index, "application/json")


def load_day(client: Any, bucket: str, day: date, *, progress: Progress | None = None) -> list[dict]:
    when = day.isoformat()
    base = f"{CACHE_ROOT}/{when}/"
    cacheable = os.environ.get("PORTAL_ANALYTICS_DAY_CACHE") == "1" and day < datetime.now(BJT).date()

    def notify(phase: str, **counts: int) -> None:
        if progress:
            progress({"date": when, "phase": phase, **counts})

    def inventory() -> tuple[list[list[str]], str]:
        try:
            return _inventory(client, bucket, when)
        except Exception:
            raise RuntimeError(f"Analytics listing failed for {when}. No complete report generated") from None

    keys, source = inventory()
    for attempt in range(2):
        notify("listed", objects=len(keys))
        if source and cacheable:
            cached = _restore(client, bucket, base, source, len(keys))
            if cached is not None:
                notify("cache_hit", read=len(cached))
                return cached
        rows: list[dict] = []
        with ThreadPoolExecutor(max_workers=24) as pool:
            for offset in range(0, len(keys), READ_BATCH):
                batch = keys[offset:offset + READ_BATCH]
                for records in pool.map(lambda mirrors: read_analytics_records(client, bucket, mirrors), batch):
                    if records is None:
                        raise RuntimeError(f"Analytics object read failed for {when}. No complete report generated")
                    rows.extend(records)
                notify("reading", read=len(rows), objects=len(keys))
        if not source or not cacheable:
            return rows
        # Cold reads may take minutes. Do not persist a mix of two revisions.
        updated_keys, updated = inventory()
        if updated != source:
            if attempt:
                raise RuntimeError(f"Analytics source changed repeatedly for {when}")
            keys, source = updated_keys, updated
            continue
        try:
            _store(client, bucket, base, source, len(keys), rows)
        except Exception:
            notify("cache_write_skipped")
        else:
            notify("cache_saved", read=len(rows))
        return rows
    raise AssertionError("Unreachable")
