import unittest

import yaml

from check_workflow_labels import action_labels, new_entry_errors, problems, step_labels, valid_detail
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

    def test_new_entry_points_use_functional_names_without_renaming_existing_callers(self):
        existing = {"original-filename.yml"}
        files = {"original-filename.yml": entry(), "queue-reconciliation.yaml": entry()}
        self.assertEqual([], list(new_entry_errors(files, existing)))
        for changed in ("queue-exampleco.yml", "report_guide.yml", "upload-123.yml", "Queue-review.yml"):
            with self.subTest(changed=changed):
                errors = list(new_entry_errors({changed: entry()}, existing))
                self.assertEqual(len(errors), 1)
                self.assertNotIn(changed, errors[0])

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
                               (description, "description", "Run via examplevendor"),
                               (job, "name", "Review étude"),
                               (job["steps"][0], "name", "12345"),
                               (description, "description", "Deploy to ExampleVendor")]:
            original = item[key]
            item[key] = raw
            self.assertTrue(check())
            self.assertNotIn(raw, str(check()))
            item[key] = original
        job["steps"][0].pop("name")
        self.assertTrue(check())

    def test_shared_actions_review_input_output_and_nested_commands(self):
        action = {"name": "Check data", "description": "Check common input files",
                  "inputs": {"source": {"description": "Select a batch"}},
                  "outputs": {"result": {"description": "Report item count"}},
                  "runs": {"using": "composite", "steps": [{"name": "Set up tools", "run": "run_setup"}]}}
        self.assertTrue(all(map(valid_detail, action_labels(action))))
        for item, field in [(action, "name"), (action, "description"),
                            (action["inputs"]["source"], "description"),
                            (action["outputs"]["result"], "description"),
                            (action["runs"]["steps"][0], "name")]:
            original = item[field]
            item[field] = "Run ExampleVendor"
            self.assertFalse(all(map(valid_detail, action_labels(action))))
            item[field] = original

    def test_implicit_command_labels_are_limited_to_simple_setup(self):
        for step in [{"run": "git --version"}, {"run": "python3 -m pip install 'requests>=2.32,<3'"},
                     {"uses": "actions/checkout@v4"}]:
            self.assertEqual([], list(step_labels([step])))
        for step in [{"uses": "./.github/actions/example"}, {"run": "python tool.py"},
                     {"run": "python -m pip install app && run_task"}, {"run": "echo raw"},
                     {"run": "python -m pip install -r inputs/project.txt"},
                     {"run": "python -m pip install app\nrun_task"}]:
            self.assertEqual([None], list(step_labels([step])))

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
