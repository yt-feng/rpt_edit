"""Move resumable long-report translation memos through private R2 storage."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from portal_translation_shards import load_plan
from private_translation_checkpoint import checkpoint_key, restore as restore_seed
from private_workflow_handoff import download_directory, upload_directory
from report_extraction_source import ExtractionSource


# Only the translator's atomically published memos belong here. Exclude scratch
# files, editorial drafts and any unrelated report namespaces in a seed cache.
MEMO = re.compile(r"(?:[a-f0-9]{2}/[a-f0-9]{64}|retained-lines/[a-f0-9]{64}/[1-9][0-9]*)\.json")


def memo_root(record):
    extraction = ExtractionSource(Path(record.get("source_markdown", "source_mineru.md")),
        record.get("source_method", "mineru"), record["source_sha256"], record.get("source_provenance_sha256"))
    return Path(extraction.cache_namespace()) / "hymt"


def part_key(plan, report, parts, part):
    if not (1 <= report <= len(plan["reports"]) and 1 <= parts <= 256 and 0 <= part < parts):
        raise ValueError("Invalid report or part coordinates")
    return (f"_workflow-cache/report-translation-parts/v1/{plan['plan_sha256']}/"
            f"report-{report}/parts-{parts}/{part}.tar.gz")


def memos(directory, root):
    base = directory / root
    for path in base.rglob("*.json"):
        relative = path.relative_to(base).as_posix()
        if MEMO.fullmatch(relative):
            if path.resolve() != directory.resolve() / root / relative:
                raise ValueError("Unexpected symlink in translation cache")
            yield path.relative_to(directory), path


def inventory(directory, root):
    result = {}
    for relative, path in memos(directory, root):
        data = path.read_bytes()
        if not isinstance(json.loads(data), dict):
            raise ValueError("Invalid translation memo")
        result[relative.as_posix()] = hashlib.sha256(data).hexdigest()
    return result


def save(directory, root, key, complete):
    if not directory.is_dir():
        raise ValueError("Missing translation cache directory")
    # Snapshot before hashing. The translator may still be adding memos during
    # a periodic save. The receipt and all its files travel in one R2 object.
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp)
        for relative, path in memos(directory, root):
            target = archive / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        receipt = dict(key=key, complete=complete, files=inventory(archive, root))
        (archive / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        upload_directory(archive, key)


def collect(directory, root, keys, *, require_complete):
    # Verify the entire set before installing a single memo. Existing entries
    # take priority, then the lowest part number. Identical source fragments
    # can occur on many lines and have distinct creation times. The normal
    # renderer still checks memo identity and translation quality on every hit.
    selected = {}
    complete = False
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        for index, key in enumerate(keys):
            archive = Path(temp) / str(index)
            try:
                download_directory(key, archive)
            except Exception as error:
                code = str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))
                if require_complete or code not in {"404", "NoSuchKey", "NotFound"}:
                    raise
                print("No previous private part checkpoint")
                return False
            receipt = json.loads((archive / "receipt.json").read_text(encoding="utf-8"))
            if not isinstance(receipt, dict):
                raise ValueError("Invalid private translation part receipt")
            complete = receipt.get("complete")
            if (receipt.get("key") != key or type(complete) is not bool
                    or receipt.get("files") != inventory(archive, root)):
                raise ValueError("Invalid private translation part receipt")
            if require_complete and not complete:
                raise ValueError("Translation part has only a checkpoint")
            for relative in receipt["files"]:
                selected.setdefault(relative, archive / relative)
        installed = install(directory, selected.items())
        print(f"Verified {len(keys)} private translation parts, installed {installed} new memos")
    return complete


def install(directory, entries):
    installed = 0
    for relative, path in entries:
        target = directory / relative
        if target.resolve() != directory.resolve() / relative:
            raise ValueError("Unexpected symlink in translation destination")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(path, target)
            installed += 1
        except FileExistsError:
            if not target.is_file():
                raise
    return installed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("restore", "save", "finish", "merge"))
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--report", type=int, required=True)
    parser.add_argument("--parts", type=int, required=True)
    parser.add_argument("--part", type=int)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--seed-scope", default="", help="Also restore an existing whole-report checkpoint")
    args = parser.parse_args(argv)
    if args.seed_scope and args.command != "restore":
        parser.error("--seed-scope only applies to restore")
    merge = args.command == "merge"
    if merge != (args.part is None):
        parser.error("Supply --part for restore, save and finish only")
    plan = load_plan(args.plan)
    if not 1 <= args.parts <= 256:
        parser.error("--parts must be in 1..256")
    indices = range(args.parts) if merge else [args.part]
    keys = [part_key(plan, args.report, args.parts, i) for i in indices]
    root = memo_root(plan["reports"][args.report - 1])
    if args.command in ("save", "finish"):
        save(args.directory, root, keys[0], args.command == "finish")
    else:
        complete = collect(args.directory, root, keys, require_complete=merge)
        if args.seed_scope:
            key = checkpoint_key(args.seed_scope, plan["date_folder"])
            with tempfile.TemporaryDirectory(dir=args.directory) as temp:
                seed = Path(temp) / "seed"
                if restore_seed(seed, key):
                    count = install(args.directory, memos(seed, root))
                    print(f"Reused {count} additional whole-report memos")
        if not merge and os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"complete={str(complete).lower()}", file=output)


if __name__ == "__main__":
    main()
