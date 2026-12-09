#!/usr/bin/env python3
"""Restore verified Worker-only inputs when a locale release reuses Chinese data."""
import argparse
import hashlib
import json
from pathlib import Path

from portal_report_visibility import member_only_report, retirement_floor, filtered_runtime_inputs
from portal_suite_catalog import build_r2_client
from publish_static_slot import DEFAULT_RUNTIME_PATHS, runtime_manifest_key, valid_runtime_manifest
from r2_transport import read_r2_bytes
import os


def restore(client, bucket, release, destination, public_root):
    if destination.resolve().is_relative_to(public_root.resolve()):
        raise ValueError("Private runtime must remain outside the site")
    raw = read_r2_bytes(client, bucket, runtime_manifest_key(release), maximum=1024 * 1024)
    manifest = valid_runtime_manifest(json.loads(raw), release)
    if not manifest:
        raise ValueError("Cannot verify previous private runtime manifest")
    for relative in DEFAULT_RUNTIME_PATHS:
        name = Path(relative).name
        descriptor = manifest["files"][name]
        public = descriptor.get("public_projection", descriptor)
        local = public_root / relative
        with local.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if local.stat().st_size != public["size"] or digest != public["sha256"]:
            raise ValueError(f"Restored public file differs from immutable runtime projection: {name}")
        data = read_r2_bytes(client, bucket, manifest["prefix"] + name, maximum=max(1, descriptor["size"]))
        if len(data) != descriptor["size"] or hashlib.sha256(data).hexdigest() != descriptor["sha256"]:
            raise ValueError(f"Private runtime body differs from its immutable manifest: {name}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if name == "catalog.json":
            catalog = json.loads(data)
            if any(member_only_report(row) for row in json.loads(local.read_bytes())["items"]):
                raise ValueError("A catalog publication must first apply the current report policy")
    runtime_dir = destination / "data"
    for name, data in filtered_runtime_inputs((runtime_dir/"catalog.json").read_bytes(),
                                              (runtime_dir/"search_index.json").read_bytes,
                                              retirement_floor()).items():
        (runtime_dir/name).write_bytes(data)
    catalog = json.loads((runtime_dir/"catalog.json").read_bytes())
    (destination / "restricted_paths.json").write_text(json.dumps({
        "reports": catalog["retired_report_ids"], "blog": catalog["member_only_blog_slugs"],
    }))



if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--release", required=True)
    p.add_argument("--destination", type=Path, required=True)
    p.add_argument("--root", type=Path, required=True)
    args = p.parse_args()
    restore(build_r2_client(), os.environ["R2_BUCKET"], args.release, args.destination, args.root)
