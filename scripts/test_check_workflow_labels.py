import unittest

import yaml

from check_workflow_labels import problems
from github_latest_jobs import IncompleteJobs, named_jobs, named_steps


def entry(title="Queue reconciliation"):
    return {"name": title, "run-name": title}


class LabelTests(unittest.TestCase):
    def test_implicit_raw_and_unreviewed_labels_fail(self):
        for title in (None, "", "${{ github.actor }}", "${{ github.event.head_commit.message }}",
                      "${{ inputs.subject }}", "Run for ExampleCo", "Queue via example.org",
                      "Queue ${{ format('ExampleCo {0}', inputs.date_folder) }}",
                      "Release ${{ inputs['subject'] }}"):
            with self.subTest(title=title):
                row = entry()
                row["run-name"] = title
                errors = list(problems({"one.yml": row}))
                self.assertTrue(errors)
                self.assertNotIn("ExampleCo", str(errors))

    def test_names_describe_components(self):
        for title in ("ExampleCo release", "Example.com update", "Release 34",
                      "Queue", "Daily operation for a private account", 200, None):
            with self.subTest(title=title):
                self.assertTrue(list(problems({"one.yml": entry(title)})))

    def test_review_command_labels_and_manual_descriptions_without_echoing_them(self):
        job = {"name": "Collect data (${{ matrix.profile }})", "steps": [
            {"name": "Check input data", "run": "python scripts/check_inputs.py"}]}
        description = {"description": "Select the input batch"}
        row = dict(entry(), jobs={"collect": job},
                   on={"workflow_dispatch": {"inputs": {"batch": description}}})
        check = lambda: list(problems({"one.yml": row}))
        self.assertEqual(check(), [])
        for item, key, raw in [(job, "name", "Run ExampleVendor"),
                               (job["steps"][0], "name", "${{ github.actor }}"),
                               (description, "description", "Send to https://example.org"),
                               (description, "description", "Publish to @brand"),
                               (description, "description", "Deploy to ExampleVendor")]:
            original = item[key]
            item[key] = raw
            self.assertTrue(check())
            self.assertNotIn(raw, str(check()))
            item[key] = original
        job["steps"][0].pop("name")
        self.assertTrue(check())

    def test_explicit_static_title_and_batch_metadata(self):
        sources = {"first.yml": entry(), "next.yaml": entry("Batch recovery")}
        sources["next.yaml"]["run-name"] = "Batch recovery ${{ inputs.date_folder }} from ${{ inputs.source_run_id }}"
        self.assertEqual(list(problems(sources)), [])

    def test_graph_matches_both_yaml_key_conventions_and_rejects_ambiguous_producers(self):
        for key in ("on", "'on'"):
            following = yaml.safe_load(key + ":\n  workflow_run:\n    workflows: [Queue reconciliation]\n")
            following.update(entry("Output checks"))
            entries = {"next.yaml": following}
            self.assertTrue(list(problems(entries)))
            entries["source.yml"] = entry()
            self.assertEqual(list(problems(entries)), [])
            entries["other.yml"] = entry()
            self.assertTrue(list(problems(entries)))


class LabelReadbackTests(unittest.TestCase):
    def test_exact_labels_preserve_original_evidence_and_keep_work_ids_stable(self):
        metadata = {"number": 5, "conclusion": "success", "status": "completed"}
        current = {"id": 17, "name": "Upload drafts", "run_attempt": 2,
                   "steps": [dict(metadata, name="Input checks")]}
        old = dict(current, name="upload-wechat-drafts", steps=[dict(metadata, name="Validate data")])
        aliases = {"Input checks": "Validate data"}
        self.assertEqual(named_jobs([current], aliases), [old])
        self.assertEqual(named_jobs([old], aliases), [old])
        self.assertEqual(current["name"], "Upload drafts")
        self.assertEqual(current["steps"][0]["name"], "Input checks")
        other = dict(current, name="Upload drafts (manual)")
        self.assertEqual(named_jobs([other]), [other])
        with self.assertRaises(IncompleteJobs):
            named_jobs([current, old], aliases)
        with self.assertRaises(IncompleteJobs):
            named_steps(current["steps"] + old["steps"], aliases)

    def test_malformed_and_duplicate_metadata_stays_visible_to_validators(self):
        self.assertIsNone(named_jobs(None))
        self.assertIsNone(named_steps(None, {}))
        sample = [{}, 4, {"name": "Run"}, {"name": "Run"}]
        self.assertEqual(named_jobs(sample), sample)
        self.assertEqual(named_steps(sample, {}), sample)


if __name__ == "__main__":
    unittest.main()
