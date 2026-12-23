#!/usr/bin/env python3
"""Focused tests for bounded Portal search-mirror recovery behavior."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import portal_search_mirror as mirror


class PortalSearchMirrorTests(unittest.TestCase):
    def test_external_public_metadata_removes_aggregator_brand_and_channel_fallback(self) -> None:
        item = mirror.slim_external({
            "report_id": "external-1",
            "title": "Reportify | AI Infrastructure",
            "title_cn": "NashAI：人工智能基础设施",
            "institution_name": "Nash AI",
            "channel_name": "Reportify",
            "summary": "From reportify.cn · independent research summary",
        })
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["title"], "AI Infrastructure")
        self.assertEqual(item["title_cn"], "人工智能基础设施")
        self.assertEqual(item["institution"], "")
        self.assertEqual(item["summary"], "independent research summary")

        channel_only = mirror.slim_external({
            "report_id": "external-2",
            "title": "Valid title",
            "channel_name": "Legacy aggregator",
        })
        self.assertIsNotNone(channel_only)
        assert channel_only is not None
        self.assertEqual(channel_only["institution"], "")

    def test_authority_public_metadata_removes_aggregator_brand(self) -> None:
        item = mirror.slim_authority("foreign", {
            "id": "authority-1",
            "title": "NashAI - Global AI Outlook",
            "securities": "Nash AI",
            "companyName": "NashAI",
            "author": "MacroGate",
        })
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["title"], "Global AI Outlook")
        self.assertEqual(item["institution"], "")
        self.assertEqual(item["author"], "")

    def test_public_metadata_normalizes_confusable_and_zero_width_brand(self) -> None:
        self.assertEqual(mirror.public_brand_text("Ｎａｓｈ\u200bＡＩ：Outlook"), "Outlook")

    def test_expired_budget_avoids_request(self) -> None:
        method = Mock()
        with patch.object(mirror.time, "monotonic", return_value=10.0):
            with self.assertRaises(mirror.TimeBudgetExceeded):
                mirror.request_json_with_retries(
                    method,
                    "fixture",
                    retries=4,
                    retry_backoff=1.5,
                    deadline=9.0,
                    timeout=30.0,
                )
        method.assert_not_called()

    def test_request_timeout_is_bounded_by_remaining_budget(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"ok": True}
        method = Mock(return_value=response)
        with patch.object(mirror.time, "monotonic", return_value=10.0):
            result = mirror.request_json_with_retries(
                method,
                "fixture",
                retries=1,
                retry_backoff=1.5,
                deadline=12.5,
                timeout=30.0,
            )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(method.call_args.kwargs["timeout"], 2.5)

    def test_only_explicit_seed_disablement_stops_retries_and_keeps_live_feed(self) -> None:
        for message, disabled in [("Report query search is disabled", True), ("Forbidden", False)]:
            with (
                self.subTest(message=message),
                patch.object(mirror.requests, "Session") as session,
                patch.object(mirror.time, "sleep"),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                latest = Mock(status_code=200)
                latest.json.return_value = {"items": [{"report_id": "a", "title": "Latest"}]}
                denied = Mock(status_code=403)
                denied.json.return_value = {"code": 403000, "message": message}
                denied.raise_for_status.side_effect = mirror.requests.HTTPError("Forbidden")
                get = session.return_value.get
                get.side_effect = [latest] + [denied] * 8
                result = mirror.fetch_external_pages(1, 50, 10, 4, 0, ["Nomura", "UBS"], 1)
                self.assertEqual(result.complete, disabled)
                self.assertEqual(result.seeds_disabled, disabled)
                self.assertEqual(get.call_count, 2 if disabled else 9)
                self.assertEqual(result.items[0]["id"], "a")

    def test_empty_or_malformed_latest_never_falls_back_to_seeds(self) -> None:
        for response in [{"items": []}, {"code": 403}, {"items": [{"invalid": True}]}]:
            with (
                patch.object(mirror, "request_json_with_retries", return_value=response) as request,
                patch.object(mirror.time, "sleep"),
                redirect_stderr(io.StringIO()),
            ):
                result = mirror.fetch_external_pages(1, 50, 10, 4, 0, ["Nomura"], 1)
                self.assertFalse(result.complete)
                self.assertEqual(request.call_count, 1)

    def test_seed_fallback_matches_locally_with_limits_and_keeps_current_ids(self) -> None:
        current = mirror.mirror_payload("external", [{"id": "a", "title": "Live"}])
        previous = mirror.mirror_payload("external", [
            {"id": "a", "title": "Nomura old"},
            {"id": "b", "institution": "NOMURA"},
            {"id": "c", "title": "Nomura second"},
            {"id": "d", "title": "UBS first"},
            {"id": "e", "title": "unrelated"},
        ])
        previous["last_seed_refresh_at"] = "2026-12-21T00:00:00Z"
        mirror.retain_seed_matches(current, previous, ["Nomura", "UBS"], 1)
        self.assertEqual([item["id"] for item in current["items"]], ["a", "b", "d"])
        self.assertEqual(current["items"][0]["title"], "Live")
        self.assertEqual(current["count"], 3)
        self.assertEqual(current["retained_count"], 2)
        self.assertEqual(current["last_seed_refresh_at"], previous["last_seed_refresh_at"])

    def test_seed_history_read_failure_does_not_overwrite_snapshot(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(mirror.sys, "argv", ["mirror", "--upload-r2", "--output-dir", temp]),
            patch.object(mirror, "fetch_external_pages", return_value=mirror.FetchResult([{"id": "a"}], True, seeds_disabled=True)),
            patch.object(mirror, "fetch_authority_pages", return_value=mirror.FetchResult([], False)),
            patch.dict(mirror.os.environ, {"R2_BUCKET": "bucket"}),
            patch.object(mirror, "r2_client") as client,
            patch.object(mirror, "upload_r2") as upload,
            self.assertRaisesRegex(RuntimeError, "Cannot read previous external snapshot"),
        ):
            client.return_value.get_object.side_effect = OSError("R2 unavailable")
            mirror.main()
        upload.assert_not_called()

    def test_authority_browser_denial_never_replaces_snapshot_and_preserves_grace_rule(self) -> None:
        for records, expected_exit in [([], 0), ([{"id": "a"}], 1)]:
            previous = mirror.mirror_payload("authority", records)
            previous["generated_at"] = "2020-01-01T00:00:00Z"
            with (
                tempfile.TemporaryDirectory() as temp,
                patch.dict(mirror.os.environ, {"R2_BUCKET": "bucket"}),
                patch.object(mirror.sys, "argv", ["mirror", "--upload-r2", "--output-dir", temp]),
                patch.object(mirror, "fetch_external_pages", return_value=mirror.FetchResult([{"id": "b"}], True)),
                patch.object(mirror, "request_json_with_retries", return_value={"code": 403, "message": "检测到非浏览器访问，请使用网页浏览。"}),
                patch.object(mirror, "read_previous_mirror", return_value=previous),
                patch.object(mirror, "upload_r2") as upload,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(mirror.main(), expected_exit)
                self.assertIn("::warning::Authority mirror unavailable", stdout.getvalue())
                upload.assert_called_once()
                self.assertEqual(upload.call_args.args[0], "external")

    def test_previous_snapshot_freshness_uses_generated_timestamp(self) -> None:
        client = Mock()
        now = datetime(2026, 8, 16, 7, 0, tzinfo=timezone.utc)
        payload = mirror.mirror_payload("external", [{"id": "a"}])
        payload["generated_at"] = "2026-08-15T08:00:00Z"
        client.get_object.side_effect = lambda **_kwargs: {
            "Body": io.BytesIO(json.dumps(payload).encode("utf-8"))
        }
        with patch.dict(mirror.os.environ, {"R2_BUCKET": "fixture-bucket"}):
            self.assertTrue(
                mirror.previous_mirror_is_fresh("external", 24, now=now, client=client)
            )
            self.assertFalse(
                mirror.previous_mirror_is_fresh("external", 22, now=now, client=client)
            )
        client.get_object.assert_called_with(
            Bucket="fixture-bucket",
            Key="_search-mirror/external/latest.json",
        )

    def test_malformed_previous_snapshot_is_not_fresh(self) -> None:
        client = Mock()
        client.get_object.return_value = {"Body": io.BytesIO(b"private invalid body")}
        with patch.dict(mirror.os.environ, {"R2_BUCKET": "fixture-bucket"}):
            with redirect_stderr(io.StringIO()):
                self.assertFalse(mirror.previous_mirror_is_fresh("authority", 24, client=client))

    def test_incomplete_refresh_is_healthy_with_fresh_previous_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            args = [
                "portal_search_mirror.py",
                "--output-dir",
                str(Path(temp) / "output"),
                "--upload-r2",
            ]
            with (
                patch.object(mirror.sys, "argv", args),
                patch.object(mirror, "fetch_external_pages", return_value=mirror.FetchResult([], False)),
                patch.object(mirror, "fetch_authority_pages", return_value=mirror.FetchResult([{"id": "a"}], True)),
                patch.object(mirror, "previous_mirror_is_fresh", return_value=True),
                patch.object(mirror, "upload_r2") as upload,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(mirror.main(), 0)
        upload.assert_called_once()
        self.assertEqual(upload.call_args.args[0], "authority")

    def test_incomplete_refresh_fails_after_grace_window(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            args = [
                "portal_search_mirror.py",
                "--output-dir",
                str(Path(temp) / "output"),
                "--upload-r2",
            ]
            with (
                patch.object(mirror.sys, "argv", args),
                patch.object(mirror, "fetch_external_pages", return_value=mirror.FetchResult([], False)),
                patch.object(mirror, "fetch_authority_pages", return_value=mirror.FetchResult([{"id": "a"}], True)),
                patch.object(mirror, "previous_mirror_is_fresh", return_value=False),
                patch.object(mirror, "upload_r2"),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(mirror.main(), 1)


if __name__ == "__main__":
    unittest.main()
