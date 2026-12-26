#!/usr/bin/env python3
"""Publish one verified MP4 per Beijing day in a dedicated operations folder."""

from __future__ import annotations

import argparse
import contextlib
from datetime import date
import io
import json
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

import requests

from sync_ops_videos_to_jianguoyun import (
    DAV, UPLOAD_RETRYABLE_STATUSES, WebDavTarget, build_webdav_target, require_env,
)

CATEGORY = "KC 研报解读"
PROPFIND = b"""<d:propfind xmlns:d="DAV:"><d:prop>
<d:resourcetype/><d:getcontentlength/></d:prop></d:propfind>"""


class DeliveryError(Exception):
    """Only fixed, non-sensitive error labels may be logged."""


def file_name(day: str, metadata: dict) -> str:
    def clean(value: str, limit: int) -> str:
        text = unicodedata.normalize("NFKC", value)
        text = "".join(c if c.isprintable() else " " for c in text)
        # Preserve numeric units in display names without inserting URL escapes.
        text = re.sub(r"(?<=\d) *%", "％", text)
        text = re.sub(r'[\\/:*?"<>|%#&+]+', " ", text)
        return " ".join(text.split()).encode()[:limit].decode(errors="ignore").strip(" ._-")

    source = clean(metadata["institution"], 42)
    title = clean(metadata.get("title_zh") or "", 150) or clean(metadata["title"], 150)
    if not source or not title:
        raise DeliveryError("metadata")
    return f"{day}_{source}_{title}.mp4"


def current(target: WebDavTarget, folder: list[str]) -> tuple[str, int] | None:
    """Return the sole complete MP4. Treat ambiguous listings as errors."""
    url = target.url([*target.root_parts, *folder])
    response = target.session.request(
        "PROPFIND", url, headers={"Depth": "1", "Content-Type": "application/xml"},
        data=PROPFIND, timeout=(15, 60), allow_redirects=False,
    )
    if response.status_code == 404:
        return None
    if response.status_code != 207:
        raise DeliveryError("listing")
    listing = ET.fromstring(response.content)
    expected = unquote(urlsplit(url).path).rstrip("/")
    found_self = False
    result = None
    for entry in listing.findall(f"{DAV}response"):
        href = entry.findtext(f"{DAV}href") or ""
        path = unquote(urlsplit(href).path, errors="strict").rstrip("/")
        valid = [
            ps.find(f"{DAV}prop") for ps in entry.findall(f"{DAV}propstat")
            if re.search(r"\s2\d\d(?:\s|$)", ps.findtext(f"{DAV}status") or "")
        ]
        props = [p for p in valid if p is not None]
        if not props:
            raise DeliveryError("listing-entry")
        collection = any(p.find(f"{DAV}resourcetype/{DAV}collection") is not None for p in props)
        if path == expected and collection:
            found_self = True
            continue
        parent, _, name = path.rpartition("/")
        if parent != expected or not name:
            raise DeliveryError("listing-path")
        if not name.lower().endswith(".mp4"):
            continue
        lengths = [p.findtext(f"{DAV}getcontentlength") for p in props]
        if collection or result is not None:
            raise DeliveryError("ambiguous-delivery")
        sizes = [s.strip() for s in lengths if s is not None]
        if len(sizes) != 1 or not sizes[0].isdigit() or int(sizes[0]) <= 0:
            raise DeliveryError("invalid-size")
        result = (name, int(sizes[0]))
    if not found_self:
        raise DeliveryError("unconfirmed-folder")
    return result


def publish(target: WebDavTarget, folder: list[str], video: Path, name: str) -> tuple[str, int]:
    """The workflow serializes deliveries. An interrupted PUT can never expose an MP4."""
    size = video.stat().st_size
    if size <= 0:
        raise DeliveryError("empty-video")
    target.ensure_collection(folder)
    staged = [*folder, "daily-commentary.upload"]
    # The shared client's retry logs include paths. Keep those out of public logs.
    with contextlib.redirect_stdout(io.StringIO()):
        target.upload(video, staged)
    if not target.has_same_size(staged, size):
        raise DeliveryError("staging-verification")
    source = target.url([*target.root_parts, *staged])
    destination = target.url([*target.root_parts, *folder, name])
    for attempt in range(3):
        existing = current(target, folder)
        if existing:
            if existing != (name, size):
                raise DeliveryError("conflicting-delivery")
            return existing
        try:
            moved = target.session.request(
                "MOVE", source, headers={"Destination": destination, "Overwrite": "F"},
                timeout=(15, 120), allow_redirects=False,
            )
        except requests.RequestException:
            # A lost response may follow a successful move. Read back before retry.
            pass
        else:
            if moved.status_code in (200, 201, 204, 404, 412):
                break
            if moved.status_code not in UPLOAD_RETRYABLE_STATUSES:
                raise DeliveryError("move")
        if attempt < 2:
            time.sleep(2 ** attempt)
    for attempt in range(3):
        result = current(target, folder)
        if result == (name, size):
            return result
        if result or attempt == 2:
            raise DeliveryError("final-verification")
        time.sleep(2 ** attempt)
    raise DeliveryError("final-verification")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("check", "upload"):
        sub = commands.add_parser(command)
        sub.add_argument("--day", required=True)
        if command == "upload":
            sub.add_argument("--video", type=Path, required=True)
            sub.add_argument("--metadata", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if date.fromisoformat(args.day).isoformat() != args.day:
            raise DeliveryError("date")
        root = require_env("JIANGUOYUN_REMOTE_ROOT")
        if not root.strip("/") or any(p in {"", ".", ".."} for p in root.strip("/").split("/")):
            raise DeliveryError("root")
        target = build_webdav_target(argparse.Namespace(remote_root=root))
        folder = [args.day, CATEGORY]
        result = current(target, folder)
        if args.command == "upload":
            metadata = json.loads(args.metadata.read_text(encoding="utf-8"))
            name = file_name(args.day, metadata)
            if result is not None:
                if result != (name, args.video.stat().st_size):
                    raise DeliveryError("conflicting-delivery")
            else:
                result = publish(target, folder, args.video, name)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
                print(f"delivered={'true' if result else 'false'}", file=stream)
        print(f"files={int(bool(result))} bytes={result[1] if result else 0}")
        return 0
    except Exception as exc:
        # Library exceptions can include request URLs, paths and response content.
        code = str(exc) if isinstance(exc, DeliveryError) else type(exc).__name__
        print(f"Delivery failed ({code})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
