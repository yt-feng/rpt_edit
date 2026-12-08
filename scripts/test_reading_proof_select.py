import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import reading_proof_select as selector

TEXT = "private-body 真实原文\r\n".encode()
KEY = "_private-workflow-handoff/xhs/123/261203/shard_0.tar.gz"


def archive(rows):
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w:gz") as tar:
        for name, data in rows:
            member = tarfile.TarInfo(name)
            if data is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "../private"
                tar.addfile(member)
            else:
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
    return blob.getvalue()


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.report = self.base / "reading-input"
        self.meta = self.base / "reading-meta.json"
        self.enterContext(patch.dict(os.environ, RUNNER_TEMP=str(self.base)))
        self.client = self.enterContext(patch.object(selector, "build_r2_client")).return_value
        self.enterContext(patch.object(selector, "r2_bucket", return_value="private-bucket"))
        self.data = dict(key=KEY, sha256=hashlib.sha256(TEXT).hexdigest(), report="私有报告",
                         author="作者", institution="机构", as_of="2026-12-02",
                         domains=["Example.com"], figure_count=3)
        self.rows = [
            ("private/assets/source_image_01.png", b"chart"),
            ("private/source_mineru.md", TEXT),
            ("private/source_image_map.json", b"{}"),
            ("private/old/source_mineru.md", b"other"),
            ("private/old/chart.png", b"foreign"),
            ("private/wechat_article.md", b"ignore"),
            ("private/assets/xhs_card_01.png", b"ignore"),
            ("another/source_mineru.md", b"other"),
        ]

    def invoke(self, *, success=False, raw=None, blob=None):
        os.environ["READING_SELECTOR"] = json.dumps(self.data) if raw is None else raw
        blob = archive(self.rows) if blob is None else blob
        self.client.get_object.return_value = dict(Body=io.BytesIO(blob), ContentLength=len(blob))
        logs = io.StringIO()
        with contextlib.redirect_stdout(logs), contextlib.redirect_stderr(logs):
            self.assertEqual(selector.main(), 0 if success else 1)
        self.assertEqual(logs.getvalue(), "Private report selected.\n" if success
                         else "Private report selection failed.\n")
        self.assertEqual(self.report.exists(), success)
        self.assertEqual(self.meta.exists(), success)

    def test_one_read_exact_bytes_private_metadata_and_scoped_assets(self):
        self.invoke(success=True)
        self.client.get_object.assert_called_once_with(Bucket="private-bucket", Key=KEY)
        self.assertEqual((self.report / "source_mineru.md").read_bytes(), TEXT)
        self.assertEqual((self.report / "assets/source_image_01.png").read_bytes(), b"chart")
        self.assertEqual({p.name for p in self.report.rglob("*")},
                         {"source_mineru.md", "assets", "source_image_01.png", "source_image_map.json"})
        expected = dict(self.data, domains=["example.com"])
        del expected["key"]
        self.assertEqual(json.loads(self.meta.read_text()), expected)

    def test_allowed_private_namespaces(self):
        for key in (KEY.replace("/xhs/", "/market-views-available/"),
                    "_workflow-cache/report-generation/v1/261203/shard_2/" + "a"*64 + ".tar.gz"):
            self.data["key"] = key
            self.invoke(success=True)

    def test_invalid_selection_stops_before_network_and_removes_stale_sample(self):
        self.report.mkdir()
        (self.report / "source_mineru.md").write_bytes(TEXT)
        self.meta.write_text("{}")
        for changes in [
            dict(key="public/report.tar.gz"), dict(key=KEY + "?private"),
            dict(key=KEY.replace("123", "..")), dict(key=KEY.replace("xhs", "other")),
            dict(sha256="bad"), dict(extra=True), dict(report=""), dict(author="a\nb"),
            dict(institution=3), dict(as_of="2026-02-30"), dict(as_of="20261201"),
            dict(figure_count=True), dict(figure_count=6), dict(domains=[]),
            dict(domains=["https://example.com"]), dict(domains=["127.0.0.1"]),
            dict(domains=["example.com", "Example.com"]), dict(domains=["host.local"]),
        ]:
            self.invoke(raw=json.dumps(dict(self.data, **changes)))
        self.invoke(raw="{}")
        self.invoke(raw='{"key":"secret",' + json.dumps(self.data)[1:])
        self.client.get_object.assert_not_called()

    def test_no_match_duplicate_hash_or_unsafe_member(self):
        self.invoke(blob=archive([("source_mineru.md", TEXT.replace(b"\r", b""))]))
        for row in [("another-copy/source_mineru.md", TEXT),
                    ("private/./source_mineru.md", TEXT), ("private/../../outside.png", b"bad"),
                    ("/absolute.png", b"bad"), ("private/assets/link.png", None)]:
            self.invoke(blob=archive(self.rows + [row]))
        self.assertFalse((self.base / "outside.png").exists())

    def test_no_fallback_on_corruption_or_private_sdk_error(self):
        self.invoke(success=True)
        self.invoke(blob=archive(self.rows)[:-6])
        self.invoke(blob=b"private invalid archive")
        self.client.get_object.side_effect = RuntimeError("secret credentials and private path")
        self.invoke()


if __name__ == "__main__":
    unittest.main()
