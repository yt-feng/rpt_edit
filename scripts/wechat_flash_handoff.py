"""Move Flash receipts and their original exhibits alongside a public artifact using private R2."""
from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import tempfile
from pathlib import Path

from private_workflow_handoff import download_directory, upload_directory

from wechat_flash_receipt import RECEIPT, load_receipt

MARKER = "wechat_flash_handoff.sha256"
KEY_PREFIX = "_private-workflow-handoff/wechat-flash/v1"


def inventory(root: Path):
    files = {}
    identity = hashlib.sha256()
    for receipt in sorted(root.rglob(RECEIPT)):
        if receipt.resolve() != receipt:
            raise ValueError("Symlinked Flash receipt")
        reading = load_receipt(receipt.parent)
        paths = {receipt: hashlib.sha256(receipt.read_bytes()).hexdigest()}
        for row in reading["figures"]:
            paths[receipt.parent / row["path"]] = row["source_sha256"]
        for file, checksum in sorted(paths.items()):
            rel = file.relative_to(root)
            identity.update(rel.as_posix().encode() + b"\0" + checksum.encode() + b"\0")
            files[rel] = file
    return identity.hexdigest(), files


def copy_files(files, destination):
    # The receipt is the commit point for the original exhibits it references.
    for rel, source in sorted(files.items(), key=lambda pair: pair[0].name == RECEIPT):
        target = destination / rel
        if target.resolve() != target:
            raise ValueError("Private handoff destination traverses a symlink")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            temp_path = Path(tmp.name)
        try:
            shutil.copyfile(source, temp_path)
            temp_path.replace(target)
        finally:
            temp_path.unlink(missing_ok=True)


def transfer(root, action, *, client=None, bucket=None):
    root = Path(root).resolve()
    marker = root / MARKER
    if marker.is_symlink():
        raise ValueError("Invalid private Flash handoff marker")
    if action == "save":
        digest, files = inventory(root)
        if files:
            with tempfile.TemporaryDirectory() as temp:
                copy_files(files, Path(temp).resolve())
                upload_directory(Path(temp), f"{KEY_PREFIX}/{digest}.tar.gz", client=client, bucket=bucket)
            marker.write_text(digest + "\n", encoding="ascii")
        return
    if action != "restore":
        raise ValueError("Invalid private handoff action")
    # Older public artifacts contain no marker. A reused self-hosted workspace
    # can still hold receipts from a previous job for the same date.
    if not marker.is_file():
        for stale in root.rglob(RECEIPT):
            stale.unlink()
        return
    digest = marker.read_text(encoding="ascii").strip()
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid private Flash handoff checksum")
    with tempfile.TemporaryDirectory() as temp:
        staged = Path(temp).resolve()
        download_directory(f"{KEY_PREFIX}/{digest}.tar.gz", staged, client=client, bucket=bucket)
        actual, files = inventory(staged)
        if not files or actual != digest:
            raise ValueError("Private Flash inventory differs from public artifact")
        if any(not (root / rel.parent).is_dir() for rel in files if rel.name == RECEIPT):
            raise ValueError("Private Flash article is missing from public artifact")
        for stale in root.rglob(RECEIPT):
            if stale.relative_to(root) not in files:
                stale.unlink()
        copy_files(files, root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["save", "restore"])
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    transfer(args.root, args.action)
