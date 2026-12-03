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

    def api(self, path, method="GET"):
        if method == "POST":
            self.posts.append(path)
            self.live["run_attempt"] += 1
            raise resume.RecoveryError("rerun_response_unknown")
        if path.endswith("/42"):
            return dict(self.live)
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

    def test_no_retry_for_application_failure_or_unconfirmed_checkpoint(self):
        self.errors = ["translation failed validation"]
        resume.recover(self.github, self.event)
        self.errors = [resume.BUDGET]
        self.jobs[0]["steps"][-1]["conclusion"] = "failure"
        resume.recover(self.github, self.event)
        self.assertFalse(self.posts)

    def test_stale_untrusted_or_exhausted_events_and_started_publish_are_ignored(self):
        for change in (dict(run_attempt=3), dict(head_repository={"full_name": "other/repo"}),
                       dict(head_sha="old"), dict(head_branch="other"), dict(conclusion="cancelled")):
            resume.recover(self.github, dict(self.event, **change))
        self.jobs.append(dict(self.jobs[0], id=9, name="publish-customer-content / publish", conclusion="success"))
        resume.recover(self.github, self.event)
        self.assertFalse(self.posts)


if __name__ == "__main__":
    unittest.main()
