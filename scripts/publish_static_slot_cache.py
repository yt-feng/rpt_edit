"""Read published report/blog HTML in batches without changing release identity.

Only verified public pages are eligible. The active manifest supplies every
filename, byte length and SHA-256. A pack contains no paths or instructions.
The original single-object reader handles any cache miss.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import sys
from threading import Event
from typing import Any, Callable
import zlib

from r2_transport import read_r2_bytes

# Fixed keys, overwritten in place. At most 2 slots x 2 groups x 128 x 4 MiB.
CACHE_ROOT = "_workflow-cache/public-html-v1"
MAX_PACKS = 128
MAX_COMPRESSED = 4 * 1024 * 1024
MAX_RAW = 16 * 1024 * 1024
MAX_FILE = 512 * 1024
MIN_FILES = 64
PAGE = re.compile(r"(?:(ko|ja|ar)/)?(?:reports|blog)/[A-Za-z0-9_%.-]+[.]html")


def _packs(manifest: dict, group: str):
    slot = manifest["slot"]
    if slot not in ("a", "b") or group not in ("zh", "core"):
        raise ValueError("Invalid static HTML cache selection")
    names, size, index = [], 0, 0
    for name, row in sorted(manifest["files"].items()):
        match = PAGE.fullmatch(name)
        if not match or bool(match[1]) != (group == "core"):
            continue
        if (row.get("content_type") != "text/html" or row.get("content_encoding")
                or type(row["size"]) is not int or not 0 < row["size"] <= MAX_FILE):
            continue
        if names and (len(names) >= 512 or size + row["size"] > MAX_RAW):
            yield f"{CACHE_ROOT}/{slot}/{group}/{index}", names, size
            index += 1
            if index == MAX_PACKS:
                return
            names, size = [], 0
        names.append(name)
        size += row["size"]
    if len(names) >= MIN_FILES:
        yield f"{CACHE_ROOT}/{slot}/{group}/{index}", names, size


def _identity(manifest: dict) -> bytes:
    return f"{manifest['release_id']}/{manifest['tree_sha256']}\n".encode("ascii")


def _matches(body: bytes, row: dict) -> bool:
    return len(body) == row["size"] and hashlib.sha256(body).hexdigest() == row["sha256"]


def _log(action: str, **counts: int) -> None:
    values = " ".join(f"{name}={value}" for name, value in counts.items())
    print(f"Public HTML cache {action} {values}", file=sys.stderr, flush=True)


def save_pages(client: Any, bucket: str, manifest: dict, paths: dict[str, Path]) -> None:
    if os.environ.get("NEUTRAL_VERIFIED_HTML_CACHE") != "true":
        return
    # The cache is optional. No failed pack can invalidate a verified release.
    try:
        packs = [pack for group in ("core", "zh") for pack in _packs(manifest, group)]
        prefix = _identity(manifest)
        unavailable = Event()

        def save(pack):
            if unavailable.is_set():
                return 0
            key, names, _ = pack
            encoder = zlib.compressobj(level=1)
            body = bytearray(prefix)
            for name in names:
                path = paths[name]
                if path.is_symlink() or path.stat().st_size > MAX_FILE:
                    return 0
                data = path.read_bytes()
                if not _matches(data, manifest["files"][name]):
                    return 0
                body.extend(encoder.compress(data))
            body.extend(encoder.flush())
            if len(body) > MAX_COMPRESSED:
                return 0
            try:
                client.put_object(Bucket=bucket, Key=key, Body=bytes(body),
                                  ContentType="application/octet-stream", CacheControl="private, no-store")
            except Exception:
                unavailable.set()
                raise
            return len(names)

        with ThreadPoolExecutor(max_workers=4) as pool:
            saved = sum(pool.map(save, packs))
        _log("saved", pages=saved, eligible=sum(len(p[1]) for p in packs))
    except Exception:
        _log("save_unavailable")


def restore_pages(client: Any, bucket: str, manifest: dict, group: str, paths: set[str],
                  staging: Path, write_local: Callable[[Path, str, bytes], None]) -> set[str]:
    if os.environ.get("NEUTRAL_VERIFIED_HTML_CACHE") != "true":
        return set()
    files = manifest["files"]
    try:
        packs = list(_packs(manifest, group))
        if not packs:
            return set()
        identity = _identity(manifest)
        # LIST provides current object identities for ~1,000 pages per request.
        # A missing page or a same-size overwrite must go to the original GET.
        prefix = f"edge-static/slots/{manifest['slot']}/"
        live = {}
        paginator = client.get_paginator("list_objects_v2")
        directories = {name.rsplit("/", 1)[0] + "/" for _, names, _ in packs for name in names}
        for directory in sorted(directories):
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix + directory):
                for row in page.get("Contents", []):
                    name = row["Key"].removeprefix(prefix)
                    if name in paths and row["Key"] == prefix + name and row.get("Size") == files[name]["size"]:
                        live[name] = str(row.get("ETag", "")).strip('"').lower()
        unavailable = Event()

        def restore(pack):
            if unavailable.is_set():
                return set()
            key, names, size = pack
            try:
                data = read_r2_bytes(client, bucket, key, maximum=MAX_COMPRESSED, require_content_length=True)
            except Exception as error:
                # One service failure must not trigger retries against every pack.
                code = getattr(error, "response", {}).get("Error", {}).get("Code")
                if code not in ("NoSuchKey", "NotFound", "404"):
                    unavailable.set()
                return set()
            try:
                if not data.startswith(identity):
                    return set()
                decoder = zlib.decompressobj()
                raw = decoder.decompress(data[len(identity):], size + 1)
                if len(raw) != size or not decoder.eof or decoder.unused_data:
                    return set()
            except zlib.error:
                return set()
            hit = set()
            offset = 0
            for name in names:
                row = files[name]
                body = raw[offset:offset + row["size"]]
                offset += row["size"]
                if name not in paths or not live.get(name) or not _matches(body, row):
                    continue
                # MD5 is used solely for the R2 single-part ETag comparison.
                # SHA-256 above is the independent manifest integrity check.
                if hashlib.md5(body, usedforsecurity=False).hexdigest() != live[name]:
                    continue
                write_local(staging, name, body)
                hit.add(name)
            return hit

        with ThreadPoolExecutor(max_workers=4) as pool:
            hits = set().union(*pool.map(restore, packs))
        _log("restored", pages=len(hits), direct_reads=len(paths) - len(hits))
        return hits
    except Exception:
        # Direct reads atomically replace any pages staged before an error.
        _log("restore_unavailable")
        return set()
