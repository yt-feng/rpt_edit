import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pdf_line_prefill as prefill
import plan_pdf_prefill as planner
import portal_translation_shards as shards
import private_workflow_handoff as handoff


class PlanningTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.date = self.root / "xhs_notes/dropbox/261202"
        reports = []
        for number in range(1, 7):
            relative = f"shard_{int(number > 4)}/report-{number}"
            source = self.date / relative
            source.mkdir(parents=True)
            text = f"Document {number}".encode()
            (source / "source_mineru.md").write_bytes(text)
            (source / "private.txt").write_text("irrelevant")
            shards.write_json(source / "status.json", {"private": "irrelevant"})
            reports.append({"global_index": number, "relative_dir": relative,
                            "source_sha256": hashlib.sha256(text).hexdigest()})
        self.plan = {"schema_version": 1, "date_folder": self.date.name, "reports_per_shard": 2,
                     "shard_count": 3, "selected_count": 6, "reports": reports}
        self.plan["plan_sha256"] = hashlib.sha256(json.dumps(self.plan, sort_keys=True).encode()).hexdigest()
        self.path = self.root / "plan.json"
        shards.write_json(self.path, self.plan)

    def test_matrix_budget_preserves_reports_and_original_group_numbers(self):
        estimates = {n: 16 for n in range(1, 65)}
        counts = planner.allocate_parts(estimates)
        self.assertEqual(counts, {n: 4 for n in estimates})
        rows = planner.matrix(self.plan, counts)["include"]
        self.assertEqual(len(rows), 256)
        self.assertEqual(rows[11], {"report": 3, "shard": 1, "part": 3, "parts": 4})
        self.assertEqual(planner.allocate_parts({1: 1, 2: 7}), {2: 7})
        many = planner.allocate_parts({n: n for n in range(1, 200)})
        self.assertEqual(sum(many.values()), 256)
        self.assertIn(199, many)

    def test_short_only_cli_produces_empty_matrix_without_storage(self):
        output = self.root / "outputs"
        with patch.dict(os.environ, GITHUB_OUTPUT=str(output)), patch.object(
            sys, "argv", ["planner", "plan", "--plan", str(self.path), "--date-dir", str(self.date)]
        ), patch.object(handoff, "build_r2_client", side_effect=AssertionError):
            planner.main()
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["plan_sha256"], self.plan["plan_sha256"])
        self.assertEqual(json.loads(values["prefill_matrix"]), {"include": []})
        self.assertEqual(json.loads(values["prefill_counts"]), {})

    def test_continuation_skips_finished_downloads_each_needed_source_once(self):
        saved = ["result/translated_2.tar.gz", "result/by-report/2/translated_0.tar.gz"]

        def download(key, destination):
            self.assertEqual(destination.parts[-4:], ("xhs_notes", "dropbox", "261202", "shard_0"))
            shutil.copytree(self.date / "shard_0", destination)

        with patch.object(handoff, "list_keys", return_value=saved), patch.object(
            handoff, "download_directory", side_effect=download
        ) as fetch, patch.object(prefill, "estimate_parts", return_value=3), patch.object(
            handoff, "build_r2_client"
        ), patch.object(handoff, "r2_bucket"), patch.object(planner, "publish_bundle") as publish:
            counts = planner.plan_prefill(self.plan, None, "source", "result", [1, 2, 4, 5], True)
            self.assertEqual(counts, {1: 3, 4: 3})
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(fetch.call_args.args[0], "source/shard_0.tar.gz")
            self.assertEqual([call.args[1] for call in publish.call_args_list], [1, 4])
            self.assertEqual([r["global_index"] for r in planner.pending(self.plan, [1], False, "result")], [3, 4])

    def test_reject_invalid_selection_and_changed_source(self):
        for indices in ([0], [7], [1, 1], [True], ["1"]):
            with self.subTest(indices=indices), self.assertRaises(ValueError):
                list(planner.pending(self.plan, indices, True, None))
        (self.date / "shard_0/report-1/source_mineru.md").write_text("changed")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            planner.plan_prefill(self.plan, self.date, None, None, None, False)

    def test_bundle_round_trip_is_minimal_verified_and_safe_to_retry(self):
        source = self.date / "shard_0/report-1"
        archive = self.root / "saved.tar.gz"
        key = planner.bundle_key(self.plan["plan_sha256"], 1)

        def store(**kwargs):
            self.assertEqual((kwargs["Key"], kwargs["IfNoneMatch"]), (key, "*"))
            if archive.exists():
                error = FileExistsError()
                error.response = {"Error": {"Code": "PreconditionFailed"}}
                raise error
            archive.write_bytes(kwargs["Body"].read())

        def download(name, destination, **kwargs):
            self.assertEqual(name, key)
            handoff.extract_archive(archive, destination)

        from unittest.mock import Mock
        client = Mock(put_object=store)
        target = self.root / "restored/261202"
        plan_path = self.root / "restored/plan.json"
        with patch.object(prefill, "prepare_document", return_value="clean") as clean, patch.object(
            handoff, "download_directory", side_effect=download
        ):
            planner.publish_bundle(self.plan, 1, source, client, "bucket")
            planner.publish_bundle(self.plan, 1, source, client, "bucket")
            clean.return_value = "changed"
            with self.assertRaisesRegex(ValueError, "differs"):
                planner.publish_bundle(self.plan, 1, source, client, "bucket")
            planner.restore(plan_path, target, self.plan["plan_sha256"], 1)
        self.assertEqual(shards.load_plan(plan_path), self.plan)
        directory = target / "shard_0/report-1"
        self.assertEqual({p.name for p in directory.iterdir()},
                         {"source_mineru.md", "status.json", "prefill_clean.md", "prefill_clean.sha256"})
        self.assertEqual(json.loads((directory / "status.json").read_text()), {})
        self.assertEqual((directory / "prefill_clean.md").read_text(), "clean")
        self.assertFalse((target / "shard_0/report-2").exists())


if __name__ == "__main__":
    unittest.main()
