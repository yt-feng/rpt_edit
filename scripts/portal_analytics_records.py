"""Private analytics source reader for legacy objects and mirrored event batches."""

from __future__ import annotations

import json
from typing import Any, Iterable

BATCH_SCHEMA = "portal-analytics-batch-v1"
MAX_OBJECT_BYTES = 512 * 1024


def decode_analytics_records(body: bytes) -> list[dict[str, Any]]:
    """Reject an entire broken envelope so its mirror can supply every event."""
    if not body or len(body) > MAX_OBJECT_BYTES:
        raise ValueError("Invalid analytics object size")
    value = json.loads(body.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Invalid analytics object")
    packed = value.get("schema") == BATCH_SCHEMA
    if not packed and "events" in value:
        raise ValueError("Unsupported analytics envelope")
    rows = value.get("events") if packed else [value]
    if not isinstance(rows, list) or not rows:
        raise ValueError("Empty analytics batch")
    for row in rows:
        if (not isinstance(row, dict) or "events" in row
                or not isinstance(row.get("type"), str) or not row["type"].strip()
                or (packed and (not isinstance(row.get("id"), str) or not row["id"].strip()))):
            raise ValueError("Invalid analytics event")
    if packed and (len(rows) > 10 or len({row["id"] for row in rows}) != len(rows)):
        raise ValueError("Invalid analytics batch count or duplicate ID")
    return rows


def read_bounded_object(client: Any, bucket: str, key: str, limit: int) -> bytes:
    stream = client.get_object(Bucket=bucket, Key=key)["Body"]
    try:
        data = stream.read(limit + 1)
    finally:
        stream.close()
    if len(data) > limit:
        raise ValueError("Oversize private object")
    return data


def read_analytics_records(client: Any, bucket: str, keys: Iterable[str]) -> list[dict[str, Any]] | None:
    for key in keys:
        try:
            return decode_analytics_records(read_bounded_object(client, bucket, key, MAX_OBJECT_BYTES))
        except Exception:  # Retry an alternate copy for a missing, unreadable or malformed object.
            continue
    return None
