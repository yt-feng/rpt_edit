"""Exercise the Institution prefill boundary without a model, credentials or a network."""
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import institution_translation_prefill as prefill
from recover_neutral_runner_loss import RecoveryError


class PrefillTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.job = dict(id=22, run_id=42, run_attempt=1, name="translate-institution-report (0)",
                        head_sha="b"*40, conclusion="failure")
        repo = dict(full_name="example/reports")
        self.run = dict(id=42, run_attempt=2, head_sha="b"*40, repository=repo, head_repository=repo,
                        head_branch="main", event="schedule", path=prefill.recovery.INSTITUTION,
                        status="in_progress")
        self.gh = Mock(repository=repo["full_name"])
        self.record = dict(global_index=1, relative_dir="0001-ADB_report", source_method="mineru",
                           source_markdown="source_mineru.md", source_provenance_sha256=None,
                           source_sha256=hashlib.sha256(b"Paper").hexdigest())
        self.plan = dict(schema_version=4, date_folder="261211", reports_per_shard=1,
                         selected_count=1, source_count=1, shard_count=1, reports=[self.record])
        self.plan["plan_sha256"] = hashlib.sha256(json.dumps(self.plan, sort_keys=True).encode()).hexdigest()
        self.key = prefill.checkpoint_key("institution-"+self.record["source_sha256"][:32], "261211")
        self.source = (self.plan, self.record, "prefix", self.key, 1)
        self.keys = prefill.part_keys(42, self.plan, self.record)

    def test_requires_original_unsubmitted_failure_and_matching_active_retry(self):
        jobs = [self.job, dict(name="prepare-institution", conclusion="success"),
                dict(name="fetch-and-build", conclusion="skipped"),
                dict(name="upload-wechat-drafts", conclusion="skipped")]
        active = dict(self.job, run_attempt=2, status="in_progress")
        latest = dict(workflow_runs=[dict(id=42)])
        def api(path):
            if "workflows/" in path:
                return latest
            if "/jobs?" in path:
                rows = jobs if "/attempts/1/" in path else [active]
                return dict(jobs=rows, total_count=len(rows))
            return self.run
        self.gh.api.side_effect = api
        with patch.object(prefill.recovery, "interrupted_institution", return_value=True):
            self.assertEqual(prefill.candidate(self.gh, "42"), (self.run, self.job))
            with patch.dict(self.run, run_attempt=1, status="completed", conclusion="success"):
                self.assertEqual(prefill.candidate(self.gh, "42"), (self.run, self.job))
                for job in (self.job, jobs[2], jobs[3]):
                    with patch.dict(job, conclusion="success"):
                        self.assertIsNone(prefill.candidate(self.gh, "42"))
                with patch.dict(jobs[2], conclusion="failure"):
                    self.assertIsNone(prefill.candidate(self.gh, "42"))
            with patch.dict(self.run, event="workflow_dispatch"):
                with self.assertRaises(RecoveryError):
                    prefill.candidate(self.gh, "42")
            with patch.dict(self.run, head_repository=dict(full_name="fork/reports")):
                with self.assertRaises(RecoveryError):
                    prefill.candidate(self.gh, "42")
            with patch.dict(jobs[-1], conclusion="success"):
                self.assertIsNone(prefill.candidate(self.gh, "42"))
            with patch.dict(active, status="completed"):
                self.assertIsNone(prefill.candidate(self.gh, "42"))
            with patch.dict(latest, workflow_runs=[dict(id=43)]):
                self.assertIsNone(prefill.candidate(self.gh, "42"))
            jobs.append(dict(self.job, name="translate-institution-report (2)"))
            self.assertIsNone(prefill.candidate(self.gh, "42"))

    def test_frozen_source_and_policy_must_match_the_failed_worker(self):
        prefix = "_private-workflow-handoff/institutions/42/261211"
        log = (f"tZ   ref: {self.run['head_sha']}\n"
               f"tZ Downloaded private handoff: key={prefix}/translation-plan.tar.gz, files=2,\n"
               f"tZ Downloaded private handoff: key={prefix}/source_0.tar.gz, files=1,\n"
               f"tZ ##[group]Run actions/checkout@v4\ntZ   ref: {'f'*40}\n"
               f"tZ ##[error]{prefill.recovery.BUDGET}\n"
               f"tZ Uploaded private handoff: key={self.key}, files=1, bytes=100")
        self.gh.api.return_value = log
        with patch.object(prefill.handoff, "download_directory",
                          side_effect=lambda key, dst: prefill.shards.write_json(dst/"plan.json", self.plan)):
            data = prefill.source(self.gh, self.run, self.job, self.temp)
            self.assertEqual(data[3:], (self.key, 1))
            for old, new in [("source_0", "source_1"), ("42/", "41/"), ("b"*40, "c"*40),
                             (self.record["source_sha256"][:32], "0"*32)]:
                self.gh.api.return_value = log.replace(old, new)
                with self.assertRaises(RecoveryError):
                    prefill.source(self.gh, self.run, self.job, self.temp)
        self.gh.api.side_effect = [dict(tree=[dict(type="tree", path="scripts", sha="abc")]),
                                   dict(tree=[], truncated=False)]
        with self.assertRaises(RecoveryError):
            prefill.policy(self.gh, "revision")
        self.assertNotEqual(self.keys, prefill.part_keys(41, self.plan, self.record))
        with patch.object(prefill, "policy", return_value="changed"):
            self.assertNotEqual(self.keys, prefill.part_keys(42, self.plan, self.record))

    def test_only_invalid_or_missing_parts_are_recomputed(self):
        with patch.object(prefill.cache, "collect", side_effect=[
            True, ValueError("Invalid private translation part receipt"), False,
            RuntimeError("R2 checksum verification failed for part"), RuntimeError("network unavailable"),
        ]):
            memo = Path("hymt")
            self.assertEqual([prefill.completed_part(memo, key) for key in self.keys[:4]],
                             [True, False, False, False])
            with self.assertRaisesRegex(RuntimeError, "network"):
                prefill.completed_part(memo, self.keys[4])

    def test_optional_merge_has_a_separate_timeout_and_no_submission(self):
        import yaml
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        job = yaml.safe_load((workflows/"resume-interrupted-pdf-workers.yml").read_text())["jobs"]["resume"]
        merge, resume = job["steps"][-2:]
        self.assertTrue(merge["continue-on-error"])
        self.assertIn("--prefill-only", merge["run"])
        self.assertNotIn("--prefill-only", resume["run"])
        self.assertEqual(set(resume["env"]), {"GH_TOKEN"})
        self.assertGreaterEqual(job["timeout-minutes"] - sum(step["timeout-minutes"]
                                for step in job["steps"] if step.get("continue-on-error")), 10)
        setup = (workflows/"institution-translation-prefill.yml").read_text()
        config = yaml.safe_load(setup)
        self.assertEqual(set(config["permissions"].values()), {"read"})
        for check in (config["jobs"]["plan"], job):
            self.assertIn("workflow_run.conclusion == 'success'", check["if"])
            self.assertIn("workflow_run.event == 'schedule'", check["if"])
            self.assertIn("workflow_run.conclusion == 'success'", check["continue-on-error"])
        plan = config["jobs"]["plan"]["steps"]
        gate = next(s for s in plan if s.get("id") == "check")
        self.assertEqual(set(gate["env"]), {"GH_TOKEN"})
        for step in plan[plan.index(gate)+1:]:
            self.assertEqual(step["if"], "steps.check.outputs.eligible == 'true'")
        for field in ("DEEPSEEK", "WECHAT", "rerun-failed-jobs"):
            self.assertNotIn(field, setup)

    def test_worker_writes_only_its_isolated_part_and_skips_a_verified_part(self):
        bundle = self.temp / "bundle"
        def restore(key, dst):
            if dst == bundle:
                prefill.shards.write_json(dst / "plan.json", self.plan)
                report = dst / "report"
                report.mkdir()
                (report / "source_mineru.md").write_text("Paper")
                (report / "prefill_clean.md").write_text("Text")
                (report / "prefill_clean.sha256").write_text(hashlib.sha256(b"Text").hexdigest())
            else:
                self.assertEqual(key, self.key)
                dst.mkdir()
        with (patch.object(prefill.handoff, "download_directory", side_effect=restore),
              patch.object(prefill.cache, "collect", return_value=False) as existing,
              patch.object(prefill.pdf_line_prefill, "prefill", return_value={}) as translate,
              patch.object(prefill.cache, "save") as save):
            args = (self.temp, "42", self.plan["plan_sha256"], 1, 0)
            prefill.prefill(*args)
            translate.assert_called_once_with("Text", self.temp/"cache/hymt", 0, prefill.PARTS)
            save.assert_called_once_with(self.temp/"cache", Path("hymt"), self.keys[0], complete=True)
            existing.return_value = True
            for directory in (bundle, self.temp/"261211"):
                shutil.rmtree(directory)
            prefill.prefill(*args)
            self.assertEqual(translate.call_count, 1)
            self.assertEqual(save.call_count, 1)

    def test_merge_is_complete_additive_and_conditional_on_unchanged_object(self):
        client = Mock()
        etag = '"original"'
        head = {"ETag": etag}
        client.head_object.side_effect = lambda **k: dict(head)
        def put(**kwargs):
            self.assertEqual(kwargs["IfMatch"], etag)
            self.assertEqual(kwargs["Key"], self.key)
            head["Metadata"] = kwargs["Metadata"]
        client.put_object.side_effect = put
        def restore(key, dest, **kwargs):
            self.assertEqual(key, self.key)
            dest.mkdir()
            (dest/"original").write_text("untouched")
            return 1
        def collect(directory, memo, keys, *, require_complete):
            self.assertTrue(require_complete)
            self.assertEqual(keys, self.keys)
            (directory/"added.json").write_text("{}")
        with (patch.object(prefill, "source", return_value=self.source),
              patch.object(prefill, "policy", return_value="policy"),
              patch.object(prefill, "part_keys", return_value=self.keys),
              patch.object(prefill.handoff, "build_r2_client", return_value=client),
              patch.object(prefill.handoff, "r2_bucket", return_value="test"),
              patch.object(prefill.handoff, "download_directory", side_effect=restore),
              patch.object(prefill.handoff, "list_keys", return_value=self.keys[:-1]) as listed,
              patch.object(prefill.cache, "collect", side_effect=collect) as parts):
            def merge(name, current=True):
                target = self.temp / name
                target.mkdir()
                prefill.merge(self.gh, self.run, self.job, lambda: current, target)
            merge("incomplete")
            parts.assert_not_called()
            listed.return_value = self.keys
            with self.assertRaises(RecoveryError):
                merge("stale", False)
            client.put_object.assert_not_called()
            merge("complete")
            self.assertEqual((self.temp/"complete/checkpoint/original").read_text(), "untouched")
            client.put_object.assert_called_once()
            client.put_object.reset_mock()
            client.put_object.side_effect = RuntimeError("PreconditionFailed")
            with self.assertRaisesRegex(RuntimeError, "PreconditionFailed"):
                merge("conflict")
            client.put_object.assert_called_once()
            self.assertEqual(client.put_object.call_args.kwargs["IfMatch"], etag)


if __name__ == "__main__":
    unittest.main()
