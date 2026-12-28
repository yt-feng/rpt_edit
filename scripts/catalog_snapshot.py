"""Publish a small validated snapshot and restore its recent partitions privately."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys

PREFIX = "_analytics/catalog-snapshots/v1"
CURRENT = PREFIX + "/current.json"
LIMIT = 16 * 1024 * 1024
KEEP = 3


def check(ok):
    if not ok:
        raise ValueError("Invalid catalog snapshot")


def day(value):
    check(isinstance(value, str) and re.fullmatch(r"(?:[0-9]{6}|[0-9]{8})", value))
    return datetime.strptime(value, "%y%m%d" if len(value) == 6 else "%Y%m%d")


def validate(label, files):
    day(label)
    check(isinstance(files, dict) and 1 < len(files) <= 512)
    check(all(isinstance(text, str) and text.strip() for text in files.values()))
    info = json.loads(files["summary.json"])
    check(isinstance(info, dict) and "dropbox_root" not in info)
    check(info["date_order"][0] == label)
    banks = info["banks"]
    check(isinstance(banks, dict) and len(banks) + 1 == len(files))
    for key, meta in banks.items():
        check(isinstance(key, str) and re.fullmatch(r"[0-9A-Za-z_-]{1,80}", key))
        text = files[key + ".txt"]
        count = sum(line.startswith("【") and line.endswith("】") for line in text.splitlines())
        check(0 < count == meta["report_count"])


def read_folder(folder):
    check(folder.is_dir() and not folder.is_symlink())
    day(folder.name)
    files = {}
    for path in folder.iterdir():
        check(path.is_file() and not path.is_symlink() and path.stat().st_size <= LIMIT)
        files[path.name] = path.read_text(encoding="utf-8")
    info = json.loads(files["summary.json"])
    info.pop("dropbox_root", None)
    files["summary.json"] = json.dumps(info, ensure_ascii=False, indent=2)
    validate(folder.name, files)
    return files


def encode(groups):
    check(isinstance(groups, dict) and 0 < len(groups) <= KEEP)
    for label, files in groups.items():
        validate(label, files)
    data = json.dumps(groups, ensure_ascii=False, sort_keys=True).encode()
    check(len(data) <= LIMIT)
    return data


def fetch(client, bucket, key):
    try:
        result = client.get_object(Bucket=bucket, Key=key)
    except client.exceptions.NoSuchKey:
        return None
    stream = result["Body"]
    try:
        data = stream.read(LIMIT + 1)
    finally:
        stream.close()
    check(0 < len(data) <= LIMIT)
    return data


def read_current(client, bucket):
    data = fetch(client, bucket, CURRENT)
    if data is None:
        return None
    groups = json.loads(data)
    check(encode(groups) == data)
    return groups


def put_verified(client, bucket, key, data):
    client.put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/json",
                      CacheControl="private, no-store")
    check(fetch(client, bucket, key) == data)


def publish(client, bucket, folder, seed):
    result = read_folder(folder)
    groups = read_current(client, bucket)
    if groups is None:
        groups = {}
        if seed.is_dir():
            for path in sorted(seed.iterdir()):
                if not re.fullmatch(r"[0-9]{6}|[0-9]{8}", path.name):
                    continue
                files = read_folder(path)
                put_verified(client, bucket, PREFIX + "/history/" + path.name + ".json",
                             encode({path.name: files}))
                groups[path.name] = files
    check(not groups or day(folder.name) >= max(map(day, groups)))
    groups[folder.name] = result
    latest = sorted(groups, key=day, reverse=True)[:KEEP]
    current = {label: groups[label] for label in latest}
    put_verified(client, bucket, PREFIX + "/history/" + folder.name + ".json",
                 encode({folder.name: result}))
    put_verified(client, bucket, CURRENT, encode(current))
    check(read_current(client, bucket) == current)


def restore(client, bucket, root):
    groups = read_current(client, bucket)
    if groups is None:
        # During the first deployment the existing source is still available.
        check(root.is_dir() and not root.is_symlink())
        seeds = list(root.glob("*/summary.json"))
        check(seeds)
        for path in seeds:
            read_folder(path.parent)
        return "bootstrap"
    check(not root.is_symlink())
    scratch = root.with_name(root.name + ".incoming")
    scratch.mkdir(parents=True, exist_ok=False)
    for label, files in groups.items():
        directory = scratch / label
        directory.mkdir()
        for name, text in files.items():
            (directory / name).write_text(text, encoding="utf-8")
        check(read_folder(directory) == files)
    if root.exists():
        backup = root.with_name(root.name + ".prior")
        check(root.is_dir() and not backup.exists())
        root.rename(backup)
    scratch.rename(root)
    return "verified"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("publish", "restore"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    try:
        from portal_suite_catalog import build_r2_client
        client = build_r2_client()
        bucket = os.environ["R2_BUCKET"]
        if args.action == "publish":
            check(args.source is not None)
            publish(client, bucket, args.source, args.root)
            print("Private snapshot readback verified.")
        else:
            print("Snapshot restore: " + restore(client, bucket, args.root))
    except Exception as exc:
        print("Snapshot operation failed: " + type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
