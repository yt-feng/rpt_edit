#!/usr/bin/env python3
"""Incrementally publish a complete static site into an inactive R2 slot.

The active edge Worker reads one of two complete namespaces.  A refresh updates
only changed objects in the other namespace, verifies the resulting tree, then
the workflow deploys a Worker version that points at the prepared slot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Iterable

from check_public_brand import check_public_brand
from r2_transport import (
    install_r2_retry_handler, native_retry_handler_installed, read_r2_bytes,
    request_retry_count, transient_request_error,
)


SCHEMA_VERSION = 1
RUNTIME_SCHEMA_VERSION = 1
RELEASE_PATTERN = re.compile(r"^[0-9a-f]{32}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SLOTS = ("a", "b")
SLOT_ROOT = "edge-static/slots"
MANIFEST_ROOT = "edge-static/slot-manifests"
INCOMPLETE_ROOT = "edge-static/slot-incomplete"
RUNTIME_ROOT = "edge-static/runtime-data"
RUNTIME_RELEASE_ROOT = f"{RUNTIME_ROOT}/releases"
MEMBER_CONTACT_CARD_KEY = "_private-assets/v1/member-contact-card.jpg"
MEMBER_CONTACT_CARD_CACHE_CONTROL = "private, no-store"
MEMBER_CONTACT_CARD_MIN_BYTES = 4096
MEMBER_CONTACT_CARD_MAX_BYTES = 1024 * 1024
UPLOAD_RETRY_DELAYS_SECONDS = (5.0, 10.0, 20.0)
HEAD_RETRY_DELAYS_SECONDS = (2.0, 4.0, 8.0, 16.0, 30.0)
DEFAULT_HEAD_WORKERS = 4
MAX_HEAD_WORKERS = 8
RETRYABLE_UPLOAD_ERROR_CODES = frozenset(
    {
        "internalerror",
        "requesttimeout",
        "requesttimeoutexception",
        "serviceunavailable",
        "slowdown",
    }
)
RETRYABLE_HEAD_ERROR_CODES = RETRYABLE_UPLOAD_ERROR_CODES | frozenset(
    {
        "408", "429", "500", "502", "503", "504",
        "throttling", "throttlingexception", "toomanyrequests",
        "toomanyrequestsexception", "requestlimitexceeded",
    }
)
LEGACY_PUBLIC_CONTACT_CARD_KEYS = tuple(
    f"{SLOT_ROOT}/{slot}/assets/contact-card.jpg" for slot in SLOTS
)

DEFAULT_RUNTIME_PATHS = (
    "data/catalog.json",
    "data/search_index.json",
    "data/password_rules.json",
)

DEFAULT_REQUIRED_PATHS = (
    "reports/institutions/bernstein/index.html",
    "b7c3e9a41d8f52e604a71bc93f2d6e80.txt",
    "data/catalog_recommendations.json",
)


class _PublishProgress:
    """Emit bounded, flushed phase progress without logging individual objects."""

    def __init__(self, phase: str, **details: Any) -> None:
        self.phase = phase
        self.details = details
        self.started_at = time.monotonic()
        self.last_logged_at = self.started_at
        self.last_logged_count = 0
        self._emit("started", now=self.started_at)

    def _emit(self, state: str, *, now: float | None = None, **details: Any) -> None:
        current = time.monotonic() if now is None else now
        values = {**self.details, **details}
        print(
            f"Static publish phase={self.phase} state={state} "
            f"elapsed_seconds={current - self.started_at:.1f}"
            + "".join(f" {key}={value}" for key, value in values.items()),
            file=sys.stderr,
            flush=True,
        )

    def update(self, completed: int, **details: Any) -> None:
        now = time.monotonic()
        if completed - self.last_logged_count >= 1000 or now - self.last_logged_at >= 30:
            self._emit("progress", now=now, completed=completed, **details)
            self.last_logged_at = now
            self.last_logged_count = completed

    def finish(self, **details: Any) -> None:
        self._emit("completed", **details)


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment value is missing: {name}")
    return value


def validate_release(value: str) -> str:
    release = str(value or "").strip().lower()
    if not RELEASE_PATTERN.fullmatch(release):
        raise ValueError("Release id must contain exactly 32 lowercase hex characters")
    return release


def validate_slot(value: str, *, allow_empty: bool = False) -> str:
    slot = str(value or "").strip().lower()
    if allow_empty and not slot:
        return ""
    if slot not in SLOTS:
        raise ValueError("Static slot must be a or b")
    return slot


def target_slot(active_slot: str) -> str:
    active = validate_slot(active_slot, allow_empty=True)
    return "b" if active == "a" else "a"


def safe_relative_path(value: str) -> str:
    relative = str(value or "")
    if (
        not relative
        or relative.startswith("/")
        or "\\" in relative
        or "\0" in relative
        or any(part in {"", ".", ".."} for part in relative.split("/"))
    ):
        raise ValueError("Static inventory contains an unsafe relative path")
    return relative


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cache_control_for(path: Path) -> str:
    if path.suffix.lower() in {".html", ".json", ".xml", ".txt"}:
        return "public, max-age=0, must-revalidate"
    return "public, max-age=3600"


def describe_file(path: Path) -> dict[str, Any]:
    content_type, content_encoding = mimetypes.guess_type(path.name)
    descriptor: dict[str, Any] = {
        "sha256": sha256_file(path),
        "size": path.stat().st_size,
        "content_type": content_type or "application/octet-stream",
        "cache_control": cache_control_for(path),
    }
    if content_encoding:
        descriptor["content_encoding"] = content_encoding
    return descriptor


def describe_member_contact_card(path: Path) -> dict[str, Any]:
    from PIL import Image

    card = Path(path)
    if card.is_symlink() or not card.is_file():
        raise ValueError("Member contact card must be a real JPEG file")
    size = card.stat().st_size
    if not MEMBER_CONTACT_CARD_MIN_BYTES <= size <= MEMBER_CONTACT_CARD_MAX_BYTES:
        raise ValueError("Member contact card size is outside the allowed range")
    with card.open("rb") as handle:
        if handle.read(3) != b"\xff\xd8\xff":
            raise ValueError("Member contact card is not a JPEG")
        handle.seek(-2, os.SEEK_END)
        if handle.read(2) != b"\xff\xd9":
            raise ValueError("Member contact card is not a complete JPEG")
    try:
        with Image.open(card) as image:
            if image.format != "JPEG":
                raise ValueError("Member contact card is not a JPEG")
            dimensions = image.size
            image.verify()
    except (OSError, SyntaxError) as error:
        raise ValueError("Member contact card is not a valid JPEG") from error
    if not all(256 <= int(value) <= 2048 for value in dimensions):
        raise ValueError("Member contact card dimensions are outside the allowed range")
    return {
        "sha256": sha256_file(card),
        "size": size,
        "content_type": "image/jpeg",
        "cache_control": MEMBER_CONTACT_CARD_CACHE_CONTROL,
    }


def member_contact_card_matches(metadata: dict[str, Any], descriptor: dict[str, Any]) -> bool:
    custom = metadata.get("Metadata") or {}
    return (
        int(metadata.get("ContentLength", -1)) == int(descriptor["size"])
        and str(custom.get("sha256") or "") == descriptor["sha256"]
        and str(metadata.get("ContentType") or "").lower() == descriptor["content_type"]
        and str(metadata.get("CacheControl") or "").lower() == descriptor["cache_control"]
    )


def upload_error_code(error: BaseException) -> str:
    """Return a structured S3 error code, including through boto3 wrappers."""
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        response = getattr(current, "response", None)
        if isinstance(response, dict):
            details = response.get("Error") or {}
            if isinstance(details, dict):
                code = str(details.get("Code") or "").strip().lower()
                if code:
                    return code
        for nested in (current.__cause__, current.__context__):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return ""


def upload_file_with_retry(
    client: Any,
    filename: str,
    bucket: str,
    key: str,
    *,
    retry_sleep: Callable[[float], None] | None = None,
    **kwargs: Any,
) -> None:
    """Use the native budget; fallback only with explicit zero-retry authority."""
    sleeper = retry_sleep or time.sleep
    total_attempts = len(UPLOAD_RETRY_DELAYS_SECONDS) + 1
    for attempt in range(1, total_attempts + 1):
        try:
            client.upload_file(filename, bucket, key, **kwargs)
            return
        except Exception as error:
            code = upload_error_code(error)
            if (native_retry_handler_installed(client) or request_retry_count(error) != 0
                or code not in RETRYABLE_UPLOAD_ERROR_CODES or attempt >= total_attempts):
                raise
            delay = UPLOAD_RETRY_DELAYS_SECONDS[attempt - 1]
            print(
                f"Retryable R2 upload error {code} for {key} on attempt "
                f"{attempt}/{total_attempts}; retrying in {delay:g}s.",
                file=sys.stderr,
            )
            sleeper(delay)
    raise RuntimeError("R2 upload retry loop ended unexpectedly")


def head_object_with_retry(
    client: Any,
    bucket: str,
    key: str,
    *,
    retry_sleep: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Never restart a configured SDK retry chain or accept a failed HEAD."""
    sleeper = retry_sleep or time.sleep
    total_attempts = len(HEAD_RETRY_DELAYS_SECONDS) + 1
    for attempt in range(1, total_attempts + 1):
        try:
            return client.head_object(Bucket=bucket, Key=key)
        except Exception as error:
            code = upload_error_code(error)
            response = getattr(error, "response", None)
            metadata = response.get("ResponseMetadata") if isinstance(response, dict) else None
            status = str(metadata.get("HTTPStatusCode") or "") if isinstance(metadata, dict) else ""
            if (native_retry_handler_installed(client) or request_retry_count(error) != 0
                or not transient_request_error(error) or attempt >= total_attempts):
                raise
            delay = HEAD_RETRY_DELAYS_SECONDS[attempt - 1]
            print(
                f"Retryable R2 HEAD error {code or status} on attempt "
                f"{attempt}/{total_attempts}; retrying in {delay:g}s.",
                file=sys.stderr,
                flush=True,
            )
            sleeper(delay)
    raise RuntimeError("R2 HEAD retry loop ended unexpectedly")


def upload_member_contact_card(
    client: Any,
    bucket: str,
    path: Path,
    expected: dict[str, Any],
    *,
    transfer_config: Any = None,
) -> dict[str, Any]:
    descriptor = describe_member_contact_card(path)
    if descriptor != expected:
        raise RuntimeError("Member contact card changed during static publication")
    kwargs: dict[str, Any] = {
        "ExtraArgs": {
            "ContentType": descriptor["content_type"],
            "CacheControl": descriptor["cache_control"],
            "Metadata": {"sha256": descriptor["sha256"]},
        }
    }
    if transfer_config is not None:
        kwargs["Config"] = transfer_config
    upload_file_with_retry(client, str(path), bucket, MEMBER_CONTACT_CARD_KEY, **kwargs)
    verified = head_object_with_retry(client, bucket, MEMBER_CONTACT_CARD_KEY)
    if not member_contact_card_matches(verified, descriptor):
        raise RuntimeError("Member contact card verification failed")
    return descriptor


def delete_legacy_public_contact_cards(client: Any, bucket: str) -> int:
    """Remove the exact legacy public QR object from both static slots."""
    delete_keys(client, bucket, LEGACY_PUBLIC_CONTACT_CARD_KEYS)
    for key in LEGACY_PUBLIC_CONTACT_CARD_KEYS:
        try:
            head_object_with_retry(client, bucket, key)
        except Exception as error:  # botocore is optional during local unit tests.
            response_code = str(
                getattr(error, "response", {}).get("Error", {}).get("Code", "")
            ).lower()
            if response_code in {"404", "nosuchkey", "notfound"} or isinstance(error, KeyError):
                continue
            raise
        raise RuntimeError("Legacy public contact card cleanup was incomplete")
    return len(LEGACY_PUBLIC_CONTACT_CARD_KEYS)


def build_inventory(root: Path) -> tuple[dict[str, Path], dict[str, dict[str, Any]], str, int]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Static site root must be a real directory")
    paths: dict[str, Path] = {}
    entries: dict[str, dict[str, Any]] = {}
    tree_digest = hashlib.sha256()
    total_bytes = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Static site must not contain symbolic links")
        if not path.is_file():
            continue
        relative = safe_relative_path(path.relative_to(root).as_posix())
        descriptor = describe_file(path)
        paths[relative] = path
        entries[relative] = descriptor
        total_bytes += int(descriptor["size"])
        tree_digest.update(relative.encode("utf-8"))
        tree_digest.update(b"\0")
        tree_digest.update(
            json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        tree_digest.update(b"\n")
    if not paths:
        raise ValueError("Static site contains no files")
    return paths, entries, tree_digest.hexdigest(), total_bytes


def body_bytes(body: Any) -> bytes:
    if hasattr(body, "read"):
        payload = body.read()
    else:
        payload = body
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return bytes(payload)


def read_json_object(client: Any, bucket: str, key: str) -> dict[str, Any] | None:
    try:
        body = read_r2_bytes(client, bucket, key, maximum=64 * 1024 * 1024)
    except Exception as error:  # botocore is optional during local unit tests.
        response_code = str(
            getattr(error, "response", {}).get("Error", {}).get("Code", "")
        ).lower()
        if response_code in {"404", "nosuchkey", "notfound"} or isinstance(error, KeyError):
            return None
        raise
    payload = json.loads(body.decode("utf-8"))
    return payload if isinstance(payload, dict) else None


def manifest_key(slot: str) -> str:
    return f"{MANIFEST_ROOT}/{validate_slot(slot)}.json"


def incomplete_key(slot: str) -> str:
    return f"{INCOMPLETE_ROOT}/{validate_slot(slot)}.json"


def slot_prefix(slot: str) -> str:
    return f"{SLOT_ROOT}/{validate_slot(slot)}/"


def runtime_release_prefix(release_id: str) -> str:
    return f"{RUNTIME_RELEASE_ROOT}/{validate_release(release_id)}/"


def runtime_manifest_key(release_id: str) -> str:
    return f"{runtime_release_prefix(release_id)}manifest.json"


def valid_manifest(payload: dict[str, Any] | None, slot: str) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != SCHEMA_VERSION or payload.get("slot") != slot:
        return None
    if not RELEASE_PATTERN.fullmatch(str(payload.get("release_id") or "")):
        return None
    if not SHA256_PATTERN.fullmatch(str(payload.get("tree_sha256") or "")):
        return None
    files = payload.get("files")
    if not isinstance(files, dict) or int(payload.get("file_count", -1)) != len(files):
        return None
    normalized: dict[str, dict[str, Any]] = {}
    try:
        for relative, descriptor in files.items():
            safe_relative_path(relative)
            if not isinstance(descriptor, dict):
                return None
            if not SHA256_PATTERN.fullmatch(str(descriptor.get("sha256") or "")):
                return None
            if int(descriptor.get("size", -1)) < 0:
                return None
            normalized[relative] = descriptor
    except (TypeError, ValueError):
        return None
    return {**payload, "files": normalized}


def list_objects(client: Any, bucket: str, prefix: str) -> dict[str, int]:
    objects: dict[str, int] = {}
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = str(item.get("Key") or "")
            if key.startswith(prefix):
                objects[key] = int(item.get("Size") or 0)
    return objects


def json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def put_json(client: Any, bucket: str, key: str, payload: dict[str, Any], **kwargs: Any) -> None:
    body = json_bytes(payload)
    try:
        client.put_object(
            Bucket=bucket, Key=key, Body=body,
            ContentType="application/json", CacheControl="no-store", **kwargs,
        )
    except Exception as error:
        # Manifest/marker writes are idempotent, but an unknown outcome must be
        # reconciled against exact bytes and attributes, never blindly replayed.
        if not transient_request_error(error):
            raise
        try:
            actual = read_r2_bytes(client, bucket, key, maximum=max(1, len(body)))
            head = head_object_with_retry(client, bucket, key)
        except Exception:
            raise error
        if (actual != body or head.get("ContentType") != "application/json"
            or head.get("CacheControl") != "no-store"
            or not all((head.get("Metadata") or {}).get(name) == value
                       for name, value in (kwargs.get("Metadata") or {}).items())):
            raise error


def delete_keys(client: Any, bucket: str, keys: Iterable[str]) -> int:
    values = sorted(set(keys))
    deleted = 0
    for offset in range(0, len(values), 1000):
        chunk = values[offset:offset + 1000]
        response = client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": key} for key in chunk], "Quiet": True},
        )
        if response.get("Errors"):
            raise RuntimeError("Static slot cleanup was incomplete")
        deleted += len(chunk)
    return deleted


def upload_extra_args(descriptor: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {
        "ContentType": descriptor["content_type"],
        "CacheControl": descriptor["cache_control"],
        "Metadata": {"sha256": descriptor["sha256"]},
    }
    if descriptor.get("content_encoding"):
        extra["ContentEncoding"] = descriptor["content_encoding"]
    return extra


def remote_object_matches_descriptor(
    client: Any,
    bucket: str,
    key: str,
    descriptor: dict[str, Any],
    *,
    require_delivery_attributes: bool = False,
) -> bool:
    """Verify current bytes and delivery attributes before reusing an object."""
    try:
        metadata = head_object_with_retry(client, bucket, key)
    except Exception as error:
        if upload_error_code(error) in {"404", "nosuchkey", "notfound"}:
            return False
        raise
    return (
        int(metadata.get("ContentLength", -1)) == int(descriptor["size"])
        and str((metadata.get("Metadata") or {}).get("sha256") or "")
        == descriptor["sha256"]
        and (not require_delivery_attributes or (
            "content_type" in descriptor and "cache_control" in descriptor
            and metadata.get("ContentType") == descriptor["content_type"]
            and metadata.get("CacheControl") == descriptor["cache_control"]
            and (metadata.get("ContentEncoding") or "") == (descriptor.get("content_encoding") or "")
        ))
    )


def required_release_paths(root: Path) -> tuple[str, ...]:
    catalog = json.loads((root / "data" / "catalog.json").read_text(encoding="utf-8"))
    report_id = next(
        (str(item.get("id") or "") for item in catalog.get("items", []) if item.get("id")),
        "",
    )
    if not report_id:
        raise ValueError("Catalog has no report id for static slot verification")
    detail_prefix = re.sub(r"[^a-z0-9]", "_", report_id.lower())[:2].ljust(2, "_")
    return (*DEFAULT_REQUIRED_PATHS, f"data/report_details/{detail_prefix}.json")


def verify_required_objects(
    client: Any,
    bucket: str,
    prefix: str,
    paths: dict[str, Path],
    entries: dict[str, dict[str, Any]],
    required: Iterable[str],
) -> int:
    verified = 0
    for relative_value in required:
        relative = safe_relative_path(relative_value)
        if relative not in paths or paths[relative].stat().st_size <= 0:
            raise RuntimeError(f"Required static release path is missing: {relative}")
        metadata = head_object_with_retry(client, bucket, prefix + relative)
        if int(metadata.get("ContentLength", -1)) != int(entries[relative]["size"]):
            raise RuntimeError(f"Required static release object has the wrong size: {relative}")
        remote_sha = str((metadata.get("Metadata") or {}).get("sha256") or "")
        if remote_sha != entries[relative]["sha256"]:
            raise RuntimeError(f"Required static release object has the wrong digest: {relative}")
        verified += 1
    return verified


def runtime_tree_sha256(entries: dict[str, dict[str, Any]]) -> str:
    tree_digest = hashlib.sha256()
    for filename, descriptor in sorted(entries.items()):
        tree_digest.update(filename.encode("utf-8"))
        tree_digest.update(b"\0")
        tree_digest.update(
            json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        tree_digest.update(b"\n")
    return tree_digest.hexdigest()


def runtime_inventory(
    root: Path,
    paths: Iterable[str] = DEFAULT_RUNTIME_PATHS,
) -> tuple[dict[str, Path], dict[str, dict[str, Any]], str]:
    runtime_paths: dict[str, Path] = {}
    entries: dict[str, dict[str, Any]] = {}
    for relative_value in paths:
        relative = safe_relative_path(relative_value)
        path = root / relative
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Runtime data path is missing: {relative}")
        filename = path.name
        if filename in runtime_paths:
            raise RuntimeError(f"Runtime data filenames must be unique: {filename}")
        descriptor = describe_file(path)
        descriptor["content_type"] = "application/json"
        descriptor["cache_control"] = "no-store"
        runtime_paths[filename] = path
        entries[filename] = descriptor
    if not runtime_paths:
        raise RuntimeError("Runtime data inventory is empty")
    return runtime_paths, entries, runtime_tree_sha256(entries)


def valid_runtime_manifest(
    payload: dict[str, Any] | None,
    release_id: str,
) -> dict[str, Any] | None:
    release = validate_release(release_id)
    if not isinstance(payload, dict):
        return None
    if (
        payload.get("schema_version") != RUNTIME_SCHEMA_VERSION
        or payload.get("release_id") != release
        or payload.get("prefix") != runtime_release_prefix(release)
        or not SHA256_PATTERN.fullmatch(str(payload.get("tree_sha256") or ""))
    ):
        return None
    files = payload.get("files")
    if not isinstance(files, dict) or int(payload.get("file_count", -1)) != len(files):
        return None
    normalized: dict[str, dict[str, Any]] = {}
    try:
        for filename, descriptor in files.items():
            if safe_relative_path(filename) != Path(filename).name:
                return None
            if not isinstance(descriptor, dict):
                return None
            if not SHA256_PATTERN.fullmatch(str(descriptor.get("sha256") or "")):
                return None
            if int(descriptor.get("size", -1)) < 0:
                return None
            if descriptor.get("content_type") != "application/json":
                return None
            if descriptor.get("cache_control") != "no-store":
                return None
            projection = descriptor.get("public_projection")
            if projection is not None and (
                filename not in {"catalog.json", "search_index.json"} or not isinstance(projection, dict)
                or set(projection) != {"size", "sha256"} or type(projection.get("size")) is not int
                or projection["size"] < 0 or not SHA256_PATTERN.fullmatch(str(projection.get("sha256") or ""))
            ):
                return None
            normalized[filename] = descriptor
    except (TypeError, ValueError):
        return None
    if runtime_tree_sha256(normalized) != payload["tree_sha256"]:
        return None
    return {**payload, "files": normalized}


def runtime_object_matches(
    metadata: dict[str, Any] | None,
    descriptor: dict[str, Any],
    release_id: str,
) -> bool:
    if not metadata:
        return False
    custom = metadata.get("Metadata") or {}
    return (
        int(metadata.get("ContentLength", -1)) == int(descriptor["size"])
        and str(custom.get("sha256") or "") == descriptor["sha256"]
        and str(custom.get("release-id") or "") == release_id
        and str(metadata.get("ContentType") or "").lower() == descriptor["content_type"]
        and str(metadata.get("CacheControl") or "").lower() == descriptor["cache_control"]
    )


def sync_runtime_data(
    client: Any,
    bucket: str,
    root: Path,
    release_id: str,
    paths: Iterable[str] = DEFAULT_RUNTIME_PATHS,
    transfer_config: Any = None,
    public_root: Path | None = None,
) -> tuple[int, int, dict[str, Any]]:
    release = validate_release(release_id)
    prefix = runtime_release_prefix(release)
    runtime_paths, entries, tree_sha256 = runtime_inventory(root, paths)
    if public_root is not None:
        for relative in paths:
            filename = Path(relative).name
            if filename in {"catalog.json", "search_index.json"}:
                public = describe_file(public_root / relative)
                entries[filename]["public_projection"] = {k: public[k] for k in ("sha256", "size")}
        tree_sha256 = runtime_tree_sha256(entries)
    committed = valid_runtime_manifest(
        read_json_object(client, bucket, runtime_manifest_key(release)),
        release,
    )
    if committed and (
        committed["files"] != entries
        or committed["tree_sha256"] != tree_sha256
    ):
        raise RuntimeError("Runtime data release id is already committed with different content")

    uploaded = 0
    skipped = 0
    for filename, path in runtime_paths.items():
        descriptor = entries[filename]
        key = f"{prefix}{filename}"
        current = None
        try:
            current = head_object_with_retry(client, bucket, key)
        except Exception as error:
            response_code = str(
                getattr(error, "response", {}).get("Error", {}).get("Code", "")
            ).lower()
            if response_code not in {"404", "nosuchkey", "notfound"} and not isinstance(error, KeyError):
                raise
        if runtime_object_matches(current, descriptor, release):
            skipped += 1
            continue
        kwargs = {
            "ExtraArgs": {
                "ContentType": descriptor["content_type"],
                "CacheControl": descriptor["cache_control"],
                "Metadata": {
                    "sha256": descriptor["sha256"],
                    "release-id": release,
                },
            }
        }
        if transfer_config is not None:
            kwargs["Config"] = transfer_config
        upload_file_with_retry(client, str(path), bucket, key, **kwargs)
        verified = head_object_with_retry(client, bucket, key)
        if not runtime_object_matches(verified, descriptor, release):
            raise RuntimeError(f"Runtime data verification failed: {filename}")
        uploaded += 1

    manifest = {
        "schema_version": RUNTIME_SCHEMA_VERSION,
        "release_id": release,
        "prefix": prefix,
        "tree_sha256": tree_sha256,
        "file_count": len(entries),
        "files": entries,
    }
    put_json(
        client,
        bucket,
        runtime_manifest_key(release),
        manifest,
        Metadata={"tree-sha256": tree_sha256, "release-id": release},
    )
    verified_manifest = valid_runtime_manifest(
        read_json_object(client, bucket, runtime_manifest_key(release)),
        release,
    )
    if not verified_manifest or verified_manifest != manifest:
        raise RuntimeError("Runtime data manifest verification failed")
    return uploaded, skipped, manifest


def publish_static_slot(
    client: Any,
    bucket: str,
    root: Path,
    release_id: str,
    active_slot: str = "",
    *,
    member_contact_card: Path,
    skip_shared_private_assets: bool = False,
    max_workers: int = 4,
    head_workers: int = DEFAULT_HEAD_WORKERS,
    transfer_config: Any = None,
    required: Iterable[str] | None = None,
    runtime_paths: Iterable[str] = DEFAULT_RUNTIME_PATHS,
    private_runtime_root: Path | None = None,
) -> dict[str, Any]:
    release = validate_release(release_id)
    active = validate_slot(active_slot, allow_empty=True)
    root = Path(root)
    if private_runtime_root is not None and private_runtime_root.resolve().is_relative_to(root.resolve()):
        raise ValueError("Private runtime data must remain outside the public static root")
    member_card = Path(member_contact_card)
    member_descriptor: dict[str, Any] | None = None
    if not skip_shared_private_assets:
        member_descriptor = describe_member_contact_card(member_card)
        root_resolved = root.resolve(strict=False)
        member_resolved = member_card.resolve(strict=True)
        if member_resolved == root_resolved or root_resolved in member_resolved.parents:
            raise ValueError("Member contact card must remain outside the public static root")
    slot = target_slot(active)
    prefix = slot_prefix(slot)
    progress = _PublishProgress("brand_validation")
    check_public_brand(root)
    progress.finish()
    progress = _PublishProgress("local_inventory")
    paths, entries, tree_sha256, total_bytes = build_inventory(root)
    progress.finish(files=len(entries), bytes=total_bytes)
    progress = _PublishProgress("remote_inventory", slot=slot)
    previous = valid_manifest(read_json_object(client, bucket, manifest_key(slot)), slot)
    incomplete = read_json_object(client, bucket, incomplete_key(slot))
    previous_release = str((previous or {}).get("release_id") or "")
    incomplete_release = str((incomplete or {}).get("release_id") or "")
    force_reupload = bool(incomplete_release and incomplete_release != previous_release)
    remote_before = list_objects(client, bucket, prefix)
    progress.finish(objects=len(remote_before), recovered_incomplete_slot=force_reupload)
    protected_qr_keys = (
        set(LEGACY_PUBLIC_CONTACT_CARD_KEYS) if skip_shared_private_assets else set()
    )

    put_json(
        client,
        bucket,
        incomplete_key(slot),
        {"schema_version": SCHEMA_VERSION, "slot": slot, "release_id": release},
    )

    previous_files = (previous or {}).get("files") or {}
    upload_relatives = []
    skip_candidates = []
    skipped = 0
    for relative, descriptor in entries.items():
        key = prefix + relative
        if (
            remote_before.get(key) == int(descriptor["size"])
            and (force_reupload or previous_files.get(relative) == descriptor)
        ):
            skip_candidates.append(relative)
        else:
            upload_relatives.append(relative)

    # An interrupted slot can reuse completed writes only after checking them
    # against the current desired descriptor, regardless of its old manifest.
    # Listing proves only key and length.  Before carrying an object into a new
    # release manifest, require the SHA-256 metadata written by this publisher;
    # an old, missing, or same-length overwritten object is uploaded again.
    # Metadata verification makes many tiny requests.  Bound it independently
    # from upload concurrency, rather than multiplying the upload worker count.
    verification_workers = min(MAX_HEAD_WORKERS, max(1, int(head_workers)))
    progress = _PublishProgress(
        "verify_unchanged", total=len(skip_candidates), workers=verification_workers,
    )
    verified_candidates = 0
    with ThreadPoolExecutor(max_workers=verification_workers) as executor:
        futures = {
            executor.submit(
                remote_object_matches_descriptor,
                client,
                bucket,
                prefix + relative,
                entries[relative],
                require_delivery_attributes=True,
            ): relative
            for relative in skip_candidates
        }
        try:
            for future in as_completed(futures):
                relative = futures[future]
                if future.result():
                    skipped += 1
                else:
                    upload_relatives.append(relative)
                verified_candidates += 1
                progress.update(verified_candidates, skipped=skipped)
        except Exception:
            for pending in futures:
                pending.cancel()
            raise
    progress.finish(completed=verified_candidates, skipped=skipped)

    def upload(relative: str) -> tuple[str, int]:
        descriptor = entries[relative]
        kwargs: dict[str, Any] = {"ExtraArgs": upload_extra_args(descriptor)}
        if transfer_config is not None:
            kwargs["Config"] = transfer_config
        upload_file_with_retry(
            client,
            str(paths[relative]),
            bucket,
            prefix + relative,
            **kwargs,
        )
        return relative, int(descriptor["size"])

    uploaded_bytes = 0
    uploaded_files = 0
    progress = _PublishProgress(
        "upload_static", total=len(upload_relatives), workers=max(1, int(max_workers)),
    )
    with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as executor:
        futures = {executor.submit(upload, relative): relative for relative in upload_relatives}
        for future in as_completed(futures):
            _relative, size = future.result()
            uploaded_bytes += size
            uploaded_files += 1
            progress.update(uploaded_files, bytes=uploaded_bytes)
    progress.finish(completed=uploaded_files, bytes=uploaded_bytes)

    desired_keys = {prefix + relative for relative in entries}
    stale_keys = set(remote_before) - desired_keys - protected_qr_keys
    progress = _PublishProgress("cleanup_stale", total=len(stale_keys))
    deleted = delete_keys(client, bucket, stale_keys)
    progress.finish(deleted=deleted)

    progress = _PublishProgress("verify_tree", expected=len(entries))
    remote_after = list_objects(client, bucket, prefix)
    managed_remote_after = {
        key: size for key, size in remote_after.items() if key not in protected_qr_keys
    }
    expected_sizes = {prefix + relative: int(descriptor["size"]) for relative, descriptor in entries.items()}
    if managed_remote_after != expected_sizes:
        missing = len(set(expected_sizes) - set(managed_remote_after))
        unexpected = len(set(managed_remote_after) - set(expected_sizes))
        wrong_size = sum(
            1
            for key in set(managed_remote_after) & set(expected_sizes)
            if managed_remote_after[key] != expected_sizes[key]
        )
        raise RuntimeError(
            f"Static slot verification failed: missing={missing} unexpected={unexpected} wrong_size={wrong_size}"
        )
    progress.finish(objects=len(managed_remote_after))

    progress = _PublishProgress("verify_required")
    verified_required = verify_required_objects(
        client,
        bucket,
        prefix,
        paths,
        entries,
        required if required is not None else required_release_paths(root),
    )
    progress.finish(verified=verified_required)
    removed_legacy_contact_cards = 0
    published_member_descriptor = {"sha256": "", "size": 0}
    if not skip_shared_private_assets:
        progress = _PublishProgress("shared_private_assets")
        if member_descriptor is None:  # Defensive guard for static type narrowing.
            raise RuntimeError("Member contact card descriptor is unavailable")
        removed_legacy_contact_cards = delete_legacy_public_contact_cards(client, bucket)
        published_member_descriptor = upload_member_contact_card(
            client,
            bucket,
            member_card,
            member_descriptor,
            transfer_config=transfer_config,
        )
        progress.finish(legacy_objects_removed=removed_legacy_contact_cards)
    progress = _PublishProgress("immutable_runtime")
    runtime_uploaded, runtime_skipped, runtime_manifest = sync_runtime_data(
        client,
        bucket,
        private_runtime_root or root,
        release,
        paths=runtime_paths,
        public_root=root if private_runtime_root is not None else None,
        transfer_config=transfer_config,
    )
    progress.finish(uploaded=runtime_uploaded, skipped=runtime_skipped)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "slot": slot,
        "release_id": release,
        "tree_sha256": tree_sha256,
        "file_count": len(entries),
        "total_bytes": total_bytes,
        "files": entries,
        "runtime_data": {
            "schema_version": runtime_manifest["schema_version"],
            "release_id": runtime_manifest["release_id"],
            "prefix": runtime_manifest["prefix"],
            "tree_sha256": runtime_manifest["tree_sha256"],
        },
    }
    progress = _PublishProgress("commit_manifest", slot=slot)
    put_json(
        client,
        bucket,
        manifest_key(slot),
        manifest,
        Metadata={"tree-sha256": tree_sha256, "release-id": release},
    )
    delete_keys(client, bucket, (incomplete_key(slot),))
    progress.finish()

    from publish_static_slot_cache import save_pages
    save_pages(client, bucket, manifest, paths)

    return {
        "static_slot": slot,
        "static_prefix": prefix,
        "release_id": release,
        "tree_sha256": tree_sha256,
        "file_count": len(entries),
        "total_bytes": total_bytes,
        "uploaded_files": len(upload_relatives),
        "uploaded_bytes": uploaded_bytes,
        "skipped_files": skipped,
        "deleted_files": deleted,
        "runtime_uploaded_files": runtime_uploaded,
        "runtime_skipped_files": runtime_skipped,
        "runtime_prefix": runtime_manifest["prefix"],
        "runtime_tree_sha256": runtime_manifest["tree_sha256"],
        "shared_private_assets_published": not skip_shared_private_assets,
        "legacy_public_contact_cards_removed": removed_legacy_contact_cards,
        "member_contact_card_sha256": published_member_descriptor["sha256"],
        "member_contact_card_bytes": published_member_descriptor["size"],
        "verified_release_objects": verified_required,
        "recovered_incomplete_slot": force_reupload,
    }


def build_r2_client() -> tuple[Any, Any]:
    import boto3
    from boto3.s3.transfer import TransferConfig
    from botocore.config import Config

    client = boto3.client(
        "s3",
        endpoint_url=f"https://{require_env('R2_ACCOUNT_ID')}.r2.cloudflarestorage.com",
        aws_access_key_id=require_env("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=require_env("R2_SECRET_ACCESS_KEY"),
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            max_pool_connections=24,
            retries={"total_max_attempts": 9, "mode": "adaptive"},
            connect_timeout=10,
            read_timeout=60,
        ),
    )
    transfer = TransferConfig(
        multipart_threshold=16 * 1024 * 1024,
        multipart_chunksize=16 * 1024 * 1024,
        max_concurrency=2,
        use_threads=True,
    )
    return install_r2_retry_handler(client), transfer


def append_github_values(path_value: str, values: dict[str, Any]) -> None:
    if not path_value:
        return
    path = Path(path_value)
    with path.open("a", encoding="utf-8") as handle:
        for name, value in values.items():
            text = str(value)
            if "\n" in text or "\r" in text:
                raise ValueError("GitHub output values must be single-line")
            handle.write(f"{name}={text}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="_neutral_site")
    parser.add_argument("--private-runtime-dir", type=Path)
    parser.add_argument("--release", default=os.environ.get("STATIC_RELEASE", ""))
    parser.add_argument("--active-slot", default=os.environ.get("ACTIVE_STATIC_SLOT", ""))
    parser.add_argument("--member-contact-card", required=True)
    parser.add_argument(
        "--skip-shared-private-assets",
        action="store_true",
        help="Do not upload the shared member QR or delete legacy QR objects",
    )
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument(
        "--head-workers", type=int, default=DEFAULT_HEAD_WORKERS,
        help=f"Concurrent unchanged-object HEAD checks (default {DEFAULT_HEAD_WORKERS}, maximum {MAX_HEAD_WORKERS})",
    )
    args = parser.parse_args()

    try:
        client, transfer = build_r2_client()
        result = publish_static_slot(
            client,
            require_env("R2_BUCKET"),
            Path(args.root),
            args.release,
            args.active_slot,
            member_contact_card=Path(args.member_contact_card),
            private_runtime_root=args.private_runtime_dir,
            skip_shared_private_assets=args.skip_shared_private_assets,
            max_workers=args.max_workers,
            head_workers=args.head_workers,
            transfer_config=transfer,
        )
        append_github_values(
            os.environ.get("GITHUB_ENV", ""),
            {
                "STATIC_SLOT": result["static_slot"],
                "STATIC_PREFIX": result["static_prefix"],
                "STATIC_TREE_SHA256": result["tree_sha256"],
            },
        )
        append_github_values(
            os.environ.get("GITHUB_OUTPUT", ""),
            {
                key: str(value).lower() if isinstance(value, bool) else value
                for key, value in result.items()
            },
        )
        print(
            " ".join(
                f"{key}={result[key]}"
                for key in (
                    "static_slot",
                    "file_count",
                    "uploaded_files",
                    "skipped_files",
                    "deleted_files",
                    "runtime_uploaded_files",
                    "runtime_skipped_files",
                    "shared_private_assets_published",
                    "legacy_public_contact_cards_removed",
                    "member_contact_card_bytes",
                    "verified_release_objects",
                    "recovered_incomplete_slot",
                )
            )
        )
        return 0
    except Exception as error:
        print(f"Incremental static publish failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
