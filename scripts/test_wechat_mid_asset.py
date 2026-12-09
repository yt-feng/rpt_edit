"""Keep the private WeChat article card scoped to draft uploads."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/materialize_private_social_asset.sh"
MID_SHA256 = "66c4ff0ed10e6e305c9230660b91ba0e9b75bbf7f1f7f9c9676051515160a00b"


class WechatMidAssetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assets = self.root / "prompts/private_assets"
        self.assets.mkdir(parents=True)
        self.mid = self.root / "prompts/zsxq_mid.jpg"
        self.footer = self.root / "prompts/zsxq_img.jpg"
        self.env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(self.root),
                    "PORTAL_PRIVATE_PUBLISH_ASSET_KEY": secrets.token_hex(24)}
        self.encrypt("social-card", b"\xff\xd8\xfffooter", "PORTAL_PRIVATE_PUBLISH_ASSET_KEY")

    def encrypt(self, name, payload, key):
        subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-md", "sha256",
                        "-pass", f"env:{key}", "-out", str(self.assets / f"{name}.jpg.enc")],
                       input=payload, env=self.env, check=True)

    def materialize(self, *args, script=SCRIPT):
        result = subprocess.run(["bash", str(script), "prompts", *args], cwd=self.root,
                                env=self.env, capture_output=True, text=True)
        self.assertFalse(list(self.root.glob("portal-private-social.*")))
        for key, value in self.env.items():
            if key.endswith("_KEY"):
                self.assertNotIn(value, result.stdout + result.stderr)
        return result

    def test_footer_only_needs_no_mid_card_or_key(self):
        result = self.materialize()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.footer.read_bytes(), b"\xff\xd8\xfffooter")
        self.assertFalse(self.mid.exists())

    def test_live_upload_rejects_missing_key_and_unexpected_image(self):
        self.mid.write_bytes(b"stale")
        self.assertNotEqual(self.materialize("--wechat").returncode, 0)
        self.assertFalse(self.mid.exists())
        self.env["WECHAT_MID_CARD_KEY"] = secrets.token_hex(24)
        self.encrypt("mid-card", b"\xff\xd8\xffwrong image", "WECHAT_MID_CARD_KEY")
        result = self.materialize("--wechat")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("failed validation", result.stderr)
        self.assertFalse(self.mid.exists())

    def test_separate_keys_and_owner_only_file(self):
        self.env["WECHAT_MID_CARD_KEY"] = secrets.token_hex(24)
        card = b"\xff\xd8\xfffixture"
        self.encrypt("mid-card", card, "WECHAT_MID_CARD_KEY")
        # Exercise the success path without checking private plaintext into git.
        fixture = self.root / "materialize.sh"
        fixture.write_text(SCRIPT.read_text().replace(MID_SHA256, hashlib.sha256(card).hexdigest()))
        result = self.materialize("--wechat", script=fixture)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.mid.read_bytes(), card)
        self.assertEqual(self.mid.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.footer.read_bytes(), b"\xff\xd8\xfffooter")


class WechatMidAssetWorkflowTests(unittest.TestCase):
    def test_only_draft_uploads_receive_the_secret_and_cleanup_precedes_archiving(self):
        self.assertIn("prompts/zsxq_mid.jpg", (ROOT / ".gitignore").read_text().splitlines())
        bundle = ROOT / "prompts/private_assets/mid-card.jpg.enc"
        self.assertEqual(bundle.read_bytes()[:8], b"Salted__")
        uploads = 0
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            text = path.read_text()
            if path.name == "wechat-pipeline-regression.yml":
                jobs = yaml.safe_load(text)["jobs"]
                self.assertNotIn("WECHAT_MID_CARD_KEY", str(jobs["regression"]))
                example = jobs["public-editorial-example"]
                self.assertIn("workflow_dispatch", example["if"])
                self.assertIn("trap 'rm -f", str(next(s["run"] for s in example["steps"] if "--wechat" in s.get("run", ""))))
                continue
            if "materialize_private_social_asset.sh" not in text:
                self.assertNotIn("WECHAT_MID_CARD_KEY", text)
                continue
            if path.name.startswith("market-views-") or path.name == "wechat-draft-image-repair.yml":
                self.assertNotIn("WECHAT_MID_CARD_KEY", text)
                self.assertNotIn("prompts --wechat", text)
                continue
            for job in yaml.safe_load(text)["jobs"].values():
                steps = job.get("steps", [])
                for i, step in enumerate(steps):
                    if "materialize_private_social_asset.sh" not in step.get("run", ""):
                        continue
                    uploads += 1
                    with self.subTest(workflow=path.name, step=i):
                        self.assertIn("prompts --wechat", step["run"])
                        self.assertEqual(step["env"]["WECHAT_MID_CARD_KEY"], "${{ secrets.WECHAT_MID_CARD_KEY }}")
                        if "      dry_run:\n" in text:
                            self.assertIn("!inputs.dry_run", step["if"])
                        if path.name == "portal-wechat-draft-maintenance.yml":
                            self.assertIn("inputs.reupload", step["if"])
                        after = steps[i + 1:]
                        cleanup = next(j for j, item in enumerate(after)
                                       if "rm -f -- prompts/zsxq_mid.jpg" in item.get("run", ""))
                        self.assertIn("always()", after[cleanup]["if"])
                        self.assertTrue(any("WECHAT_MP_APPID" in item.get("env", {}) for item in after[:cleanup]))
                        self.assertFalse(any("uses" in item for item in after[:cleanup]))
        self.assertGreaterEqual(uploads, 11)


if __name__ == "__main__":
    unittest.main()
