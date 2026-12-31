"""Check hosted entry points without accessing a remote calendar."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest import TestCase
from unittest.mock import patch

from queue_runner import run


class RunnerChecks(TestCase):
    @staticmethod
    def simulate_media(update, install, packages=0, hosted=True):
        # No real commands are searchable. Simulate the runner image and all
        # external tools, including the privileged timeout boundary.
        script = Path(__file__).with_name("queue_media.sh").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp, "output")
            script = script.replace("/usr/share/fonts/opentype/noto", tmp)
            for name in ("ffmpeg", "ffprobe"):
                path = Path(tmp, name)
                path.touch(mode=0o700)
            harness = """
            sudo() {
              echo "$*"
              if [[ "$*" == *" update "* ]]; then return "$UPDATE"; fi
              for weight in Regular Bold; do
                echo data > "$PATH/NotoSansCJK-$weight.ttc"
              done
              return "$INSTALL"
            }
            timeout() { echo "$*"; return "$PACKAGES"; }
            """
            env = dict(PATH=tmp, UPDATE=str(update), INSTALL=str(install), PACKAGES=str(packages),
                       GITHUB_ACTIONS=str(hosted).lower(), RUNNER_OS="Linux", GITHUB_OUTPUT=str(output))
            result = subprocess.run([shutil.which("bash"), "-c", harness + script], env=env,
                                    text=True, capture_output=True, timeout=5)
            return result, output.read_text().strip() if output.exists() else ""

    def test_bounded_media_setup_and_text_fallback(self):
        refused, output = self.simulate_media(0, 0, hosted=False)
        self.assertEqual((refused.returncode, output), (2, ""))
        for update, install, packages in [(124, 0, 0), (0, 137, 0), (0, 0, 1), (0, 0, 0)]:
            result, output = self.simulate_media(update, install, packages)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output, "ready=false" if update or install or packages else "ready=true")
            self.assertIn("timeout --signal=TERM --kill-after=15s 75s env", result.stdout)
            self.assertIn("Dir::Etc::sourceparts=-", result.stdout)
            self.assertEqual("timeout --signal=TERM --kill-after=15s 180s env" in result.stdout, not update)
            self.assertEqual("120s python -m pip" in result.stdout, not (update or install))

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
