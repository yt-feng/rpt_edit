"""Offline tests for the MacroNotes daily production ledger."""
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import macronotes_history as history

TODAY = date(2026, 12, 13)
REPO = "example/news"
SOURCE = {"id": 45, "full_name": REPO}
ARTICLE = "a0b1c2d3" * 3


def run_row(number=7, **kwargs):
    row = dict(id=number, event="schedule", head_branch="main", repository=SOURCE,
               head_repository=SOURCE, created_at="2026-12-13T00:01:00Z",
               path=".github/workflows/macronotes-daily.yml", status="in_progress")
    return {**row, **kwargs}


def artifact(number=1, run_id=7, day="20261213", article=ARTICLE, expired=False):
    return dict(id=number, name=f"macronotes-{day}-{article}", expired=expired,
                workflow_run=dict(id=run_id, head_branch="main", repository_id=45,
                                  head_repository_id=45), size_in_bytes=456)


def listing(key, *rows):
    return {key: list(rows), "total_count": len(rows)}


class HistoryTest(unittest.TestCase):
    def test_filter_runs_and_include_failed_and_active_retries(self):
        rows = listing("workflow_runs", run_row(), run_row(8, event="workflow_dispatch",
                       status="completed", conclusion="failure", run_attempt=2,
                       created_at="2026-12-04T16:00:00Z"),
                       run_row(9, event="pull_request"), run_row(10, event="push"),
                       run_row(11, head_branch="feature"),
                       run_row(12, head_repository={"id": 9, "full_name": "other/news"}),
                       run_row(13, path=".github/workflows/other.yml"),
                       run_row(14, created_at="2026-12-04T15:59:59Z"),
                       run_row(15, created_at="2026-12-13T16:00:00Z"))
        today, old = artifact(), artifact(2, 8, "20261205", "0" * 24, expired=True)
        pages = [rows, listing("artifacts", today), listing("artifacts", old)]
        with patch.object(history, "_get", side_effect=pages) as fetch:
            result = history.find_artifacts(REPO, TODAY)
        self.assertEqual(result, {"20261213": today, "20261205": old})
        urls = [urlsplit(call.args[0]) for call in fetch.call_args_list]
        self.assertEqual([u.path for u in urls], [f"repos/{REPO}/actions/{path}" for path in (
            "workflows/macronotes-daily.yml/runs", "runs/7/artifacts", "runs/8/artifacts")])
        params = parse_qs(urls[0].query)
        self.assertEqual(params["branch"], ["main"])
        self.assertEqual(params["created"], ["2026-12-04T16:00:00Z..2026-12-13T15:59:59Z"])
        self.assertNotIn("status", params)

    def test_empty_first_run_and_exact_names(self):
        ignored = listing("artifacts", artifact(1, article=ARTICLE.upper()),
                          artifact(2, article=ARTICLE[:-1]), artifact(3, article=ARTICLE + "a"),
                          artifact(4, day="20261204"), artifact(5, day="20261214"),
                          {"id": 6, "name": "diagnostics"})
        for pages in ([listing("workflow_runs")], [listing("workflow_runs", run_row()), ignored]):
            with patch.object(history, "_get", side_effect=pages):
                self.assertEqual(history.find_artifacts(REPO, TODAY), {})

    def test_prefer_available_newest_duplicate(self):
        pages = [listing("workflow_runs", run_row(), run_row(8)),
                 listing("artifacts", artifact(1), artifact(3, expired=True)),
                 listing("artifacts", artifact(2, 8))]
        with patch.object(history, "_get", side_effect=pages):
            self.assertEqual(history.find_artifacts(REPO, TODAY), {"20261213": artifact(2, 8)})

    def test_conflicts_partial_lists_and_mismatched_metadata_stop(self):
        for page in (listing("artifacts", artifact(), artifact(2, article="e" * 24)),
                     listing("artifacts", artifact(run_id=11)), {}, {"total_count": 2, "artifacts": []},
                     listing("artifacts", artifact(), artifact())):
            with patch.object(history, "_get", side_effect=[listing("workflow_runs", run_row()), page]):
                with self.assertRaises(RuntimeError):
                    history.find_artifacts(REPO, TODAY)

    def test_artifact_pagination(self):
        rows = [{"id": i, "name": "debug"} for i in range(1, 101)]
        pages = [listing("workflow_runs", run_row()), {"total_count": 101, "artifacts": rows},
                 {"total_count": 101, "artifacts": [artifact(101)]}]
        with patch.object(history, "_get", side_effect=pages) as fetch:
            self.assertEqual(history.find_artifacts(REPO, TODAY), {"20261213": artifact(101)})
        self.assertIn("page=2", fetch.call_args.args[0])

    @patch("macronotes_history.time.sleep")
    @patch("macronotes_history.subprocess.run")
    def test_bounded_retries_get_only(self, command, sleep):
        timeout = subprocess.TimeoutExpired("gh", 30)
        command.side_effect = [timeout, subprocess.CompletedProcess([], 0, b"not json"),
                               subprocess.CompletedProcess([], 0, b'{"total_count":0,"workflow_runs":[]}')]
        self.assertEqual(history.find_artifacts(REPO, TODAY), {})
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
        self.assertEqual(command.call_args.args[0][:4], ["gh", "api", "--method", "GET"])
        command.side_effect = subprocess.CalledProcessError(1, "gh")
        with self.assertRaises(RuntimeError):
            history.find_artifacts(REPO, TODAY)
        self.assertEqual(command.call_count, 6)

    @patch.dict(os.environ, GH_TOKEN="test-only", GITHUB_REPOSITORY=REPO)
    @patch("macronotes_history.find_artifacts")
    def test_cli_preserves_history_on_failure(self, find):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.json"
            with patch.object(sys, "argv", ["script", "--output", str(path)]):
                find.return_value = {"20261213": artifact()}
                history.main()
                find.side_effect = RuntimeError("incomplete inventory")
                with patch("sys.stderr"), self.assertRaises(SystemExit) as err:
                    history.main()
                self.assertNotEqual(err.exception.code, 0)
                self.assertEqual(json.loads(path.read_text()), {"20261213": ARTICLE})


if __name__ == "__main__":
    unittest.main()
