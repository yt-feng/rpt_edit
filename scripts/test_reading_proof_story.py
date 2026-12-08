"""Exercise the normal (non-comparison) route without credentials or publication."""

import json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
import preview_readings_once as writer
import reading_proof_layout as layout
import reading_proof_restore as restore


class StoryTests(unittest.TestCase):
    def test_local_edits_preserve_unrelated_evidence(self):
        self.assertEqual(
            writer.patch_lines(
                ["a", "b", "c", "[[FIG1]]"],
                [dict(line=1, replace=["x", "y"]), dict(line=0, replace=[])],
            ).split(),
            ["x", "y", "c", "[[FIG1]]"],
        )
        for edits in [
            [dict(line=-1, replace=[])],
            [dict(line=0, replace="str")],
            [dict(line=0, replace=[])] * 2,
        ]:
            with self.assertRaises(ValueError):
                writer.patch_lines(["a"], edits)

    def test_report_match(self):
        self.assertTrue(
            restore.matches(
                Path(
                    "0005-40-Morgan-Stanley-Semiconductor-Capital-Equipment-2027-Outlook-Do-we-need-c"
                ),
                "Morgan Stanley",
            )
        )
        self.assertFalse(restore.matches(Path("0005-40-Nomura"), "Nomura 2027 outlook"))

    def test_long_document_keeps_opening_and_order(self):
        with patch.object(writer, "call", side_effect=lambda stage, *a, **kw: stage):
            t = writer.digest_source("start" + "a" * 74000)
            self.assertTrue(t.startswith("start"))
            self.assertTrue(t.endswith("extract0\nextract36000\nextract72000"))

    def test_one_unrelated_report_through_render(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "review"
            (root / "source_mineru.md").write_text("铜库存\n![仓储成本](chart.png)")
            Image.new("RGB", (600, 400), "blue").save(root / "chart.png")
            responses = dict(
                shortlist0='{"picks":[{"id":1,"caption":"成本"}]}',
                inspect0='{"picks":[{"id":1,"caption":"成本","facts":"铜"}]}',
                select='{"ids":[1]}',
                charts="铜库存",
                questions='{"queries":["copper stocks"]}',
                plan="库存",
                part0="# 示例研报：铜去了哪里\n库存\n## 运费\n运费\n[[FIG1]]\n## 仓储\n仓储",
                part1="## 到港\n到港\n## 买家\n买家",
                part2="## 期限\n期限\n## 运价\n扫码加入知识星球一起读铜的运价表。",
                edit0='{"edits":[]}',
                edit1='{"edits":[]}',
                reader="待审",
            )

            def fake(stage, prompt, *a, **kw):
                self.assertNotIn("泛林财报", prompt)
                return responses[stage]

            with patch.dict(os.environ, DEEPSEEK_API_KEY="test"), patch.object(
                writer, "OUT", out
            ), patch.object(writer, "call", side_effect=fake), patch.object(
                writer, "generic_research", return_value={"documents": []}
            ), patch(
                "reading_proof_mineru.is_article_image_candidate", return_value=True
            ):
                writer.run(
                    root,
                    dict(
                        report="铜市场",
                        author="作者",
                        institution="示例研报",
                        as_of="2026-12-01",
                        domains=["example.org"],
                    ),
                )
            for name, color in [("mid", "red"), ("footer", "green")]:
                Image.new("RGB", (40, 30), color).save(out / (name + ".jpg"))
            result = layout.build(out)
            self.assertEqual(
                result["image_order"], ["chart1.png", "mid.jpg", "footer.jpg"]
            )
            self.assertEqual(
                (out / "chart1.png").read_bytes(), (root / "chart.png").read_bytes()
            )
            self.assertTrue(
                json.loads((out / "decision.json").read_text())["review_only"]
            )
            html = (out / "article.html").read_text()
            self.assertIn("铜市场", html)
            self.assertNotIn("摩根士丹利", html)
            self.assertNotIn("example.org", html)
