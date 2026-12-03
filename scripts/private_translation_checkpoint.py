#!/usr/bin/env python3
"""Persist report translation/editorial memo files in the existing private R2 bucket."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

from private_workflow_handoff import download_directory, upload_directory


def checkpoint_key(scope: str, date_folder: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", scope):
        raise ValueError("Invalid translation checkpoint scope")
    if not re.fullmatch(r"\d{6,8}", date_folder):
        raise ValueError("Translation checkpoint date must contain 6 to 8 digits")
    return f"_workflow-cache/report-translation/v1/{scope}/{date_folder}.tar.gz"


def restore(directory: Path, key: str) -> bool:
    try:
        download_directory(key, directory)
    except Exception as error:
        code = str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))
        if code not in {"NoSuchKey", "404", "NotFound"}:
            raise
        print("No previous private translation checkpoint; starting with an empty memo.")
        directory.mkdir(parents=True, exist_ok=True)
        return False
    return True


def save(directory: Path, key: str) -> bool:
    if not directory.is_dir() or not any(directory.rglob("*.json")):
        print("No completed translation/editorial rows to checkpoint.")
        return False
    upload_directory(directory, key)
    return True


def render_with_checkpoints(directory, key, command):
    """Bound lost work on a disconnected runner. Final save remains mandatory in Actions."""
    with subprocess.Popen(command) as render:
        while True:
            try:
                return render.wait(timeout=900)
            except subprocess.TimeoutExpired:
                try:
                    save(directory, key)
                except Exception as error:
                    print(f"::warning::Periodic translation checkpoint failed ({type(error).__name__})", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("restore", "save", "render"))
    parser.add_argument("--optional-seed", action="store_true")
    parser.add_argument("--render-args", nargs=argparse.REMAINDER)
    parser.add_argument("--seed-scope", default="", help="Require the original group checkpoint on first report resume")
    parser.add_argument("--scope", required=True)
    parser.add_argument("--date-folder", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    key = checkpoint_key(args.scope, args.date_folder)
    if args.command == "restore":
        if not restore(args.directory, key) and args.seed_scope:
            seed_key = checkpoint_key(args.seed_scope, args.date_folder)
            if args.optional_seed:
                restore(args.directory, seed_key)
            else:
                download_directory(seed_key, args.directory)
    elif args.command == "render":
        if not args.render_args:
            parser.error("render requires --render-args")
        command = [sys.executable, str(Path(__file__).with_name("build_portal_translated_reports.py")), *args.render_args]
        return render_with_checkpoints(args.directory, key, command)
    else:
        save(args.directory, key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
