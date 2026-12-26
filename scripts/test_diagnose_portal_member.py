import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone

spec = importlib.util.spec_from_file_location("diagnostic", Path(__file__).with_name("diagnose_portal_member.py"))
diagnostic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnostic)


class DiagnosticTest(unittest.TestCase):
    def test_database_selection_is_bounded_and_does_not_require_password_columns(self):
        selected = {"username": "Example", "id": "selected", "email": "private"}
        with patch.object(diagnostic, "database_rows", return_value=[selected, {"username": "other"}]) as request:
            self.assertEqual(diagnostic.selected_database_users(hashlib.sha256(b"example").hexdigest()), [selected])
            self.assertEqual(request.call_args[0][1]["select"], "id,username,email")

    def test_only_selected_outcomes_leave_the_read_only_client(self):
        # The UTC object timestamp and the Beijing date prefix cross midnight separately.
        instant = datetime(2026, 11, 30, 21, 30, tzinfo=timezone.utc)
        now = instant.isoformat()
        day = instant.astimezone(timezone(timedelta(hours=8))).date().isoformat()
        rows = {
            "_account/users/username/example": {"id": "private-id", "email": "private@email.invalid", "password_hash": "private-secret"},
            "_account/access/private%40email.invalid": {"status": "active", "access_mode": "all", "admin_email": "private-admin"},
            "_account/entitlements/private%40email.invalid": {},
            "_account/user-state/email/private%40email.invalid": {"disabled": False},
            "_account/user-state/id/private-id": {"disabled": False},
            f"_analytics/events/{day}/{now.replace(':', '-').replace('.', '-')}-a.json": {
                "user": {"id": "private-id"}, "type": "download_error", "status": "503", "error": "private message", "report_id": "a" * 24,
            },
            f"_analytics/events/{day}/{now.replace(':', '-').replace('.', '-')}-b.json": {
                "schema": "portal-analytics-batch-v1",
                "events": [
                    {"id": "1", "user": {"id": "someone-else"}, "type": "private-other-user"},
                    {"id": "2", "user": {"id": "private-id"}, "type": "page_view"},
                ],
            },
        }
        reads = []
        class Client:
            def get_paginator(self, name):
                self.assert_name = name
                return self
            def paginate(self, **kwargs):
                yield {"Contents": [{"Key": key} for key in rows if key.startswith(kwargs["Prefix"])]}
            def get_object(self, **kwargs):
                reads.append(kwargs["Key"])
                return {"Body": io.BytesIO(json.dumps(rows[kwargs["Key"]]).encode())}
        fake = Client()
        modules = {"boto3": types.SimpleNamespace(client=lambda *a, **k: fake),
                   "botocore": types.ModuleType("botocore"), "botocore.config": types.SimpleNamespace(Config=lambda **k: k)}
        environment = {"MEMBER_USERNAME_SHA256": hashlib.sha256(b"example").hexdigest(),
                       "R2_ACCOUNT_ID": "example", "R2_ACCESS_KEY_ID": "private", "R2_SECRET_ACCESS_KEY": "private", "R2_BUCKET": "private"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, modules), patch.dict(os.environ, environment):
            previous = os.getcwd()
            try:
                os.chdir(directory)
                with contextlib.redirect_stdout(io.StringIO()) as stdout, patch.object(diagnostic, "datetime") as clock:
                    clock.now.return_value = instant
                    diagnostic.main()
                report = json.loads(Path("member-diagnostic.json").read_text())
                self.assertEqual(report["matched_account_count"], 1)
                self.assertEqual(report["access"], {"status": "active", "access_mode": "all"})
                self.assertNotIn("private", stdout.getvalue())
                self.assertEqual(report["scanned_recent_events"], 3)
                self.assertEqual([event["type"] for event in report["observed_events"]], ["download_error", "page_view"])
            finally:
                os.chdir(previous)


if __name__ == "__main__":
    unittest.main()
