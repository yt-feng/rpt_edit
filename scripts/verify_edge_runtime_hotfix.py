#!/usr/bin/env python3
"""Fail closed on any runtime/configuration drift during a code-only edge hotfix."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path
from urllib.parse import quote

from capture_edge_worker_deployment import UUID
from edge_route_cutover import CutoverError, api_json, request_status


CONFIG = Path(".edge_canonical_hotfix/wrangler.toml")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class VerificationError(Exception):
    """Only static, public error codes belong in Actions logs."""


def require(condition: bool, code: str) -> None:
    if not condition:
        raise VerificationError(code)


def register_names(config: dict) -> None:
    name = config["name"]
    service = config["services"][0]["service"]
    for value in (name, service):
        require(bool(NAME.fullmatch(value)), "unsafe_worker_name")
    print(f"::add-mask::{name}")
    print(f"::add-mask::{service}")
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as env:
        env.write(f"EDGE_PRIVATE_SCRIPT_NAME={name}\n")


def verify_bindings(config: dict, resources: dict) -> None:
    # A public template can point at the correct edge script but the wrong API.
    # Compare to the *serving* version, never a newer, inactive upload.
    runtime = resources["script_runtime"]
    require(runtime["compatibility_date"] == config["compatibility_date"]
            and not runtime.get("compatibility_flags")
            and runtime["cache_options"]["enabled"] is config["cache"]["enabled"] is False,
            "runtime_changed")
    bucket, = config["r2_buckets"]
    service, = config["services"]
    require(bucket == {"binding": "STATIC_BUCKET", "bucket_name": bucket["bucket_name"]}
            and service == {"binding": "API", "service": service["service"]},
            "unexpected_binding_config")
    expected = [
        {"name": name, "type": "plain_text", "text": text}
        for name, text in config["vars"].items()
    ]
    expected.extend([
        {"name": "STATIC_BUCKET", "type": "r2_bucket",
         "bucket_name": bucket["bucket_name"]},
        {"name": "API", "type": "service", "environment": "production",
         "service": service["service"]},
    ])
    bindings = resources["bindings"]
    require(len(bindings) == len(expected) and all(row in bindings for row in expected),
            "live_bindings_changed")


def verify_active_config(config: dict) -> None:
    name = os.environ["EDGE_PRIVATE_SCRIPT_NAME"]
    version = os.environ["EDGE_PREVIOUS_VERSION_ID"]
    require(config["name"] == name and bool(NAME.fullmatch(name)) and bool(UUID.fullmatch(version)),
            "worker_identity_changed")
    account = quote(os.environ["CLOUDFLARE_ACCOUNT_ID"], safe="")
    active = api_json(f"/accounts/{account}/workers/scripts/{name}/versions/{version}")
    require(active["id"] == version, "unexpected_version")
    verify_bindings(config, active["resources"])


def verify_state(origin: str) -> None:
    status, _, body = request_status(
        origin + "/.well-known/edge-state?hotfix=" + str(time.time_ns()), method="GET")
    require(status == 200 and json.loads(body) == {
        "schema_version": 1,
        "slot": os.environ["STATIC_SLOT"],
        "release_id": os.environ["STATIC_RELEASE"],
        "tree_sha256": os.environ["STATIC_TREE_SHA256"],
    }, "static_pointer_changed")


def verify_recent_guides(origin: str) -> None:
    status, headers, body = request_status(origin + "/reports/recent/", method="GET")
    count = re.search(rb'data-recent-count="([0-9]+)"', body)
    require(status == 200 and not headers.get("location")
            and headers.get("x-recent-guides") == "v1"
            and "text/html" in headers.get("content-type", "").lower()
            and b'data-recent-guides="v1"' in body and count is not None,
            "recent_guides_unavailable")
    if int(count.group(1)) == 0:
        require("noindex" in headers.get("x-robots-tag", "").lower(), "empty_guides_indexable")
    else:
        status, _, body = request_status(origin + "/reports/", method="GET")
        require(status == 200 and b'href="/reports/recent/"' in body, "recent_link_missing")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["register", "preflight", "verify"])
    phase = parser.parse_args().phase
    try:
        if phase == "register":
            register_names(tomllib.loads(CONFIG.read_text(encoding="utf-8")))
            return 0
        origin = os.environ["LIVE_ORIGIN"]
        if phase == "preflight":
            verify_active_config(tomllib.loads(CONFIG.read_text(encoding="utf-8")))
        verify_state(origin)
        if phase == "verify" and os.environ.get("VERIFY_RECENT_GUIDES") == "true":
            verify_recent_guides(origin)
    except VerificationError as error:
        print(f"Edge hotfix check failed: {error}", file=sys.stderr)
        return 1
    except (CutoverError, KeyError, IndexError, TypeError, ValueError, OSError):
        print("Edge hotfix configuration or lookup failed", file=sys.stderr)
        return 1
    print(f"Edge hotfix {phase} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
