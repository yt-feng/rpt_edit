#!/usr/bin/env python3
from __future__ import annotations

import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import verify_edge_runtime_hotfix as hotfix


ORIGIN = "https://portal.example.invalid"
VERSION = "11111111-1111-1111-1111-111111111111"
VARS = {"STATIC_PREFIX": "edge-static/slots/a/", "STATIC_RELEASE": "1" * 32,
        "STATIC_TREE_SHA256": "2" * 64, "CANONICAL_HOST": "portal.example.invalid"}
CONFIG = {
    "name": "edge-example", "vars": VARS, "cache": {"enabled": False},
    "compatibility_date": "2026-08-12",
    "services": [{"binding": "API", "service": "service-example"}],
    "r2_buckets": [{"binding": "STATIC_BUCKET", "bucket_name": "bucket-example"}],
}
RESOURCES = {
    "script_runtime": {"compatibility_date": CONFIG["compatibility_date"],
                       "cache_options": {"enabled": False, "cross_version_cache": False}},
    "bindings": [
        {"name": "API", "service": "service-example", "type": "service", "environment": "production"},
        {"name": "STATIC_BUCKET", "bucket_name": "bucket-example", "type": "r2_bucket"},
        *[{"name": key, "type": "plain_text", "text": value} for key, value in VARS.items()],
    ],
}


class RuntimeChecks(unittest.TestCase):
    def test_masks_both_rendered_names_and_exports_only_the_edge_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output:
            env = Path(tmp) / "env"
            with patch.dict(os.environ, GITHUB_ENV=str(env)):
                hotfix.register_names(CONFIG)
                self.assertEqual(env.read_text(), "EDGE_PRIVATE_SCRIPT_NAME=edge-example\n")
                self.assertIn("::add-mask::service-example", output.getvalue())
                self.assertIn("::add-mask::edge-example", output.getvalue())
                with self.assertRaises(hotfix.VerificationError):
                    hotfix.register_names(dict(CONFIG, name="bad\nvalue"))

    def test_checks_exact_serving_version(self) -> None:
        with patch.dict(os.environ, EDGE_PRIVATE_SCRIPT_NAME="edge-example",
                        EDGE_PREVIOUS_VERSION_ID=VERSION, CLOUDFLARE_ACCOUNT_ID="account"), \
             patch.object(hotfix, "api_json", return_value={"id": VERSION, "resources": RESOURCES}) as api:
            hotfix.verify_active_config(CONFIG)
            api.assert_called_once_with(f"/accounts/account/workers/scripts/edge-example/versions/{VERSION}")
            with self.assertRaises(hotfix.VerificationError):
                hotfix.verify_active_config(dict(CONFIG, name="other"))

    def test_rejects_binding_or_compatibility_drift_before_upload(self) -> None:
        for key in ("service", "environment", "bucket_name", "text"):
            with self.subTest(key=key), self.assertRaises(hotfix.VerificationError):
                resources = copy.deepcopy(RESOURCES)
                next(row for row in resources["bindings"] if key in row)[key] = "changed"
                hotfix.verify_bindings(CONFIG, resources)
        with self.assertRaises(hotfix.VerificationError):
            hotfix.verify_bindings(CONFIG, dict(RESOURCES, bindings=RESOURCES["bindings"] + [{}]))
        with self.assertRaises(hotfix.VerificationError):
            hotfix.verify_bindings(dict(CONFIG, compatibility_date="2024-01-01"), RESOURCES)

    def test_matches_the_original_pointer_before_and_after_upload(self) -> None:
        state = {"schema_version": 1, "slot": "a", "release_id": VARS["STATIC_RELEASE"],
                 "tree_sha256": VARS["STATIC_TREE_SHA256"]}
        with patch.dict(os.environ, STATIC_SLOT="a", **VARS), patch.object(hotfix, "request_status") as get:
            get.return_value = (200, {}, json.dumps(state).encode())
            hotfix.verify_state(ORIGIN)
            self.assertTrue(get.call_args.args[0].startswith(ORIGIN + "/.well-known/edge-state?hotfix="))
            for field in state:
                with self.subTest(field=field), self.assertRaises(hotfix.VerificationError):
                    get.return_value = (200, {}, json.dumps(dict(state, **{field: "changed"})).encode())
                    hotfix.verify_state(ORIGIN)

    def test_recent_guides_and_discovery_link_when_populated(self) -> None:
        headers = {"content-type": "text/html; charset=utf-8", "x-recent-guides": "v1"}
        empty = b'<main data-recent-guides="v1" data-recent-count="0">'
        populated = empty.replace(b'"0"', b'"6"')
        with patch.object(hotfix, "request_status") as get:
            get.return_value = (200, dict(headers, **{"x-robots-tag": "noindex, follow"}), empty)
            hotfix.verify_recent_guides(ORIGIN)
            get.assert_called_once_with(ORIGIN + "/reports/recent/", method="GET")
            get.side_effect = [(200, headers, populated), (200, {}, b'<a href="/reports/recent/">')]
            hotfix.verify_recent_guides(ORIGIN)
            get.assert_called_with(ORIGIN + "/reports/", method="GET")
            for first in ((200, headers, empty), (200, {}, empty), (200, headers, b"missing"), (302, headers, empty),
                          (200, headers, populated)):
                get.side_effect = [first, (200, {}, b"missing")]
                with self.subTest(first=first), self.assertRaises(hotfix.VerificationError):
                    hotfix.verify_recent_guides(ORIGIN)


if __name__ == "__main__":
    unittest.main()
