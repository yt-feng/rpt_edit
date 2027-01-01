import io
import json
from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import Mock

import portal_entry_window as entry
from test_summarize_portal_growth_range import event


DAY = "2026-01-09"
START = datetime.fromisoformat(DAY + "T09:00:00+08:00")
STOP = START + timedelta(hours=1)
RID = "a"*24


def visit(i, *, returning=False, source="chatgpt.com", medium="", joined=False, ready=True, arm=None):
    visitor = "00000000-0000-4000-8000-" + format(i, "012x")
    arm = arm or ("current" if i % 16 >= 12 else "choice")
    rows = []
    def emit(kind, action, status, **extra):
        ts = (START + timedelta(seconds=len(rows))).isoformat()
        rows.append(event(f"{i}-{len(rows)}", DAY, f"sample-{i}", visitor,
                          event_type=kind, action=action, status=status, path=f"/reports/{RID}.html",
                          returning=returning, report_id=RID, referrer_host=source,
                          utm_medium=medium, client_ts=ts, ts=ts, **extra))
    emit("page_view", "", "")
    for action in (arm + "_render", "original_visible", "original_click"):
        emit("journey_interaction", action, "guest", placement="report_choice", measurement_version="journey-v1")
    if ready:
        emit("report_open", "detail_load_start", "pending")
        emit("report_open", "detail_load_ready", "success")
    if joined:
        emit("account_auth", "register", "success")
        for action in ("submitted", "deduplicated"):
            emit("membership_request", action, "success", placement="report_landing",
                 measurement_version="membership-v1", request_kind="membership")
    return rows


class EntryWindowTests(unittest.TestCase):
    def test_bounds_are_local_recent_and_closed_to_ingestion(self):
        a, b = DAY+"T09:00:00", DAY+"T10:00:00"
        self.assertEqual(entry.bounds(a, b, STOP + timedelta(minutes=10)), (START, STOP))
        for x, y, now in [(b, a, STOP), (a, b, STOP), (a, b, STOP+15*entry.DAY),
                          (a+"Z", b, STOP), ("2026-01-06T10:00:00", b, STOP+entry.DAY)]:
            with self.assertRaises(ValueError):
                entry.bounds(x, y, now)

    def test_arms_follow_one_exposure_and_suppress_singletons(self):
        rows = visit(1, joined=True)+visit(1, joined=True)+visit(2, ready=False)+visit(12)+visit(13)
        rows += visit(3, returning=True)+visit(4, medium="cpc")+visit(5, arm="current")
        rows += visit(6, source="www.google.com")+visit(7, source="example.invalid")
        rows += [dict(e, ts=STOP.isoformat()) for e in visit(8)]
        rows += [dict(e, session_started_at=(START - entry.DAY).isoformat()) for e in visit(9)]
        rows += [dict(e, bot_hint="likely_bot", is_bot=True) for e in visit(10)]
        result = entry.window(rows, set(), [], [], START, STOP, trial=True)
        groups = {(r["scope"], r["arm"]): r for r in result["trial"]}
        cur, alt = groups["chatgpt", "current"], groups["chatgpt", "choice"]
        self.assertEqual((cur["rendered"], cur["ready_same_record"]), (2, 2))
        self.assertEqual((alt["rendered"], alt["detail_click"], alt["ready_same_record"]), (2, 2, 1))
        self.assertEqual((alt["ready_then_registration"], alt["registered_or_applied"]), (1, 1))
        self.assertEqual(groups["discovery", "choice"]["rendered"], 3)
        self.assertEqual(result["chatgpt_records"]["sessions"], 6)
        self.assertEqual(result["chatgpt"]["new_application"], 1)
        self.assertNotIn(RID, json.dumps(result))
        self.assertEqual(entry.window(visit(12), set(), [], [], START, STOP, trial=True)["trial"], [])

    def test_first_records_do_not_include_earlier_retries_or_access_changes(self):
        earlier = START - entry.DAY
        rows = [("membership", "sent", earlier, START, START),
                ("membership", "sent", START, START, START),
                ("membership", "failed", START, START, None),
                ("access", "sent", START, START, START),
                ("access", "sent", STOP, STOP, STOP)]
        out = entry.forms(rows, START, STOP)
        self.assertEqual(out["membership"], dict(created=2, created_sent=1, earlier_created_sent=1))
        self.assertEqual(out["access"], dict(created=1, created_sent=1, earlier_created_sent=0))

    def test_incomplete_list_never_becomes_zero_applications(self):
        client = Mock()
        client.list_objects_v2.return_value = {"IsTruncated": True}
        with self.assertRaises(RuntimeError):
            entry.request_rows(client, "test")
        client.list_objects_v2.return_value = {"Contents": [{"Key": entry.requests.PREFIX+"unsupported"}]}
        with self.assertRaises(ValueError):
            entry.request_rows(client, "test")

    def test_cross_midnight_counts_and_private_write_once(self):
        def read(a, b):
            return visit(1)+visit(2)+visit(12) if b == STOP else []
        accounts = [{"created": stamp} for stamp in (START, STOP, START-7*entry.DAY)]
        result = entry.compare(START-timedelta(hours=10), STOP, set(), accounts, [], read)
        for key in ("current", "prior_week", "last_day"):
            self.assertEqual(result[key]["created_accounts"], 1)
        self.assertEqual(result["complete_weeks"][-1]["created_accounts"], 1)
        self.assertEqual(len(result["complete_weeks"]), 4)
        for key in ("last_day", "prior_week"):
            self.assertEqual(result[key]["trial"], [])
        client = Mock()
        client.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(client.put_object.call_args.kwargs["Body"])}
        entry.publish(client, "test", "123", "1", result)
        self.assertEqual(client.put_object.call_args.kwargs["IfNoneMatch"], "*")
        for bad in ({"email": 1}, {"scope": RID}, {"registered": -1}, {"sessions": True}):
            with self.assertRaises(ValueError):
                entry.publish(client, "test", "123", "2", bad)
        client.put_object.assert_called_once()

    def test_manual_preview_never_publishes_as_a_closed_review(self):
        workflow = (Path(__file__).resolve().parents[1]/".github/workflows/portal-growth-review.yml").read_text()
        self.assertIn("github.actor == github.repository_owner", workflow)
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn("if: inputs.entry_preview", workflow)
        blocks = workflow.split("      - name: ")
        for block in blocks:
            if any(x in block for x in ("scripts/archive_portal_growth_review.py --", "uses: actions/upload-artifact",
                                        "Build the aggregate activity review", "Archive confirmed keyword opportunities")):
                self.assertIn("!inputs.entry_preview", block)
        self.assertNotIn("private-input/current-users.json >>", workflow)


if __name__ == "__main__":
    unittest.main()
