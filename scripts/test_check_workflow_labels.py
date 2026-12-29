import unittest

import yaml

from check_workflow_labels import problems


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


if __name__ == "__main__":
    unittest.main()
