"""Keep release inputs in private storage. Publish only bounded run receipts.

Approval jobs without storage access can verify commitments to the version
they are approving. The deployment and recovery readers verify the entire
archive against the exact run and attempt before using any member.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import zipfile

import private_workflow_handoff as handoff
from r2_transport import read_r2_into

RECEIPT = "evidence-receipt.json"
LIMIT = 512 * 1024 * 1024
EXPANDED = 4 * 1024**3
CATEGORIES = ("validation", "diagnostics")
DIAGNOSTICS = (
    "title-translation-diagnostics.json", "locale-preflight-diagnostics.json",
    "locale-full-diagnostics*.json", "chinese-parity.json", "chinese-performance.json",
    "chinese-source-performance.json", "locale-retention.json",
    "locale-retention-active-manifest.json", "chinese-locale-source.json",
)


def require(ok):
    if not ok:
        raise ValueError("Invalid release evidence")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def version(kind, source):
    """Export no source strings, paths or settings outside the fixed schema."""
    require(source.get("schema_version") == 1)
    result = {"schema_version": 1}
    if kind in ("shadow-preview", "shadow-http-audit"):
        names = ("release_id", "tree_sha256")
        if kind == "shadow-preview":
            for name in ("worker_name", "preview_url"):
                result[name] = fingerprint(source[name])
        else:
            result["base_url"] = fingerprint(source["base_url"])
            require(type(source["sample_count"]) is int and 18 <= source["sample_count"] <= 10**8)
            result["sample_count"] = source["sample_count"]
    else:
        require(source["operation"] in ("migrate", "rehearse", "locale-shadow"))
        result["operation"] = source["operation"]
        names = ("commit_sha", "static_tree_sha256")
        if kind == "multilingual-review-identity":
            require(isinstance(source["index_policy"], dict))
            result["index_policy"] = {"digest": fingerprint(source["index_policy"])}
            names += ("index_policy_sha256", "chinese_parity_sha256")
        else:
            require(kind == "extended-locale-review-identity")
            names += ("source_generation",)
            for name in ("locales", "candidate_ids"):
                result[name] = fingerprint(source[name])
            n = source["pages_per_locale"]
            require(type(n) is int and 0 < n <= 10**8)
            result["pages_per_locale"] = n
    for name in names:
        size = {"commit_sha": 40, "release_id": 32}.get(name, 64)
        require(re.fullmatch("[0-9a-f]{%d}" % size, source[name]))
        result[name] = source[name]
    return result


def location(record, kind, run, attempt):
    require(kind in CATEGORIES and type(record) is dict)
    require(set(record) == {"schema", "kind", "run", "attempt", "bytes", "sha256"})
    require(record["schema"] == "private-evidence-v1" and record["kind"] == kind)
    for name, value in (("run", run), ("attempt", attempt)):
        require(re.fullmatch("[1-9][0-9]{0,19}", str(value)) and record[name] == str(value))
    require(type(record["bytes"]) is int and 0 < record["bytes"] <= LIMIT)
    require(re.fullmatch("[a-f0-9]{64}", record["sha256"]))
    return f"_private-workflow-handoff/release/{run}/{attempt}/{kind}/{record['sha256']}.zip"


def safe_files(archive):
    files = archive.infolist()
    require(0 < len(files) <= 1024 and sum(f.file_size for f in files) <= EXPANDED)
    seen = set()
    for f in files:
        path = PurePosixPath(f.filename)
        require(path.parts and not path.is_absolute() and str(path) == f.filename)
        require(".." not in path.parts and "\\" not in f.filename and not f.is_dir())
        require(not stat.S_ISLNK(f.external_attr >> 16))
        require(f.filename not in seen and f.filename != RECEIPT)
        seen.add(f.filename)
    return files


def fetch(record, kind, run, attempt, target, client, bucket):
    key = location(record, kind, run, attempt)
    def reset():
        target.seek(0)
        target.truncate()

    length = read_r2_into(client, bucket, key, maximum=record["bytes"],
                          write=target.write, reset=reset, require_content_length=True)
    require(length == record["bytes"])
    target.seek(0)
    require(hashlib.file_digest(target, "sha256").hexdigest() == record["sha256"])
    target.seek(0)


def write_json(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as out:
        json.dump(record, out, sort_keys=True)


def pack(source, public, kind, run, attempt, client, bucket):
    require(kind in CATEGORIES and not source.is_symlink() and source.is_dir() and not public.exists())
    paths = (sorted(file for pattern in DIAGNOSTICS for file in source.glob(pattern))
             if kind == "diagnostics" else sorted(source.rglob("*")))
    require(paths and all(not file.is_symlink() for file in paths))
    proofs = {}
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "evidence.zip"
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as out:
            for file in paths:
                if file.is_dir():
                    continue
                require(file.is_file() and file.stat().st_size <= EXPANDED)
                out.write(file, file.relative_to(source).as_posix())
        with zipfile.ZipFile(archive) as bundle:
            safe_files(bundle)
            if kind == "validation":
                for key in ("multilingual-review-identity", "extended-locale-review-identity",
                            "shadow-preview", "shadow-http-audit"):
                    name = f"candidate/{key}.json"
                    if name in bundle.namelist():
                        require(bundle.getinfo(name).file_size < 2**23)
                        proofs[name] = version(key, json.loads(bundle.read(name)))
        with archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        record = dict(schema="private-evidence-v1", kind=kind, run=str(run), attempt=str(attempt),
                      bytes=archive.stat().st_size, sha256=digest)
        key = location(record, kind, run, attempt)
        client.upload_file(str(archive), bucket, key,
                           ExtraArgs={"ContentType": "application/zip", "CacheControl": "private, no-store"})
        with tempfile.TemporaryFile() as copy:
            fetch(record, kind, run, attempt, copy, client, bucket)
        for name, info in proofs.items():
            write_json(public / name, info)
        write_json(public / RECEIPT, record)


def restore(target, kind, run, attempt, client, bucket, *, legacy=False):
    receipt = target / RECEIPT
    if legacy and not receipt.exists():
        # The optional cross-run regression reader also handles old plain archives.
        require((target / ("candidate/data/i18n/manifest.json" if kind == "validation"
                           else "locale-full-diagnostics.json")).is_file())
        return
    require(not target.is_symlink() and not receipt.is_symlink() and receipt.stat().st_size <= 1024)
    record = json.loads(receipt.read_bytes())
    with tempfile.TemporaryFile() as data:
        fetch(record, kind, run, attempt, data, client, bucket)
        with zipfile.ZipFile(data) as archive, tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            files = safe_files(archive)
            for f in files:
                dst = Path(tmp) / f.filename
                dst.parent.mkdir(exist_ok=True, parents=True)
                with archive.open(f) as src, dst.open("xb") as out:
                    shutil.copyfileobj(src, out)
            # Only replace the small commitments produced for credential-free review.
            allowed = {RECEIPT}
            for key in ("multilingual-review-identity", "extended-locale-review-identity",
                        "shadow-preview", "shadow-http-audit"):
                name = f"candidate/{key}.json"
                if kind == "validation" and (Path(tmp) / name).exists():
                    expected = version(key, json.loads((Path(tmp) / name).read_bytes()))
                    require(json.loads((target / name).read_bytes()) == expected)
                    allowed.add(name)
            require(all(not p.is_symlink() and (p.is_dir() or p.relative_to(target).as_posix() in allowed)
                        for p in target.rglob("*")))
            for f in files:
                dst = target / f.filename
                dst.parent.mkdir(parents=True, exist_ok=True)
                (Path(tmp) / f.filename).replace(dst)


def diagnostic_payload(data, run, attempt, *, client=None, bucket=None):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if RECEIPT not in archive.namelist():
            return data
        require(archive.namelist() == [RECEIPT] and archive.getinfo(RECEIPT).file_size <= 1024)
        record = json.loads(archive.read(RECEIPT))
    with tempfile.TemporaryFile() as payload:
        fetch(record, "diagnostics", run, attempt, payload,
              client or handoff.build_r2_client(), bucket or handoff.r2_bucket())
        return payload.read()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("pack", "restore", "regression"))
    parser.add_argument("kind", choices=CATEGORIES)
    parser.add_argument("root", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--run", default=os.environ.get("GITHUB_RUN_ID"))
    parser.add_argument("--attempt", default=os.environ.get("GITHUB_RUN_ATTEMPT"))
    args = parser.parse_args()
    client, bucket = handoff.build_r2_client(), handoff.r2_bucket()
    if args.action == "pack":
        pack(args.root, args.receipt, args.kind, args.run, args.attempt, client, bucket)
    else:
        restore(args.root, args.kind, args.run, args.attempt, client, bucket, legacy=args.action == "regression")
    print("Private evidence verified")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Private evidence could not be verified") from None
