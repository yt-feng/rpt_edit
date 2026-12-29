import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from check_buffer_key_expiry import SHANGHAI, check_expiry, monitor


EXPIRY = "2027-12-13"
DEADLINE = datetime(2027, 12, 13, tzinfo=SHANGHAI)


class BufferKeyExpiryTests(unittest.TestCase):
    def test_shanghai_calendar_thresholds_and_late_runs(self):
        for days, stage, severity in (
            (15, "healthy", None),
            (14, "expiring_14d", "warning"),
            (4, "expiring_14d", "warning"),
            (3, "expiring_3d", "critical"),
            (1, "expiring_3d", "critical"),
            (0, "expiry_reached", "critical"),
            (-1, "expiry_reached", "critical"),
        ):
            with self.subTest(days=days):
                now = DEADLINE - timedelta(days=days) + timedelta(hours=9, minutes=17)
                result = check_expiry(EXPIRY, now=now)
                self.assertEqual(result["days"], str(days))
                self.assertEqual(result["stage"], stage)
                self.assertEqual(result["should_alert"], "false" if days > 14 else "true")
                self.assertEqual(result.get("severity"), severity)
                if severity:
                    self.assertIn(EXPIRY, result["text"])
                    self.assertIn("BUFFER_API_KEY_EXPIRES_AT", result["text"])

    def test_utc_runner_crossing_shanghai_midnight(self):
        midnight = datetime(2027, 11, 28, 16, tzinfo=timezone.utc)
        before = check_expiry(EXPIRY, now=midnight - timedelta(seconds=1))
        self.assertEqual(before["should_alert"], "false")
        self.assertEqual(check_expiry(EXPIRY, now=midnight)["stage"], "expiring_14d")

    def test_dedupe_by_date_and_stage(self):
        def key(days, expiry=EXPIRY):
            return check_expiry(expiry, now=DEADLINE - timedelta(days=days))["dedupe_key"]

        self.assertEqual(key(14), key(8))
        self.assertNotEqual(key(8), key(8, "2027-12-14"))
        self.assertNotEqual(key(4), key(3))
        self.assertNotEqual(key(3), key(0))
        self.assertEqual(key(0), key(-1))

    def test_missing_or_invalid_date_warns_without_echoing_input(self):
        for value in ("", "2027-02-29", "20271213", "private-value\nshould_alert=false"):
            with self.subTest(value=value):
                result = check_expiry(value, now=DEADLINE)
                self.assertEqual(result["stage"], "expiry_unknown")
                self.assertEqual(result["should_alert"], "true")
                self.assertEqual(result["severity"], "warning")
                self.assertNotIn("private-value", str(result))
                self.assertTrue(all(len(field.splitlines()) == 1 for field in result.values()))

    def test_secondary_rotation_uses_separate_date_and_alert(self):
        env = {"BUFFER_API_KEY_EXPIRES_AT": EXPIRY, "BUFFER_PROFILE": "auxiliary"}
        unknown = monitor(env, DEADLINE)
        self.assertIn("BUFFER_AUX_API_KEY_EXPIRES_AT", unknown["text"])
        env["BUFFER_AUX_API_KEY_EXPIRES_AT"] = EXPIRY
        second = monitor(env, DEADLINE)
        self.assertIn("Secret BUFFER_AUX_API_KEY", second["text"])
        self.assertNotEqual(second["dedupe_key"], monitor(dict(env, BUFFER_PROFILE="primary"), DEADLINE)["dedupe_key"])

    def test_monitor_requires_no_buffer_token_and_sends_only_when_due(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/buffer-key-expiry-monitor.yml"
        workflow = path.read_text(encoding="utf-8")
        self.assertIn("17 1 * * *", workflow)
        self.assertIn("vars.BUFFER_API_KEY_EXPIRES_AT", workflow)
        self.assertNotIn("secrets.BUFFER", workflow)
        self.assertEqual(workflow.count("if: steps.monitor.outputs.should_alert == 'true'"), 2)
        self.assertIn("python3 -B scripts/send_portal_ops_alert.py", workflow)
        self.assertIn("--dedupe-hours 168", workflow)


if __name__ == "__main__":
    unittest.main()
