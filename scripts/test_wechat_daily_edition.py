"""Check edition dates, source authentication, retry attempts and accepted payload extraction."""
from datetime import date, datetime
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request
import zipfile

import wechat_daily_edition as edition
from wechat_regroup_receipts import bind_upload


DAY = date(2026, 12, 2)
REPO = "example/reports"
SHA = "c" * 40


def artifact(name, run, number):
    return {"name": name, "id": number, "expired": False,
            "workflow_run": {"id": run, "head_branch": "main", "head_sha": SHA}}


class DailyEdition(unittest.TestCase):
    def test_issue_day_mapping_survives_timezone_boundary_and_no_old_receipts(self):
        inputs = [
            "xhs-notes-wechat-drafts-261201-102-attempt-1",
            "portal-translated-wechat-drafts-261201-103-attempt-1-retry",
            "institution-wechat-drafts-261202-104-attempt-2",
            "consulting-wechat-drafts-261202-105-attempt-1",
            "ark-invest-wechat-drafts-261202-106-attempt-1",
            "xhs-notes-wechat-drafts-261130-107-attempt-1",
            "institution-wechat-drafts-261201-108-attempt-1",
        ]
        rows = [artifact(name, i, i + 200) for i, name in enumerate(inputs, 102)]
        rows.append(artifact("institution-wechat-drafts-261202-999-attempt-1", 888, 997))
        self.assertEqual(set(edition.candidates(rows, DAY)), set(map(str, range(102, 107))))

    def test_original_and_progressive_payloads_extracted_while_ignoring_unrelated_files(self):
        archive = io.BytesIO()
        names = ["wechat_draft_summary.json", "draft_payload_01.json", "draft_payload_" + "b" * 64 + "_03.json"]
        with zipfile.ZipFile(archive, "w") as bundle:
            for name in names + ["draft_payload_OTHER_01.json", "notes.log", "_asset.jpg"]:
                bundle.writestr("wechat_drafts/xhs_notes/261201/" + name, json.dumps({"status": "verified"}))
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)
            self.assertEqual(edition.extract_receipts(archive, target)["status"], "verified")
            self.assertEqual({path.name for path in target.rglob("*") if path.is_file()}, set(names))
            with zipfile.ZipFile(archive, "a") as bundle:
                bundle.writestr("../draft_payload_02.json", "[]")
            with self.assertRaises(ValueError):
                edition.extract_receipts(archive, target / "fresh")

    def test_attempt_specific_retry_artifact_from_older_completed_upload_job(self):
        a = artifact("ark-invest-wechat-drafts-261202-731-attempt-1-retry", 731, 221)
        history = Mock()
        run = {"id": 731, "head_repository": {"full_name": REPO}, "repository": {"full_name": REPO},
               "head_sha": SHA, "head_branch": "main", "run_attempt": 3, "status": "in_progress",
               "conclusion": None, "event": "schedule", "path": ".github/workflows/ark-invest-feed-to-wechat.yml"}
        history.get.return_value = run
        history.artifacts.return_value = [a]
        steps = [{"name": name, "status": "completed", "conclusion": "success"}
                 for name in ("Build and upload drafts", "Archive draft diagnostics")]
        history.jobs.return_value = [{"name": "upload-wechat-drafts", "status": "completed", "run_id": 731,
                                     "run_attempt": 1, "steps": steps}]
        self.assertEqual(bind_upload(REPO, "731", DAY, history, artifact=a)["attempt"], 1)
        history.jobs.assert_called_once_with(1)
        for change in ({"id": 220}, {"name": a["name"].replace("ark-invest", "institution")}):
            with self.assertRaises(ValueError):
                bind_upload(REPO, "731", DAY, history, artifact={**a, **change})
        steps[0]["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            bind_upload(REPO, "731", DAY, history, artifact=a)

    def test_recovery_must_belong_to_today_and_multiple_sources_have_no_manual_bundle_limit(self):
        records = {}
        jobs = {}
        for n in range(1, 8):
            recovery = n == 1
            jobname, submit, prefix = (("recover", "Upload and read back recovered drafts", "recovered")
                                       if recovery else ("upload-wechat-drafts", "Build and upload drafts", "institution"))
            name = (prefix + "-wechat-drafts-" + ("" if recovery else "261202-") + f"{n}-attempt-1")
            row = artifact(name, n, 100 + n)
            records[str(n)] = [(1, False, prefix, row)]
            history = Mock()
            history.get.return_value = {
                "id": n, "head_sha": SHA, "head_branch": "main", "repository": {"full_name": REPO},
                "head_repository": {"full_name": REPO}, "run_attempt": 1, "status": "completed",
                "conclusion": "success", "event": "workflow_dispatch", "path": edition.RECOVERY_WORKFLOW
                if recovery else ".github/workflows/institution-latest-pdf-to-wechat.yml"}
            if recovery:
                history.get.return_value["display_title"] = "Recover institution 261201 from 700"
            history.artifacts.return_value = [row]
            history.jobs.return_value = [{"name": jobname, "status": "completed", "run_id": n, "run_attempt": 1,
                                         "steps": [{"name": step, "status": "completed", "conclusion": "success"}
                                                   for step in (submit, "Archive draft diagnostics")]}]
            jobs[str(n)] = history
        download = lambda repo, binding, dest: {
            "date_folder": "261201" if binding["run_id"] == "1" else "261202",
            "status": "verified", "dry_run": False, "publish": False, "drafts": [{"status": "verified"}]}
        selected = edition.select_receipts(REPO, DAY, Path("/unused"), records, make_history=jobs.get, download=download)
        self.assertEqual([b["run_id"] for b in selected], list(map(str, range(2, 8))))
        jobs["1"].jobs.assert_not_called()
        self.assertEqual(len(selected), 6)
        jobs["1"].get.return_value["display_title"] = "Recover consulting 261202 from 700"
        with self.assertRaisesRegex(ValueError, "edition_receipt_source_date_mismatch"):
            edition.select_receipts(REPO, DAY, Path("/unused"), records, make_history=jobs.get, download=download)
        jobs["1"].get.return_value["display_title"] = "Recover anything 261201 from 700"
        with self.assertRaisesRegex(ValueError, "unexpected_recovery_run_title"):
            edition.select_receipts(REPO, DAY, Path("/unused"), records, make_history=jobs.get, download=download)

    def test_trusted_morning_wakeup_reconciles_without_using_clock_as_source(self):
        def check(now, *, updated=None, **changes):
            now = datetime.fromisoformat(now).replace(tzinfo=edition.BEIJING)
            base = {"path": edition.WAKEUP_WORKFLOW, "event": "workflow_dispatch", "head_branch": "main",
                    "head_repository": {"full_name": REPO}, "id": 505, "status": "completed",
                    "updated_at": updated or now.isoformat()}
            return edition.event_gate("workflow_run", {"workflow_run": {**base, **changes}}, REPO, now)
        self.assertEqual(check("2026-12-02T07:00"), (True, ""))
        self.assertEqual(check("2026-12-02T10:59"), (True, ""))
        for stamp in ("2026-12-01T08:00", "2026-12-02T06:59", "2026-12-02T11:00"):
            self.assertEqual(check(stamp), (False, ""))
        for change in ({"event": "pull_request"}, {"head_branch": "other"}, {"head_repository": {"full_name": "fork"}},
                       {"path": "other"}, {"updated": "2026-12-01T00:05:00Z"}, {"status": "in_progress"}):
            self.assertEqual(check("2026-12-02T08:00", **change), (False, ""))
        self.assertEqual(check("2026-12-02T12:01", path=edition.DAILY_WORKFLOW), (True, "505"))

    def test_index_includes_late_artifacts_after_an_entire_old_page(self):
        pages = [[{"id": i, "created_at": "2026-11-01T18:30:00Z"} for i in range(1, 101)],
                 [{"id": 200, "created_at": "2026-12-01T18:30:00Z"}]]
        with patch.object(edition, "github_api", side_effect=[{"artifacts": page} for page in pages]):
            self.assertEqual([row["id"] for row in edition.recent_artifacts(REPO, DAY)], [200])

    def test_signed_artifact_redirect_never_carries_api_authorization(self):
        req = Request("https://api.github.com/repos/acme/repo/actions/artifacts/2/zip",
                      headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer dummy"})
        handler = edition.ArtifactRedirect()
        for location in ("https://blob.example/archive?sig=fixture", "https://api.github.com/download"):
            result = handler.redirect_request(req, None, 302, "Found", {"Location": location}, location)
            self.assertEqual(result.full_url, location)
            self.assertIsNone(result.get_header("Authorization"))
            self.assertEqual(req.get_header("Authorization"), "Bearer dummy")
        with self.assertRaisesRegex(ValueError, "invalid_github_artifact_redirect"):
            handler.redirect_request(req, None, 302, "Found", {}, "http://blob.example/file")

    def test_partial_verification_summary_keeps_counts_and_marks_unverified_account(self):
        report = dict(publication_date=DAY.isoformat(), complete=False, applied=True, accounts=[
            dict(account="KC桌面", remaining_articles=6, group_sizes=[2, 2, 2], status="complete"),
            dict(account="TT与老葛", status="unverified", error_type="ContentMismatch")])
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": temp + "/summary"}):
            edition.write_summary(report)
            result = Path(temp, "summary").read_text()
            labels = {name: f"渠道 {i}" for i, name in enumerate(edition.ACCOUNT_NAMES.values(), 1)}
            first, second = [labels[row["account"]] for row in report["accounts"]]
            self.assertIn(f"| {first} | 3 | 2 / 2 / 2 | 已核对 |", result)
            self.assertIn(f"| {second} | — | — | 未通过核对 |", result)
            for name in labels:
                self.assertNotIn(name, result)

    def test_reconciliation_accepts_editor_holds_and_distinguishes_verified_minimum(self):
        report = dict(publication_date=DAY.isoformat(), complete=False, applied=True, accounts=[
            dict(account="KC桌面", remaining_articles=8, group_sizes=[1, 2, 5], status="complete"),
            dict(account="TT与老葛", remaining_articles=4, group_sizes=[2, 2], status="held_for_editor"),
            dict(account="盘口观市", remaining_articles=8, group_sizes=[2, 2, 2, 2], status="complete")])
        edition.verify_edition_report(report, DAY)
        report["complete"] = True
        with self.assertRaisesRegex(ValueError, "edition_readback_target_mismatch"):
            edition.verify_edition_report(report, DAY)
        report["accounts"][1].update(status="complete", group_sizes=[1, 1, 2])
        edition.verify_edition_report(report, DAY)
        report["error_type"] = "UnverifiedEdition"
        with self.assertRaisesRegex(ValueError, "edition_readback_incomplete"):
            edition.verify_edition_report(report, DAY)

    def test_before_cutover_or_stale_day_apply_does_not_query_any_source(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(edition, "today", return_value=date(2026, 12, 1)), \
                patch.object(edition, "recent_artifacts") as api:
            for day in (date(2026, 12, 1), date(2026, 12, 2)):
                target = Path(tmp) / "summary.json"
                edition.run(day, target)
                self.assertFalse(json.loads(target.read_bytes())["applied"])
            api.assert_not_called()

    def test_empty_receipts_distinguish_known_source_from_empty_edition(self):
        source = {"id": 731, "head_branch": "main", "event": "workflow_dispatch", "path": edition.DAILY_WORKFLOW,
                  "repository": {"full_name": "org/repo"},
                  "display_title": f"Daily report articles and translations [{(DAY-edition.timedelta(days=1)):%y%m%d}]"}
        artifact = {"name":"selected-macro-manifest-731","workflow_run":{"id":731,"head_branch":"main"}}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_REPOSITORY":"org/repo","GH_TOKEN":"test"}), \
                patch.object(edition, "today", return_value=DAY), patch.object(edition, "recent_artifacts", return_value=[artifact]), \
                patch.object(edition, "github_api", return_value=source):
            result = Path(tmp, "result.json")
            edition.run(DAY, result)
            self.assertEqual(json.loads(result.read_bytes())["source_run_id"], "731")
            source["display_title"] = "Daily report articles and translations [older]"
            edition.run(DAY, result)
            self.assertNotIn("source_run_id", json.loads(result.read_bytes()))

    def test_progressive_receipt_defers_regroup_without_certifying_delivery(self):
        row = artifact("xhs-notes-wechat-drafts-261201-731-attempt-1", 731, 221)
        source = {"id": 731, "head_repository": {"full_name": REPO}, "repository": {"full_name": REPO},
                  "head_branch": "main", "event": "schedule", "path": edition.DAILY_WORKFLOW}
        binding = {"run_id": "731", "workflow": edition.DAILY_WORKFLOW, "day_offset": 1}
        receipt = {"date_folder": "261201", "status": "in_progress", "dry_run": False,
                   "publish": False, "drafts": [{"status": "verified"}]}
        select = edition.select_receipts

        def select_with_receipt(*args, **kwargs):
            return select(*args, **kwargs, download=lambda *_: receipt)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"GITHUB_REPOSITORY": REPO, "GH_TOKEN": "test-token",
                                        "GITHUB_STEP_SUMMARY": tmp + "/step-summary"}), \
                patch.object(edition, "today", return_value=DAY), \
                patch.object(edition, "recent_artifacts", return_value=[row]), \
                patch.object(edition, "GitHubHistory") as history, \
                patch.object(edition, "bind_upload", return_value=binding), \
                patch.object(edition, "select_receipts", side_effect=select_with_receipt), \
                patch.object(edition.subprocess, "run") as regroup:
            history.return_value.get.return_value = source
            result = Path(tmp, "result.json")
            edition.run(DAY, result, "731")
            report = json.loads(result.read_bytes())
            self.assertFalse(report["applied"])
            self.assertEqual(report["reason_code"], "source_receipts_pending")
            self.assertEqual(report["source_run_id"], "731")
            self.assertIn("暂缓重排", Path(tmp, "step-summary").read_text())
            with self.assertRaises(edition.PendingEditionReceipts):
                edition.run(DAY, Path(tmp, "preview.json"), inspect_receipts=True)
            receipt["status"] = "verification_failed"
            with self.assertRaisesRegex(ValueError, "edition_source_has_partial_draft_receipts"):
                edition.run(DAY, Path(tmp, "failure.json"), "731")
            regroup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
