"""Check hosted entry points without accessing a remote calendar."""
from contextlib import redirect_stdout
import io
import os
from unittest import TestCase
from unittest.mock import patch

from queue_runner import run


class RunnerChecks(TestCase):
    def test_queue_arguments_are_scoped(self):
        with patch("buffer_dispatch.main", return_value=0) as primary, \
                patch("buffer_profile.main", return_value=True) as auxiliary:
            for profile in ("primary", "auxiliary"):
                with patch.dict(os.environ, QUEUE_KEY="test-key", QUEUE_SETTINGS="settings"):
                    args = ["--apply"] if profile == "primary" else []
                    self.assertEqual(run(profile, args), 0)
                    self.assertNotIn("QUEUE_KEY", os.environ)
                    self.assertNotIn("QUEUE_SETTINGS", os.environ)
            primary.assert_called_once_with(["--apply"], key="test-key", raw="settings")
            auxiliary.assert_called_once_with(key="test-key", raw="settings")

    def test_runner_does_not_echo_provider_errors(self):
        with patch.dict(os.environ, QUEUE_KEY="test-key", QUEUE_SETTINGS="settings", GITHUB_STEP_SUMMARY=""), \
                patch("buffer_profile.main", side_effect=ValueError("sensitive input")), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(run("auxiliary", []), 1)
        self.assertEqual(out.getvalue().strip(), "ValueError")
