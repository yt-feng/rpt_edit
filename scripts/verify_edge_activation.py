"""Require a stable public revision before proceeding with post-deploy checks."""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from fetch_release_asset import TRANSIENT_CURL_CODES, FetchError, fetch_release_asset


class ActivationError(Exception):
    """Messages contain no hostnames, file paths, or release identifiers."""


def unique_object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ActivationError("ambiguous activation response")
    return dict(pairs)


def validate(value):
    if not (
        isinstance(value, dict)
        and set(value) == {"schema_version", "slot", "release_id", "tree_sha256"}
        and type(value["schema_version"]) is int and value["schema_version"] == 1
        and value["slot"] in ("a", "b")
        and isinstance(value["release_id"], str) and re.fullmatch(r"[a-f0-9]{32}", value["release_id"])
        and isinstance(value["tree_sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", value["tree_sha256"])
    ):
        raise ActivationError("invalid activation response")
    return value


def load_state(path):
    return validate(json.loads(path.read_bytes(), object_pairs_hook=unique_object))


def wait_until_active(origin, previous, expected, output, *, fetch=fetch_release_asset,
                      clock=time.monotonic, sleep=time.sleep, log=print):
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.netloc != parsed.hostname
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ActivationError("invalid activation origin")
    validate(previous)
    validate(expected)
    if previous["release_id"] == expected["release_id"]:
        raise ActivationError("candidate and previous release are indistinguishable")
    deadline = clock() + 120
    consecutive = failures = 0
    for attempt in range(1, 25):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        try:
            fetch(origin.rstrip("/") + "/.well-known/edge-state", output,
                  label="live-state-after", max_time=15, max_total_time=min(20, remaining),
                  attempts=1, max_bytes=4096, validate_json=True, logger=lambda _: None)
        except FetchError as error:
            # Never reuse a prior response on a failed read. Persistent errors
            # keep the existing limit of eight unsuccessful requests.
            failures += 1
            # A transfer can be interrupted after the server sent HTTP 200.
            # A complete malformed response or a local error is terminal.
            temporary = error.http_status in (408, 425, 429, 500, 502, 503, 504)
            if error.curl_code:
                temporary = (temporary or error.http_status in (0, 200)) and error.curl_code in TRANSIENT_CURL_CODES
            if failures >= 8 or not temporary:
                raise ActivationError("activation check could not read a valid response") from None
            state = None
        else:
            state = load_state(output)
        if clock() >= deadline:
            break
        if state == expected:
            consecutive += 1
            status = "candidate"
        elif state == previous or state is None:
            consecutive = 0
            status = "previous" if state else "unavailable"
        else:
            # A different release, even in the expected slot, may represent
            # a competing writer. Never wait through it or accept it.
            raise ActivationError("unrecognized live revision")
        log(f"activation attempt={attempt} state={status} consecutive={consecutive}")
        if consecutive == 3:
            return
        pause = 2 if consecutive else min(8, 2 + attempt)
        if attempt == 24 or clock() + pause >= deadline:
            break
        sleep(pause)
    raise ActivationError("prepared release did not stabilize within the verification window")


def main():
    try:
        root = Path(os.environ["RUNNER_TEMP"])
        expected = dict(schema_version=1, slot=os.environ["STATIC_SLOT"],
                        release_id=os.environ["STATIC_RELEASE"], tree_sha256=os.environ["STATIC_TREE_SHA256"])
        wait_until_active(os.environ["LIVE_ORIGIN"], load_state(root / "live-state-before.json"),
                          expected, root / "live-state-after.json")
    except ActivationError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (KeyError, ValueError, OSError, RecursionError):
        print("invalid activation inputs or response", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
