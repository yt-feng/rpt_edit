#!/usr/bin/env python3
"""Build the persistent Portal Suite catalog and mirror current PDFs to R2.

The catalog intentionally stores sanitized titles and opaque report ids only.
Dropbox paths are used in memory during the current scan, but are not written to
the repo-facing JSON.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

import requests
try:
    from pypdf import PdfReader  # type: ignore
except Exception:  # pragma: no cover - optional dependency in local shells
    PdfReader = None  # type: ignore

from build_bank_report_catalog import (
    source_root,
    DATE_FOLDER_RE,
    DROPBOX_REQUEST_MAX_ATTEMPTS,
    TRANSIENT_DROPBOX_ERRORS,
    detect_bank,
    dropbox_access_token,
    dropbox_post_with_retry,
    dropbox_retry_delay,
    latest_date_folders,
    list_folder,
    sanitize_report_name,
)
from finalize_outputs import sanitize_text
from portal_discovery_quality import cover_reference, new_source_record
from portal_r2_prefix import DEFAULT_R2_PREFIX, validated_catalog_r2_prefix
from r2_transport import install_r2_retry_handler

DROPBOX_CONTENT = "https://content.dropboxapi.com/2"
DEFAULT_STORAGE_LIMIT_GIB = 100.0
BYTES_PER_GIB = 1024 ** 3
REPORT_ID_RE = re.compile(r"^[0-9a-f]{24}$")


class R2DeleteResult(NamedTuple):
    deleted_keys: frozenset[str]
    failed_keys: dict[str, str]

    @property
    def deleted_count(self) -> int:
        return len(self.deleted_keys)


def log(message: str) -> None:
    print(message, flush=True)


def write_github_output(key: str, value: str) -> None:
    output_path = os.getenv("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as f:
        f.write(f"{key}={str(value).replace(chr(10), ' ')}\n")


def require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def bjt_now() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S %z")


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def report_id_for_entry(entry: dict[str, Any]) -> str:
    content_hash = str(entry.get("content_hash") or "").strip().lower()
    if content_hash:
        seed = f"dropbox-content:{content_hash}"
    else:
        path_seed = str(entry.get("path_lower") or entry.get("path_display") or entry.get("name") or "")
        seed = f"dropbox-path:{path_seed.lower()}"
    return sha256_hex(seed)[:24]


def source_hash_for_entry(entry: dict[str, Any]) -> str:
    content_hash = str(entry.get("content_hash") or "").strip().lower()
    if content_hash:
        return sha256_hex(f"dropbox-content:{content_hash}")
    path_seed = str(entry.get("path_lower") or entry.get("path_display") or entry.get("name") or "")
    return sha256_hex(f"dropbox-path:{path_seed.lower()}")


def clean_title(name: str) -> str:
    title = sanitize_text(sanitize_report_name(name))
    title = re.sub(r"\.pdf$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+", " ", title).strip(" -_\t\r\n")
    if not title:
        title = Path(name).stem or "Untitled report"
    return title


def choose_date_folders(token: str, root: str, days: int) -> list[dict[str, Any]]:
    entries = list_folder(token, root, recursive=False)
    folders = [e for e in entries if e.get(".tag") == "folder" and DATE_FOLDER_RE.match(str(e.get("name", "")))]
    if not folders:
        raise RuntimeError("No date-named child folders found")
    folders = sorted(folders, key=lambda e: int(e["name"]), reverse=True)
    if days > 0:
        return latest_date_folders(entries, days)
    return folders


def load_password_rules(path: Path) -> dict[str, Any]:
    data = load_json(path, {"default_group": "default", "groups": [], "assignment_rules": []})
    groups = {str(group.get("id")) for group in data.get("groups", []) if group.get("id")}
    default_group = str(data.get("default_group") or "default")
    if default_group not in groups:
        raise RuntimeError(f"Password default_group is not declared in groups: {default_group}")
    return data


def matches_rule(value: str, pattern: str) -> bool:
    pattern = pattern or "*"
    return fnmatch.fnmatchcase(value.lower(), pattern.lower())


def assign_password_group(title: str, date_folder: str, bank_code: str, rules: dict[str, Any]) -> str:
    default_group = str(rules.get("default_group") or "default")
    for rule in rules.get("assignment_rules", []):
        rule_date = str(rule.get("date_folder") or "*")
        rule_bank = str(rule.get("bank_code") or "*")
        title_contains = str(rule.get("title_contains") or "").strip().lower()
        if not matches_rule(date_folder, rule_date):
            continue
        if not matches_rule(bank_code, rule_bank):
            continue
        if title_contains and title_contains not in title.lower():
            continue
        return str(rule.get("password_group") or default_group)
    return default_group


def r2_key_for_id(report_id: str, prefix: str) -> str:
    clean_id = str(report_id or "").strip()
    if not REPORT_ID_RE.fullmatch(clean_id):
        raise ValueError(f"Invalid catalog report id for R2 key: {report_id!r}")
    clean_prefix = validated_catalog_r2_prefix(prefix)
    return f"{clean_prefix}/{clean_id}.pdf"


def catalog_r2_delete_key(item: dict[str, Any], prefix: str) -> str:
    """Return an exact, namespace-safe key for catalog upload or pruning."""
    report_id = str(item.get("id") or "").strip()
    if not REPORT_ID_RE.fullmatch(report_id):
        raise ValueError(f"Refusing to prune invalid catalog report id: {report_id!r}")
    clean_prefix = validated_catalog_r2_prefix(prefix)
    stored_key = item.get("r2_key")
    if stored_key is None or stored_key == "":
        return r2_key_for_id(report_id, clean_prefix)
    if not isinstance(stored_key, str) or stored_key != stored_key.strip():
        raise ValueError(f"Unsafe persisted catalog R2 key for {report_id}: {stored_key!r}")
    stored_prefix, separator, filename = stored_key.rpartition("/")
    if not separator or filename != f"{report_id}.pdf":
        raise ValueError(f"Unsafe persisted catalog R2 key for {report_id}: {stored_key!r}")
    normalized_stored_prefix = validated_catalog_r2_prefix(stored_prefix)
    expected_key = r2_key_for_id(report_id, normalized_stored_prefix)
    if stored_key != expected_key:
        raise ValueError(f"Unsafe persisted catalog R2 key for {report_id}: {stored_key!r}")
    return stored_key


def download_dropbox_file(token: str, dropbox_path: str, local_path: Path) -> None:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    partial_path = local_path.with_name(f".{local_path.name}.part")
    for attempt in range(1, DROPBOX_REQUEST_MAX_ATTEMPTS + 1):
        response = dropbox_post_with_retry(
            "Dropbox content download",
            f"{DROPBOX_CONTENT}/files/download",
            headers={
                "Authorization": f"Bearer {token}",
                "Dropbox-API-Arg": json.dumps({"path": dropbox_path}),
            },
            timeout=300,
            stream=True,
        )
        try:
            with partial_path.open("wb") as f:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
            partial_path.replace(local_path)
            return
        except TRANSIENT_DROPBOX_ERRORS as exc:
            partial_path.unlink(missing_ok=True)
            request_id = str(response.headers.get("X-Dropbox-Request-Id") or "missing")
            if attempt >= DROPBOX_REQUEST_MAX_ATTEMPTS:
                raise RuntimeError(
                    "Dropbox content stream failed after "
                    f"{attempt} attempts: request_id={request_id}, "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            delay = dropbox_retry_delay(attempt)
            log(
                "Dropbox content stream transient "
                f"{type(exc).__name__} request_id={request_id} on attempt "
                f"{attempt}/{DROPBOX_REQUEST_MAX_ATTEMPTS}; retrying in {delay:g}s"
            )
            time.sleep(delay)
        except Exception:
            partial_path.unlink(missing_ok=True)
            raise
        finally:
            response.close()


def build_r2_client() -> Any:
    try:
        import boto3  # type: ignore
        from botocore.config import Config  # type: ignore
    except Exception as exc:  # pragma: no cover - exercised in Actions
        raise RuntimeError("boto3 is required for --sync-r2. Install it with: pip install boto3") from exc

    account_id = require_env("R2_ACCOUNT_ID")
    access_key = require_env("R2_ACCESS_KEY_ID")
    secret_key = require_env("R2_SECRET_ACCESS_KEY")
    client = boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(retries={"total_max_attempts": 9, "mode": "adaptive"}, connect_timeout=10, read_timeout=60),
    )
    return install_r2_retry_handler(client)


def upload_pdf_to_r2(client: Any, bucket: str, key: str, local_path: Path) -> None:
    with local_path.open("rb") as f:
        client.upload_fileobj(
            f,
            bucket,
            key,
            ExtraArgs={
                "ContentType": "application/pdf",
                "Metadata": {"source": "portal-suite"},
            },
        )


def existing_r2_object_size(client: Any, bucket: str, key: str) -> int | None:
    """Return an existing object's size, or None only for a confirmed miss."""
    try:
        response = client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:
        details = getattr(exc, "response", {})
        error = details.get("Error", {}) if isinstance(details, dict) else {}
        metadata = details.get("ResponseMetadata", {}) if isinstance(details, dict) else {}
        code = str(error.get("Code") or "") if isinstance(error, dict) else ""
        status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
        if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
            return None
        raise
    if not isinstance(response, dict):
        raise RuntimeError(f"Invalid R2 HEAD response for {key}")
    try:
        size = int(response["ContentLength"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"R2 HEAD response has no valid ContentLength for {key}") from exc
    if size < 0:
        raise RuntimeError(f"R2 HEAD response has a negative ContentLength for {key}")
    return size


def inspect_pdf_metadata(local_path: Path, item: dict[str, Any] | None = None) -> dict[str, Any]:
    if PdfReader is None:
        return {}
    try:
        reader = PdfReader(str(local_path))
        page_count = len(reader.pages)
        first_page = reader.pages[0] if page_count else None
        width = 0.0
        height = 0.0
        if first_page is not None:
            box = first_page.mediabox
            width = float(box.width)
            height = float(box.height)
            rotation = int(first_page.get("/Rotate", 0) or 0) % 360
            if rotation in {90, 270}:
                width, height = height, width
        orientation = "landscape" if width > height and height > 0 else ("portrait" if height >= width and width > 0 else "")
        metadata = {
            "page_count": page_count,
            "first_page_width": round(width, 2) if width else 0,
            "first_page_height": round(height, 2) if height else 0,
            "first_page_orientation": orientation,
            "first_page_landscape": orientation == "landscape",
        }
        if first_page is not None and item and new_source_record(item):
            try:
                metadata.update(cover_reference(item, first_page.extract_text()))
            except Exception:
                # Missing text, unsupported encodings and scans must not
                # interrupt a mirror or discard the independently read page count.
                pass
        return metadata
    except Exception as exc:
        log(f"Could not inspect PDF metadata for {local_path.name}: {exc}")
        return {}


def item_has_pdf_metadata(item: dict[str, Any]) -> bool:
    try:
        return int(item.get("page_count") or 0) > 0
    except (TypeError, ValueError):
        return False


def item_has_deferred_r2_object(item: dict[str, Any]) -> bool:
    """Return whether an archived catalog row still represents a stored PDF.

    New rows persist ``pdf_delete_pending`` before their availability flags are
    cleared. Older rows predate that marker, so complete PDF metadata plus the
    persisted R2 key is the conservative migration signal that the deferred
    object still exists. A confirmed deletion always wins.
    """
    if item.get("pdf_object_deleted") or not item.get("pdf_archived"):
        return False
    pending = item.get("pdf_delete_pending")
    if pending is not None:
        return pending is True
    return bool(item.get("r2_key")) and item_has_pdf_metadata(item)


def delete_r2_objects(client: Any, bucket: str, keys: list[str]) -> R2DeleteResult:
    deleted_keys: set[str] = set()
    failed_keys: dict[str, str] = {}
    unique_keys = sorted({key for key in keys if key})
    for start in range(0, len(unique_keys), 1000):
        chunk = unique_keys[start:start + 1000]
        if not chunk:
            continue
        try:
            response = client.delete_objects(
                Bucket=bucket,
                Delete={
                    "Objects": [{"Key": key} for key in chunk],
                    "Quiet": True,
                },
            )
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            failed_keys.update({key: message for key in chunk})
            continue
        errors = response.get("Errors", []) if isinstance(response, dict) else []
        malformed_error = False
        for error in errors:
            if not isinstance(error, dict) or str(error.get("Key") or "") not in chunk:
                malformed_error = True
                continue
            key = str(error["Key"])
            message = str(error.get("Code") or "Error")
            if error.get("Message"):
                message += f" ({str(error['Message'])})"
            failed_keys[key] = message
        if malformed_error:
            # An unrecognized error means success cannot be attributed safely.
            failed_keys.update({key: "Unrecognized R2 deletion response" for key in chunk})
            continue
        deleted_keys.update(key for key in chunk if key not in failed_keys)
    return R2DeleteResult(frozenset(deleted_keys), failed_keys)


def parse_date_sort_value(value: str) -> tuple[int, int, str]:
    text = str(value or "")
    try:
        if text.isdigit() and len(text) == 6:
            return 0, datetime.strptime(text, "%y%m%d").toordinal(), text
        if text.isdigit() and len(text) == 8:
            return 0, datetime.strptime(text, "%Y%m%d").toordinal(), text
    except ValueError:
        pass
    return 1, 0, text


def item_size_bytes(item: dict[str, Any]) -> int:
    try:
        return max(0, int(item.get("size_bytes") or 0))
    except (TypeError, ValueError):
        return 0


def item_counts_toward_pdf_storage(item: dict[str, Any]) -> bool:
    if item.get("pdf_archived"):
        return False
    if item.get("present_in_latest_scan"):
        return True
    return bool(item.get("available") or item.get("r2_synced"))


def catalog_size_bytes(catalog: dict[str, Any]) -> int:
    return sum(
        item_size_bytes(item)
        for item in catalog.get("items", [])
        if item_counts_toward_pdf_storage(item)
    )


def apply_storage_limit(
    catalog: dict[str, Any],
    limit_bytes: int,
    now_bjt: str,
) -> tuple[list[dict[str, Any]], int, int]:
    items = list(catalog.get("items", []))
    # Re-evaluate every current report plus any archived object whose physical
    # deletion is still pending. This is important when the configured limit is
    # raised: a deferred decision made under the old limit must not survive and
    # delete an object that the new limit can retain.
    storage_candidates = [
        item
        for item in items
        if item.get("present_in_latest_scan")
        or (not item.get("pdf_archived") and (item.get("available") or item.get("r2_synced")))
        or item_has_deferred_r2_object(item)
    ]
    total_before = sum(item_size_bytes(item) for item in storage_candidates)
    archived: list[dict[str, Any]] = []
    archive_ids: set[str] = set()

    if limit_bytes > 0 and total_before > limit_bytes:
        by_date: dict[str, list[dict[str, Any]]] = {}
        for item in storage_candidates:
            by_date.setdefault(str(item.get("date_folder") or ""), []).append(item)

        running_total = total_before
        for date_folder in sorted(by_date, key=parse_date_sort_value):
            if running_total <= limit_bytes:
                break
            date_items = by_date[date_folder]
            archived.extend(date_items)
            archive_ids.update(str(item.get("id")) for item in date_items if item.get("id"))
            running_total -= sum(item_size_bytes(item) for item in date_items)

    for item in items:
        report_id = str(item.get("id") or "")
        if report_id in archive_ids:
            had_stored_object = bool(
                item.get("available")
                or item.get("r2_synced")
                or item_has_deferred_r2_object(item)
            )
            item["available"] = False
            item["r2_synced"] = False
            item["pdf_archived"] = True
            item["pdf_delete_pending"] = had_stored_object
            item["pdf_archived_at_bjt"] = now_bjt
            item["archive_reason"] = "pdf_storage_limit"
        elif item.get("present_in_latest_scan") or item_has_deferred_r2_object(item):
            if item_has_deferred_r2_object(item):
                item["available"] = True
                item["r2_synced"] = True
            item.pop("pdf_archived", None)
            item.pop("pdf_delete_pending", None)
            item.pop("pdf_archived_at_bjt", None)
            item.pop("archive_reason", None)

    total_after = catalog_size_bytes({"items": items})
    removed_size = total_before - total_after
    removed_dates = sorted({str(item.get("date_folder") or "") for item in archived}, key=parse_date_sort_value)
    storage = {
        "limit_bytes": limit_bytes,
        "total_size_bytes": total_after,
        "pdf_pruned_this_run_count": len(archived),
        "pdf_pruned_this_run_size_bytes": removed_size,
        "pdf_pruned_this_run_dates": removed_dates,
    }
    previous_storage = catalog.get("storage") if isinstance(catalog.get("storage"), dict) else {}
    if archived:
        storage["last_pruned_at_bjt"] = now_bjt
    elif previous_storage.get("last_pruned_at_bjt"):
        storage["last_pruned_at_bjt"] = previous_storage["last_pruned_at_bjt"]

    catalog["items"] = items
    catalog["item_count"] = len(items)
    catalog["total_size_bytes"] = total_after
    catalog["storage_limit_bytes"] = limit_bytes
    catalog["storage"] = storage
    return archived, total_before, total_after


def storage_cleanup_limit_bytes(storage_limit_gib: float, cleanup_enabled: bool) -> int:
    """Return the active quota only when destructive cleanup is explicitly enabled."""
    if storage_limit_gib < 0:
        raise ValueError("--storage-limit-gb must be 0 or greater")
    return int(storage_limit_gib * BYTES_PER_GIB) if cleanup_enabled else 0


def prune_r2_objects_for_items(
    items: list[dict[str, Any]],
    r2_prefix: str = DEFAULT_R2_PREFIX,
) -> R2DeleteResult:
    # Validate every target before opening the R2 client. Persisted keys are
    # honored so a legitimate prefix migration still deletes the old object,
    # but a malformed or reserved key aborts the whole batch fail closed.
    clean_prefix = validated_catalog_r2_prefix(r2_prefix)
    keys = [catalog_r2_delete_key(item, clean_prefix) for item in items]
    if not keys:
        return R2DeleteResult(frozenset(), {})
    bucket = require_env("R2_BUCKET")
    client = build_r2_client()
    result = delete_r2_objects(client, bucket, keys)
    log(f"Deleted {result.deleted_count} pruned PDFs from R2")
    if result.failed_keys:
        details = "; ".join(f"{key}: {message}" for key, message in sorted(result.failed_keys.items()))
        log(f"::warning title=Portal Suite R2 cleanup incomplete::{details}")
    return result


def previously_archived_prune_candidates(
    old_catalog: dict[str, Any],
    catalog: dict[str, Any],
    active_prune_ids: set[str],
) -> list[dict[str, Any]]:
    """Return only PDFs already unavailable in the previously saved catalog.

    Physical deletion is deliberately one successful catalog run behind the
    availability change. Thus an interrupted or partially successful R2 batch
    cannot leave the currently deployed catalog advertising a missing PDF.
    """
    old_by_id = {
        str(item.get("id")): item
        for item in old_catalog.get("items", [])
        if isinstance(item, dict) and item.get("id")
    }
    current_by_id = {
        str(item.get("id")): item
        for item in catalog.get("items", [])
        if isinstance(item, dict) and item.get("id")
    }
    candidates: list[dict[str, Any]] = []
    for report_id, old_item in old_by_id.items():
        if report_id not in active_prune_ids:
            continue
        current_item = current_by_id.get(report_id)
        if not current_item:
            continue
        if not item_has_deferred_r2_object(old_item):
            continue
        if old_item.get("available") or old_item.get("r2_synced"):
            continue
        if not current_item.get("pdf_archived"):
            continue
        if current_item.get("available") or current_item.get("r2_synced"):
            continue
        # Keep the previous catalog's r2_key: it is the actual object location
        # when the configured prefix has changed between runs.
        candidates.append(dict(old_item))
    return candidates


def collect_current_reports(
    token: str,
    root: str,
    folders: list[dict[str, Any]],
    rules: dict[str, Any],
    r2_prefix: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    current: dict[str, dict[str, Any]] = {}
    download_paths: dict[str, str] = {}

    for folder in folders:
        date_folder = str(folder["name"])
        folder_path = str(folder.get("path_display") or folder.get("path_lower") or f"{root.rstrip('/')}/{date_folder}")
        log("Reading a date partition")
        entries = list_folder(token, folder_path, recursive=True)
        pdfs = [e for e in entries if e.get(".tag") == "file" and str(e.get("name", "")).lower().endswith(".pdf")]
        log(f"  {date_folder}: {len(pdfs)} PDFs")

        for entry in pdfs:
            dropbox_path = str(entry.get("path_display") or entry.get("path_lower") or "")
            if not dropbox_path:
                continue
            name = str(entry.get("name") or "report.pdf")
            report_id = report_id_for_entry(entry)
            title = clean_title(name)
            bank_code, bank_name = detect_bank(f"{name} {dropbox_path}")
            password_group = assign_password_group(title, date_folder, bank_code, rules)
            seen_dates = set(current.get(report_id, {}).get("date_folders", []))
            seen_dates.add(date_folder)

            current[report_id] = {
                "id": report_id,
                "title": title,
                "filename": f"{title}.pdf",
                "date_folder": max(seen_dates),
                "date_folders": sorted(seen_dates, reverse=True),
                "bank_code": bank_code,
                "bank_name": bank_name,
                "password_group": password_group,
                "size_bytes": int(entry.get("size") or 0),
                "client_modified": str(entry.get("client_modified") or ""),
                "server_modified": str(entry.get("server_modified") or ""),
                "source_hash": source_hash_for_entry(entry),
                "r2_key": r2_key_for_id(report_id, r2_prefix),
                "r2_synced": False,
                "available": False,
                "present_in_latest_scan": True,
            }
            download_paths[report_id] = dropbox_path

    return current, download_paths


def merge_catalog(
    old_catalog: dict[str, Any],
    current: dict[str, dict[str, Any]],
    dropbox_root: str,
    now_bjt: str,
) -> dict[str, Any]:
    old_by_id = {str(item.get("id")): item for item in old_catalog.get("items", []) if item.get("id")}
    merged: dict[str, dict[str, Any]] = {}

    for report_id, old_item in old_by_id.items():
        item = dict(old_item)
        item["present_in_latest_scan"] = False
        item.setdefault("available", bool(item.get("r2_synced")))
        merged[report_id] = item

    for report_id, current_item in current.items():
        old_item = merged.get(report_id, {})
        item = {**old_item, **current_item}
        if old_item.get("r2_key") and (
            old_item.get("r2_synced")
            or old_item.get("available")
            or old_item.get("pdf_archived")
        ):
            # Existing objects stay at their persisted key across a configured
            # prefix migration; only newly mirrored reports use the new prefix.
            item["r2_key"] = old_item["r2_key"]
        old_dates = set(old_item.get("date_folders", []))
        new_dates = set(current_item.get("date_folders", []))
        item["date_folders"] = sorted(old_dates | new_dates, reverse=True)
        item["first_seen_at_bjt"] = old_item.get("first_seen_at_bjt") or now_bjt
        item["last_seen_at_bjt"] = now_bjt
        item["r2_synced"] = bool(old_item.get("r2_synced")) or bool(current_item.get("r2_synced"))
        item["available"] = bool(old_item.get("available")) or bool(current_item.get("available"))
        merged[report_id] = item

    items = sorted(
        merged.values(),
        key=lambda item: (str(item.get("date_folder", "")), str(item.get("title", "")).lower()),
        reverse=True,
    )
    return {
        "schema_version": 1,
        "updated_at_bjt": now_bjt,
        "dropbox_root": dropbox_root,
        "item_count": len(items),
        "total_size_bytes": sum(item_size_bytes(item) for item in items),
        "storage": old_catalog.get("storage", {}) if isinstance(old_catalog.get("storage"), dict) else {},
        "items": items,
    }


def sync_current_reports_to_r2(
    catalog: dict[str, Any],
    current_ids: set[str],
    download_paths: dict[str, str],
    token: str,
    force_upload: bool,
    r2_prefix: str = DEFAULT_R2_PREFIX,
) -> tuple[int, int]:
    bucket = require_env("R2_BUCKET")
    client = build_r2_client()
    by_id = {str(item.get("id")): item for item in catalog.get("items", []) if item.get("id")}
    uploaded = 0
    inspected = 0

    with tempfile.TemporaryDirectory(prefix="portal-suite-") as tmpdir:
        tmp_root = Path(tmpdir)
        for report_id in sorted(current_ids):
            item = by_id.get(report_id)
            dropbox_path = download_paths.get(report_id)
            if not item or not dropbox_path:
                continue
            if item.get("pdf_archived"):
                log(f"Skipping archived PDF storage: {report_id}")
                continue
            if item.get("r2_synced") and not item.get("pdf_object_deleted") and not force_upload:
                item["available"] = True
                if not item_has_pdf_metadata(item):
                    local_path = tmp_root / f"{report_id}.pdf"
                    log(f"Inspecting missing PDF metadata: {report_id}")
                    download_dropbox_file(token, dropbox_path, local_path)
                    metadata = inspect_pdf_metadata(local_path, item)
                    if metadata:
                        item.update(metadata)
                        inspected += 1
                continue

            key = catalog_r2_delete_key(item, r2_prefix)
            if not force_upload:
                remote_size = existing_r2_object_size(client, bucket, key)
                expected_size = item_size_bytes(item)
                if remote_size is not None and expected_size > 0 and remote_size == expected_size:
                    log(f"Reusing content-addressed R2 PDF: {report_id} -> {key}")
                    item["r2_key"] = key
                    item["r2_synced"] = True
                    item["available"] = True
                    item.pop("pdf_object_deleted", None)
                    item.pop("pdf_delete_pending", None)
                    if not item_has_pdf_metadata(item):
                        local_path = tmp_root / f"{report_id}.pdf"
                        download_dropbox_file(token, dropbox_path, local_path)
                        metadata = inspect_pdf_metadata(local_path, item)
                        if metadata:
                            item.update(metadata)
                            inspected += 1
                    continue
            local_path = tmp_root / f"{report_id}.pdf"
            log(f"Mirroring to R2: {report_id} -> {key}")
            download_dropbox_file(token, dropbox_path, local_path)
            item.update(inspect_pdf_metadata(local_path, item))
            upload_pdf_to_r2(client, bucket, key, local_path)
            item["r2_key"] = key
            item["r2_synced"] = True
            item["available"] = True
            item.pop("pdf_object_deleted", None)
            item.pop("pdf_delete_pending", None)
            uploaded += 1
            if item_has_pdf_metadata(item):
                inspected += 1

    catalog["items"] = sorted(
        by_id.values(),
        key=lambda item: (str(item.get("date_folder", "")), str(item.get("title", "")).lower()),
        reverse=True,
    )
    catalog["item_count"] = len(catalog["items"])
    catalog["total_size_bytes"] = catalog_size_bytes(catalog)
    storage = catalog.get("storage")
    if isinstance(storage, dict):
        storage["total_size_bytes"] = catalog["total_size_bytes"]
    return uploaded, inspected


def exclude_retired_from_sync(old, current, previous):
    """Drop retired IDs before any download, R2 sync, storage accounting or deletion."""
    from portal_report_visibility import retired_report_ids, retirement_floor
    blocked = retirement_floor() | retired_report_ids(old) | retired_report_ids({"items": list(current.values())}) | retired_report_ids(previous)
    old_rows = [row for row in old.get("items", []) if row.get("id") not in blocked]
    cleaned = {**{k: v for k, v in old.items() if not k.startswith("member_only_") and k not in {"retired_report_ids","retired_chart_ids"}},
               "items": old_rows, "item_count": len(old_rows)}
    return cleaned, {rid: row for rid, row in current.items() if rid not in blocked}, blocked


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dropbox-root", default="")
    parser.add_argument("--days", type=int, default=0, help="Latest date folders to scan. 0 scans all current date folders.")
    parser.add_argument("--catalog-path", default="portal_suite/data/catalog.json")
    parser.add_argument("--password-rules", default="portal_suite/password_rules.json")
    parser.add_argument("--r2-prefix", default=os.getenv("R2_OBJECT_PREFIX", DEFAULT_R2_PREFIX))
    parser.add_argument("--sync-r2", action="store_true")
    parser.add_argument("--force-upload", action="store_true")
    parser.add_argument(
        "--storage-limit-gb",
        type=float,
        default=DEFAULT_STORAGE_LIMIT_GIB,
        help="Dormant quota used only with --enable-pdf-cleanup. 0 disables even when cleanup is enabled.",
    )
    parser.add_argument(
        "--enable-pdf-cleanup",
        action="store_true",
        help="Opt in to quota-based catalog archiving and deferred R2 PDF deletion. Default: disabled.",
    )
    parser.add_argument("--retirements", type=Path, help="Verified private retirement inventory retained between publishing steps")
    args = parser.parse_args()

    try:
        if args.days < 0:
            raise ValueError("--days must be 0 or greater")
        storage_limit_bytes = storage_cleanup_limit_bytes(
            args.storage_limit_gb,
            args.enable_pdf_cleanup,
        )
        # Validate once before Dropbox discovery or any possible R2 upload,
        # then pass only the normalized prefix through the rest of the run.
        args.r2_prefix = validated_catalog_r2_prefix(args.r2_prefix)

        root = source_root(args.dropbox_root)
        catalog_path = Path(args.catalog_path)
        password_rules = load_password_rules(Path(args.password_rules))
        old_catalog = load_json(catalog_path, {"schema_version": 1, "items": []})
        now = bjt_now()

        token = dropbox_access_token()
        folders = choose_date_folders(token, root, args.days)
        folder_names = ", ".join(str(folder.get("name")) for folder in folders)
        log(f"Scanning Dropbox date folders: {folder_names}")

        current, download_paths = collect_current_reports(token, root, folders, password_rules, args.r2_prefix)
        previous = json.loads(args.retirements.read_bytes()) if args.retirements else {}
        old_catalog, current, blocked = exclude_retired_from_sync(old_catalog, current, previous)
        download_paths = {rid: value for rid, value in download_paths.items() if rid not in blocked}
        if args.retirements:
            write_json(args.retirements, {"retired_report_ids": sorted(blocked),
                                         "member_only_blog_slugs": previous.get("member_only_blog_slugs", []),
                                         "retired_chart_ids": previous.get("retired_chart_ids", [])})
        catalog = merge_catalog(old_catalog, current, root, now)
        pruned_items, size_before, size_after = apply_storage_limit(catalog, storage_limit_bytes, now)
        log(
            f"Catalog PDF size: {size_after} bytes after storage check "
            f"(before {size_before}, limit {storage_limit_bytes})"
        )
        if pruned_items:
            pruned_dates = ", ".join(sorted({str(item.get("date_folder") or "") for item in pruned_items}, key=parse_date_sort_value))
            log(f"Archived PDF storage for {len(pruned_items)} old reports from dates: {pruned_dates}")
            log("Physical R2 deletion is deferred until a later run confirms the catalog already marks these PDFs unavailable")

        uploaded = 0
        inspected = 0
        if args.sync_r2:
            uploaded, inspected = sync_current_reports_to_r2(
                catalog=catalog,
                current_ids=set(current.keys()),
                download_paths=download_paths,
                token=token,
                force_upload=args.force_upload,
                r2_prefix=args.r2_prefix,
            )

        delete_result = R2DeleteResult(frozenset(), {})
        active_prune_ids = {
            str(item.get("id") or "")
            for item in pruned_items
            if item.get("id")
        }
        delete_candidates = (
            previously_archived_prune_candidates(old_catalog, catalog, active_prune_ids)
            if args.enable_pdf_cleanup
            else []
        )
        if delete_candidates:
            if args.sync_r2:
                delete_result = prune_r2_objects_for_items(delete_candidates, args.r2_prefix)
                deleted_ids = {
                    str(item.get("id") or "")
                    for item in delete_candidates
                    if catalog_r2_delete_key(item, args.r2_prefix) in delete_result.deleted_keys
                }
                for item in catalog.get("items", []):
                    if isinstance(item, dict) and str(item.get("id") or "") in deleted_ids:
                        item["pdf_object_deleted"] = True
                        item.pop("pdf_delete_pending", None)
            else:
                log("Skipping deferred R2 deletion because --sync-r2 is not enabled")

        # The repository is public. Storage quotas, aggregate usage, pruning
        # history and the Dropbox root are operational details, so persist only
        # the report records needed by the next run and the site build.
        for internal_key in ("dropbox_root", "total_size_bytes", "storage_limit_bytes", "storage"):
            catalog.pop(internal_key, None)
        for item in catalog.get("items", []):
            if not isinstance(item, dict):
                continue
            for internal_key in ("present_in_latest_scan", "pdf_archived_at_bjt", "archive_reason"):
                item.pop(internal_key, None)
        write_json(catalog_path, catalog)
        write_github_output("catalog_path", str(catalog_path))
        write_github_output("item_count", str(catalog.get("item_count", 0)))
        write_github_output("seen_count", str(len(current)))
        write_github_output("uploaded_count", str(uploaded))
        write_github_output("metadata_inspected_count", str(inspected))
        write_github_output("r2_deleted_count", str(delete_result.deleted_count))
        write_github_output("r2_delete_failed_count", str(len(delete_result.failed_keys)))
        log(f"Wrote {catalog_path}: {catalog.get('item_count', 0)} total reports, {len(current)} seen, {uploaded} uploaded, {inspected} metadata inspected")
        return 0
    except Exception as exc:
        print(f"Catalog sync failed: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
