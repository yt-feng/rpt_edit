import unittest
from unittest.mock import Mock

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


if __name__ == "__main__":
    unittest.main()
