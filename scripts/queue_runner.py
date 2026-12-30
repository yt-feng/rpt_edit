"""Command line entry point for offline checks and hosted queue reconciliation."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest


def run(kind, args):
    if kind == "check":
        if args:
            raise ValueError("unexpected arguments")
        from unittest.mock import patch
        # A preinstalled package must not hide a media dependency in text mode.
        unavailable = {} if os.environ.get("QUEUE_MEDIA_READY", "true") == "true" else {"buffer_short": None}
        with patch.dict(sys.modules, unavailable):
            tests = unittest.defaultTestLoader.discover(str(Path(__file__).parent), pattern="test_buffer_*.py")
            if not tests.countTestCases():
                raise RuntimeError("no contract tests")
            result = unittest.TextTestRunner().run(tests)
        return int(not result.wasSuccessful())
    if kind not in ("primary", "auxiliary"):
        raise ValueError("unknown profile")
    import buffer_dispatch as dispatch
    from buffer_profile import main as calendar
    key = os.environ.pop("QUEUE_KEY")
    settings = os.environ.pop("QUEUE_SETTINGS")
    try:
        if kind == "auxiliary":
            if args:
                raise ValueError("unexpected calendar arguments")
            return int(not calendar(key=key, raw=settings))
        return dispatch.main(args, key=key, raw=settings)
    except Exception as exc:
        dispatch.log(str(exc) if isinstance(exc, dispatch.DistributionError) else type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1], sys.argv[2:]))
