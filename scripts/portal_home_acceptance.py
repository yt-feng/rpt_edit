"""Verify pinned homepage bytes and the exact HTML served by the reviewed edge."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess

from portal_smoke_get import retry_public_get


PROJECTED_HOMES = frozenset({"/", "/en/", "/it/", "/de/", "/fr/"})


def render_home(url: str, body: bytes) -> bytes:
    replay = Path(__file__).resolve().with_name("replay_portal_home.mjs")
    return subprocess.run(
        ["node", str(replay), url], input=body, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=True, timeout=10,
        env={"PATH": os.environ["PATH"]},
    ).stdout


def matches_public_file(session, origin, release_id, route, live, sha256, size=None):
    """Nothing is stripped from the public response, including markup or whitespace."""
    def pinned(raw):
        return (size is None or len(raw) == size) and hashlib.sha256(raw).hexdigest() == sha256

    if route not in PROJECTED_HOMES:
        return pinned(live)
    if not re.fullmatch(r"[0-9a-f]{32}", release_id):
        return False
    if pinned(live):
        # This may be a plain shell. Replaying it also detects a missing guide.
        raw = live
    else:
        # The release-specific probe bypasses all edge UI additions. Its bytes
        # must match the immutable descriptor before replaying any transformation.
        probe = retry_public_get(session, origin + "/.well-known/edge-release/" + release_id + route)
        if probe.status_code != 200 or not pinned(probe.content):
            return False
        raw = probe.content
    return render_home(origin + route, raw) == live
