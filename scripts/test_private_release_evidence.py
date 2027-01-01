from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import private_release_evidence as evidence


class Store:
    def upload_file(self, path, bucket, key, ExtraArgs):
        self.address = bucket, key
        self.options = ExtraArgs
        self.payload = Path(path).read_bytes()

    def get_object(self, Bucket, Key):
        if (Bucket, Key) != self.address:
            raise KeyError("unexpected object")
        return {"Body": io.BytesIO(self.payload), "ContentLength": len(self.payload)}


class PrivateEvidence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.public = self.root / "receipt"
        self.private = self.root / "source"
        self.candidate = self.private / "candidate"
        self.candidate.mkdir(parents=True)
        self.store = Store()
        self.args = ("validation", "1212", "2", self.store, "example")
        self.source = "example.invalid/private-input"
        (self.candidate / "entry.html").write_text(self.source)
        self.record = self.public / evidence.RECEIPT

    def test_exact_approved_version_and_private_restore(self):
        common = dict(schema_version=1, operation="migrate", commit_sha="a"*40, static_tree_sha256="b"*64)
        shadow = dict(schema_version=1, release_id="f"*32, tree_sha256="b"*64)
        for name, doc in {
            "multilingual-review-identity": dict(common, index_policy={"url": self.source},
                                               index_policy_sha256="c"*64, chinese_parity_sha256="d"*64),
            "extended-locale-review-identity": dict(common, locales=[self.source], candidate_ids={"x": self.source},
                                                  source_generation="e"*64, pages_per_locale=2),
            "shadow-preview": dict(shadow, worker_name=self.source, preview_url=self.source),
            "shadow-http-audit": dict(shadow, base_url=self.source, sample_count=23),
        }.items():
            (self.candidate / (name + ".json")).write_text(json.dumps(dict(doc, extra=self.source)))
        evidence.pack(self.private, self.public, *self.args)
        self.assertIn("private", self.store.options["CacheControl"])
        self.assertIn("/1212/2/validation/", self.store.address[1])
        self.assertFalse((self.public / "candidate/entry.html").exists())
        for path in self.public.rglob("*.json"):
            self.assertNotIn(self.source, path.read_text())
        preview = self.public / "candidate/shadow-preview.json"
        self.assertEqual(json.loads(preview.read_text())["preview_url"], evidence.fingerprint(self.source))
        evidence.restore(self.public, *self.args)
        for path in self.candidate.iterdir():
            self.assertEqual(path.read_bytes(), (self.public / "candidate" / path.name).read_bytes())

    def test_untrusted_run_and_altered_content_stop_before_restore(self):
        evidence.pack(self.private, self.public, *self.args)
        record = json.loads(self.record.read_text())
        for key, value in {"kind": "diagnostics", "run": "1200", "attempt": "1",
                           "bytes": 0, "sha256": "../input", "path": "other"}.items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                evidence.location(dict(record, **{key: value}), *self.args[:3])
        data = self.store.payload
        for broken in [data[:-1], b"x" + data[1:]]:
            self.store.payload = broken
            with self.assertRaises(ValueError):
                evidence.restore(self.public, *self.args)
            self.assertFalse((self.public / "candidate").exists())

    def test_untrusted_receipt_cannot_override_review(self):
        (self.candidate / "shadow-preview.json").write_text(json.dumps(dict(
            schema_version=1, release_id="f"*32, tree_sha256="b"*64, worker_name="x", preview_url="y")))
        evidence.pack(self.private, self.public, *self.args)
        (self.public / "candidate/shadow-preview.json").write_text("{}")
        with self.assertRaises(ValueError):
            evidence.restore(self.public, *self.args)
        self.assertFalse((self.public / "candidate/entry.html").exists())

    def test_no_public_output_on_incomplete_upload(self):
        self.store.upload_file = lambda *args, **kwargs: None
        self.store.address = ("", "")
        with self.assertRaises(KeyError):
            evidence.pack(self.private, self.public, *self.args)
        self.assertFalse(self.public.exists())

    def test_archive_paths_and_links(self):
        (self.candidate / "link").symlink_to(self.candidate / "entry.html")
        with self.assertRaises(ValueError):
            evidence.pack(self.private, self.public, *self.args)
        for name in ("../outside", "/outside", "two//levels", evidence.RECEIPT):
            with zipfile.ZipFile(io.BytesIO(), "w") as output:
                output.writestr(name, "test")
                with self.assertRaises(ValueError):
                    evidence.safe_files(output)

    def test_recovery_and_older_archives(self):
        diagnostic = self.private / "locale-full-diagnostics.json"
        diagnostic.write_text(self.source)
        evidence.pack(self.private, self.public, "diagnostics", *self.args[1:])
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as out:
            out.write(self.record, evidence.RECEIPT)
        raw = evidence.diagnostic_payload(archive.getvalue(), 1212, 2, client=self.store, bucket="example")
        self.assertEqual(evidence.diagnostic_payload(raw, 1212, 2), raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as restored:
            self.assertEqual(restored.namelist(), [diagnostic.name])
            self.assertEqual(restored.read(diagnostic.name), diagnostic.read_bytes())
        with self.assertRaises(ValueError):
            evidence.diagnostic_payload(archive.getvalue(), 1212, 1, client=self.store, bucket="example")

    def test_only_share_commitments(self):
        directory = Path(__file__).resolve().parents[1] / ".github/workflows"
        for workflow in ("neutral-edge-cutover.yml", "neutral-locale-resume.yml"):
            text = (directory / workflow).read_text()
            public = text.split("      - name: Upload release validation artifact\n")[1].split("\n\n")[0]
            self.assertIn(" }}/validation-receipt\n", public)
            self.assertNotIn("_release_validation", public)
            self.assertEqual(text.count("private_release_evidence.py pack validation "), 1)
            for name in ("shadow_review_hold", "multilingual_approval", "extended_locales_approval"):
                job = text.split("\n  " + name + ":\n")[1].split("\n\n  ", 1)[0]
                self.assertNotIn("secrets.", job)
                self.assertNotIn("actions/checkout", job)
            cutover = text.split("\n  cutover:\n")[1]
            self.assertLess(cutover.index("private_release_evidence.py restore validation "),
                            cutover.index("Prove live release is unchanged before cutover"))
        manifest = (directory / "locale-manifest-regression.yml").read_text()
        guarded = manifest.split("- name: Verify archived release evidence")[1].split("- name:", 1)[0]
        self.assertIn("github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'", guarded)


if __name__ == "__main__":
    unittest.main()
