import unittest
from unittest.mock import Mock, patch

import resume_interrupted_pdf_workers as resume


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.github = Mock(repository="example/reports")
        repo = {"full_name": self.github.repository}
        self.event = dict(id=42, path=resume.DAILY, head_branch="main", head_sha="abc",
                          run_attempt=1, event="workflow_dispatch", status="completed",
                          conclusion="failure", repository=repo, head_repository=repo)
        self.live = dict(self.event)
        self.errors = [resume.BUDGET]
        self.posts = []
        self.jobs = [self.worker(resume.DAILY)]
        self.consulting_latest = {"workflow_runs": [{"id": 42}]}
        self.github.api.side_effect = self.api

    def worker(self, workflow):
        name, render, save = resume.WORKERS[workflow]
        return dict(id=8, run_id=42, head_sha="abc", status="completed", conclusion="failure",
                    name=f"{name} (3)", check_run_url="https://api.github.com/repos/example/reports/check-runs/8",
                    steps=[dict(name="Prepare checkpointed PDF worker", conclusion="success"),
                           dict(name=render, started_at="now", conclusion="failure"),
                           dict(name=save, conclusion="success")])

    def api(self, path, method="GET", *, raw=False):
        if method == "POST":
            self.posts.append(path)
            self.live["run_attempt"] += 1
            raise resume.RecoveryError("rerun_response_unknown")
        if path.endswith("/42"):
            return dict(self.live)
        if path.startswith(("actions/workflows/consulting-latest-pdf-to-wechat.yml/runs?",
                            "actions/workflows/institution-latest-pdf-to-wechat.yml/runs?")):
            return self.consulting_latest
        if path.endswith("/logs"):
            self.assertTrue(raw)
            return self.log
        if "/annotations?" in path:
            return [dict(annotation_level="failure", message=msg) for msg in self.errors]
        page = int(path.split("&page=")[-1]) if "&page=" in path else 1
        return dict(total_count=len(self.jobs), jobs=self.jobs[(page - 1)*100:page*100])

    def test_timeout_with_blocked_delivery_reads_all_pages_and_confirms_lost_response(self):
        self.jobs.extend(dict(self.jobs[0], id=i, name="other", conclusion="success") for i in range(20, 120))
        self.jobs.append(dict(self.jobs[0], id=121, name="validate-report-delivery"))
        self.assertIn("attempt 2", resume.recover(self.github, self.event))
        self.assertEqual(self.posts, ["actions/runs/42/rerun-failed-jobs"])

    def test_runner_loss_only_retries_target_when_other_jobs_failed(self):
        self.event["path"] = self.live["path"] = resume.REPLAY
        worker = self.worker(resume.REPLAY)
        worker["steps"].pop()
        self.jobs = [worker, dict(worker, id=9, name="other")]
        self.errors = [resume.RUNNER_LOSS]
        resume.recover(self.github, self.event)
        self.assertEqual(self.posts, ["actions/jobs/8/rerun"])

    def test_unavailable_job_list_uses_same_suite_and_verified_job_details(self):
        self.live["check_suite_id"] = 17
        job = self.jobs[0]
        check = dict(job, app={"slug": "github-actions"}, check_suite={"id": 17},
                     details_url="https://github.com/example/reports/actions/runs/42/job/8")

        def api(path, method="GET"):
            if "/jobs?" in path:
                raise resume.RecoveryError("github_read_failed")
            if path.startswith("check-suites/17/"):
                return dict(total_count=1, check_runs=[check])
            if path == "actions/jobs/8":
                return dict(job)
            return self.api(path, method)

        self.github.api.side_effect = api
        for field, wrong in (("details_url", "other"), ("head_sha", "other"),
                             ("check_suite", {"id": 18}), ("name", "translate-report-shard (4)")):
            original = check[field]
            check[field] = wrong
            with self.assertRaises(resume.IncompleteJobs):
                resume.recover(self.github, self.event)
            check[field] = original
        self.assertFalse(self.posts)
        resume.recover(self.github, self.event)
        self.assertEqual(self.posts, ["actions/runs/42/rerun-failed-jobs"])

    def test_no_retry_for_application_failure_or_unconfirmed_checkpoint(self):
        self.errors = ["translation failed validation"]
        resume.recover(self.github, self.event)
        self.errors = [resume.BUDGET]
        self.jobs[0]["steps"][-1]["conclusion"] = "failure"
        resume.recover(self.github, self.event)
        self.assertFalse(self.posts)

    def test_long_report_continues_only_with_growth_in_the_same_saved_checkpoint(self):
        key = "_workflow-cache/report-translation/v1/pdf-abc-report-23/261202.tar.gz"
        restored = f"2026-12-03T14:41:00Z Downloaded private handoff: key={key}, files=2309, destination=tmp\n"
        saved = f"2026-12-03T19:15:54Z Uploaded private handoff: key={key}, files=2986, bytes=50000\n"
        self.event["run_attempt"] = self.live["run_attempt"] = 3
        for self.log in ("", saved, restored, restored + saved.replace("abc", "xyz"),
                         restored + saved + saved.replace("2986", "2309")):
            resume.recover(self.github, self.event)
        self.assertFalse(self.posts)
        self.log = restored + saved.replace("2986", "2969") + saved
        self.assertIn("attempt 4", resume.recover(self.github, self.event))
        self.assertEqual(len(self.posts), 1)

    def test_long_report_stops_at_attempt_limit_even_with_an_interruption(self):
        self.event["run_attempt"] = self.live["run_attempt"] = resume.MAX_ATTEMPTS
        resume.recover(self.github, self.event)
        self.github.api.assert_not_called()

    def test_missing_step_conclusions_require_growth_and_a_post_timeout_save(self):
        for step in self.jobs[0]["steps"][1:]:
            step["conclusion"] = None
        key = "_workflow-cache/report-translation/v1/pdf-long/261202.tar.gz"
        restored = f"2026-12-03T10:00:00Z Downloaded private handoff: key={key}, files=12, destination=tmp\n"
        saved = f"2026-12-03T14:35:00Z Uploaded private handoff: key={key}, files=40, bytes=10000\n"
        self.log = restored + saved + resume.BUDGET
        resume.recover(self.github, self.event)
        self.assertFalse(self.posts)
        self.log += "\n" + saved
        resume.recover(self.github, self.event)
        self.assertEqual(len(self.posts), 1)

    def test_stale_untrusted_or_exhausted_events_and_started_publish_are_ignored(self):
        for change in (dict(run_attempt=3), dict(head_repository={"full_name": "other/repo"}),
                       dict(head_sha="old"), dict(head_branch="other"), dict(conclusion="cancelled")):
            resume.recover(self.github, dict(self.event, **change))
        self.jobs.append(dict(self.jobs[0], id=9, name="publish-customer-content / publish", conclusion="success"))
        resume.recover(self.github, self.event)
        self.assertFalse(self.posts)

    def test_success_does_not_expand_daily_replay_or_manual_recovery(self):
        for path in (resume.DAILY, resume.REPLAY, resume.INSTITUTION, resume.CONSULTING):
            resume.recover(self.github, dict(self.event, path=path, conclusion="success"))
        self.github.api.assert_not_called()

    def test_prefill_runner_loss_and_timeout_only_retry_twice(self):
        self.jobs[0].update(name="prefill-pdf (23, 0, 16)", steps=[])
        self.jobs.append(dict(self.jobs[0], id=9, name="translate-report-shard", conclusion="skipped"))
        self.errors = [resume.RUNNER_LOSS]
        self.assertIn("attempt 2", resume.recover(self.github, self.event))
        self.event.update(self.live)
        self.jobs[0]["conclusion"] = "timed_out"
        self.assertIn("attempt 3", resume.recover(self.github, self.event))
        self.event.update(self.live)
        resume.recover(self.github, self.event)
        self.jobs[0]["conclusion"] = "failure"
        resume.recover(self.github, self.event)
        self.assertEqual(self.posts, ["actions/runs/42/rerun-failed-jobs"] * 2)

    def test_prefill_workflow_timeout_never_retries_unrelated_jobs(self):
        self.event.update(path=resume.REPLAY, conclusion="timed_out")
        self.live.update(self.event)
        self.jobs[0].update(name="prefill-pdf (23, 1, 2)", conclusion="timed_out")
        self.jobs.append(dict(self.jobs[0], id=9, name="other", conclusion="failure"))
        resume.recover(self.github, self.event)
        self.assertEqual(self.posts, ["actions/jobs/8/rerun"])

    def test_prefill_ignores_application_errors_invalid_names_and_started_render(self):
        name = "prefill-pdf (23, 1, 2)"
        self.jobs[0].update(name=name, steps=[])
        for self.errors in (["Translation validation failed"], [resume.BUDGET], ["timed_out"]):
            resume.recover(self.github, self.event)
        self.errors = [resume.RUNNER_LOSS]
        for malformed in ("prefill-pdf (23)", "prefill-pdf (0, 1, 2)", "prefill-pdf (23, 2, 2)",
                          "prefill-pdf (23, 1, 2) / other"):
            self.jobs[0]["name"] = malformed
            resume.recover(self.github, self.event)
        self.jobs[0].update(name=name, conclusion="cancelled")
        resume.recover(self.github, self.event)
        self.jobs[0]["conclusion"] = "failure"
        for downstream in ("translate-report-shard (22)", "build-portal-translated-reports", "merge-all-pdfs"):
            self.jobs.append(dict(self.jobs[0], id=9, name=downstream, conclusion="success"))
            resume.recover(self.github, self.event)
            self.jobs.pop()
        self.assertFalse(self.posts)

    def test_prefill_checks_fallback_hydrates_and_rejects_mismatched_detail(self):
        self.live["check_suite_id"] = 17
        job = self.jobs[0]
        job.update(name="prefill-pdf (23, 1, 2)", steps=[])
        self.errors = [resume.RUNNER_LOSS]
        check = dict(job, app={"slug": "github-actions"}, check_suite={"id": 17},
                     details_url="https://github.com/example/reports/actions/runs/42/job/8")

        def api(path, method="GET"):
            if "/jobs?" in path:
                raise resume.RecoveryError("github_read_failed")
            if path.startswith("check-suites/17/"):
                return dict(total_count=1, check_runs=[check])
            if path == "actions/jobs/8":
                return dict(job)
            return self.api(path, method)

        self.github.api.side_effect = api
        for conclusion in ("timed_out", "failure"):
            check["conclusion"] = conclusion
            job["conclusion"] = "success"
            with self.assertRaises(resume.IncompleteJobs):
                resume.recover(self.github, self.event)
        self.assertFalse(self.posts)
        job["conclusion"] = "failure"
        resume.recover(self.github, self.event)
        self.assertEqual(self.posts, ["actions/runs/42/rerun-failed-jobs"])

    def institution_fixture(self):
        self.event.update(path=resume.INSTITUTION, event="schedule")
        self.live.update(self.event)
        job = self.jobs[0]
        job.update(name="translate-institution-report (0)", steps=[
            dict(name=name, conclusion=result) for name, result in [
                ("Restore this report and its frozen source identity", "success"),
                ("Restore exact translation progress", "success"),
                ("Translate and render the selected report", "failure"),
                ("Save per-report translation checkpoint", "success"),
                ("Preserve the completed report and PDF privately", "skipped")]])
        for i, (name, result) in enumerate([("fetch-and-build", "skipped"), ("prepare-institution", "success"),
                                            ("source-health", "failure"), ("upload-wechat-drafts", "skipped")], 9):
            self.jobs.append(dict(job, id=i, name=name, conclusion=result, steps=[]))
        key = "_workflow-cache/report-translation/v1/institution-" + ("a" * 32) + "/261211.tar.gz"
        saved = f"2026-12-11T16:46:19Z Uploaded private handoff: key={key}, files=1115, bytes=3000"
        stopped = f"2026-12-11T16:46:08Z ##[error]{resume.BUDGET}\n"
        initial = saved.replace("Uploaded", "Downloaded") + "\n"
        self.log = stopped + saved
        return initial, stopped, saved

    def test_institution_replays_only_before_delivery_with_checkpoint_progress(self):
        initial, stopped, saved = self.institution_fixture()
        for self.log in (saved, stopped, stopped + saved.replace("1115", "0"), initial + stopped + saved):
            resume.recover(self.github, self.event)
        self.log = stopped + saved
        self.jobs[-1]["conclusion"] = "success"
        resume.recover(self.github, self.event)
        self.jobs[-1]["conclusion"] = "skipped"
        self.assertFalse(self.posts)
        self.assertIn("attempt 2", resume.recover(self.github, self.event))
        self.assertEqual(self.posts, ["actions/runs/42/rerun-failed-jobs"])

    def test_quiet_institution_requires_actual_interruption_before_assembly(self):
        initial, stopped, saved = self.institution_fixture()
        self.live["conclusion"] = self.event["conclusion"] = "success"
        worker, build, _, _, upload = self.jobs
        for job in (worker, build, upload, worker["steps"][2]):
            with patch.dict(job, conclusion="success"):
                resume.recover(self.github, self.event)
        with patch.dict(build, conclusion="failure"):
            resume.recover(self.github, self.event)
        self.log = initial + stopped + saved
        resume.recover(self.github, self.event)
        self.assertFalse(self.posts)
        self.log = stopped + saved
        self.assertIn("attempt 2", resume.recover(self.github, self.event))
        self.assertEqual(self.posts, ["actions/jobs/8/rerun"])

    @patch("institution_translation_prefill.merge")
    def test_merge_only_after_verified_stop_and_recheck_producer_before_retry(self, merge):
        self.institution_fixture()
        self.live["run_attempt"] = self.event["run_attempt"] = 2
        self.jobs[-1]["conclusion"] = "success"
        resume.recover(self.github, self.event, prefill_only=True)
        merge.assert_not_called()
        self.jobs[-1]["conclusion"] = "skipped"
        def change_producer(github, event, job, current, directory):
            self.assertTrue(current())
            self.consulting_latest = {"workflow_runs": [{"id": 43}]}
            self.assertFalse(current())
        merge.side_effect = change_producer
        resume.recover(self.github, self.event, prefill_only=True)
        resume.recover(self.github, self.event)
        merge.assert_called_once()
        self.assertFalse(self.posts)
        self.consulting_latest = {"workflow_runs": [{"id": 42}]}
        merge.side_effect = RuntimeError("PreconditionFailed")
        with self.assertRaisesRegex(RuntimeError, "PreconditionFailed"):
            resume.recover(self.github, self.event, prefill_only=True)
        self.assertFalse(self.posts)
        self.assertIn("attempt 3", resume.recover(self.github, self.event))
        resume.recover(self.github, self.event)
        self.assertEqual(self.posts, ["actions/runs/42/rerun-failed-jobs"])
        self.assertEqual(merge.call_count, 2)

    def consulting_fixture(self):
        changes = dict(path=resume.CONSULTING, event="schedule")
        self.event.update(changes)
        self.live.update(changes)
        build, = self.jobs
        build.update(name=resume.CONSULTING_JOB, steps=[
            {"name": resume.CONSULTING_RENDER, "conclusion": "failure"},
            {"name": resume.SAVE_TRANSLATIONS, "conclusion": "success"},
            {"name": "Upload translated reports to private R2 handoff", "conclusion": "skipped"},
        ])
        self.jobs.append(dict(build, id=9, name="upload-wechat-drafts", conclusion="skipped", steps=[]))
        self.timeout = ("2026-12-03T23:10:15Z ##[error]The action 'Build Portal translated report PDFs' "
                        "has timed out after 60 minutes.\n")
        self.saved = ("2026-12-03T23:10:16Z Uploaded private handoff: "
                      "key=_workflow-cache/report-translation/v1/consulting/261204.tar.gz, files=351, bytes=99674\n")

    @patch.object(resume, "datetime")
    def test_scheduled_consulting_timeout_retries_after_same_day_save(self, clock):
        self.consulting_fixture()
        clock.now.return_value.strftime.return_value = "261204"
        self.log = self.timeout + self.saved
        self.assertIn("attempt 2", resume.recover(self.github, self.event))
        self.assertEqual(self.posts, ["actions/runs/42/rerun-failed-jobs"])

    @patch.object(resume, "datetime")
    def test_quiet_consulting_requires_skipped_handoff_and_only_retries_its_worker(self, clock):
        self.consulting_fixture()
        clock.now.return_value.strftime.return_value = "261204"
        self.live["conclusion"] = self.event["conclusion"] = "success"
        self.log = self.timeout + self.saved
        worker, upload = self.jobs
        for job in (worker, upload, worker["steps"][0], worker["steps"][2]):
            with patch.dict(job, conclusion="success"):
                resume.recover(self.github, self.event)
        with patch.dict(worker["steps"][2], conclusion=None):
            resume.recover(self.github, self.event)
        self.log = self.saved
        resume.recover(self.github, self.event)
        self.assertFalse(self.posts)
        self.log = self.timeout + self.saved
        self.assertIn("attempt 2", resume.recover(self.github, self.event))
        self.assertEqual(self.posts, ["actions/jobs/8/rerun"])

    @patch.object(resume, "datetime")
    def test_consulting_recovery_requires_post_timeout_checkpoint_and_skipped_upload(self, clock):
        self.consulting_fixture()
        clock.now.return_value.strftime.return_value = "261204"
        for log in (self.saved, self.saved + self.timeout, self.timeout + self.saved.replace("261204", "261203"),
                    self.timeout + self.saved.replace("files=351", "files=0")):
            self.log = log
            resume.recover(self.github, self.event)
        self.log = self.timeout + self.saved
        resume.recover(self.github, dict(self.event, event="workflow_dispatch"))
        resume.recover(self.github, dict(self.event, run_attempt=2))
        upload = self.jobs.pop()
        resume.recover(self.github, self.event)
        self.jobs.append(dict(upload, conclusion="success"))
        resume.recover(self.github, self.event)
        self.jobs[-1] = upload
        self.consulting_latest = {"workflow_runs": [{"id": 43}]}
        resume.recover(self.github, self.event)
        self.assertFalse(self.posts)


if __name__ == "__main__":
    unittest.main()
