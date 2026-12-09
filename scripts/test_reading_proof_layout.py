import json
from pathlib import Path
import tempfile
import unittest

from PIL import Image

import reading_proof_layout as layout

SOURCE = """# 大摩研报中的设备周期
**开头**有比较，A < B & C。
## 甲
第一段。
[[FIG2]]
## 乙
第二段。
[[FIG1]]
## 丙
第三段。
[[FIG3]]
## 丁
第四段，保留最后一句。
"""


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for i, name in enumerate(layout.FILES.values()):
            Image.new("RGB", (80, 60), (20 * i, 50, 180)).save(self.root / name)

    def build(self, source):
        (self.root / "article.md").write_text(source, encoding="utf-8")
        return layout.build(self.root)

    def test_offline_order_text_and_footer(self):
        result = self.build(SOURCE)
        self.assertEqual(result, json.loads((self.root / "layout.json").read_text()))
        self.assertEqual(
            result["image_order"],
            ["chart2.png", "chart1.png", "mid.jpg", "chart3.png", "footer.jpg"],
        )
        self.assertTrue(result["within_limits"])
        page = (self.root / "article.html").read_text()
        self.assertEqual(page.count('src="data:image/'), 5)
        self.assertNotIn("https://", page)
        self.assertIn("<strong>开头</strong>有比较，A &lt; B &amp; C。", page)
        for part in (
            "撰稿：Mia",
            "责编：KC",
            "排版：胡桃",
            "本期研报",
            layout.REPORT,
            layout.UPDATE,
        ):
            self.assertIn(part, page)

    def test_invitation_is_separate_and_never_duplicated(self):
        self.build(SOURCE)
        page = (self.root / "article.html").read_text()
        self.assertEqual(page.count(layout.INVITE), 1)
        self.assertIn(">" + layout.INVITE + "</p>", page)
        self.assertLess(page.index("保留最后一句"), page.index(layout.INVITE))
        self.assertLess(page.index(layout.INVITE), page.index(layout.NOTICE))
        with self.assertRaises(ValueError):
            self.build(SOURCE + "想核完口径，请扫码加入知识星球。")

    def test_over_budget_keeps_all_prose_and_uses_later_break(self):
        result = self.build(SOURCE.replace("第四段", "第四段" + "长文。" * 2400))
        self.assertEqual(result["mid_after_section"], 3)
        self.assertTrue(result["compact"])
        self.assertFalse(result["within_limits"])
        self.assertGreater(result["wechat_bytes"], 18000)
        page = (self.root / "article.html").read_text()
        self.assertIn("长文。" * 2400 + "，保留最后一句。", page)

    def test_metadata_one_to_five_charts_in_article_order(self):
        for i in (4, 5):
            Image.new("RGB", (80, 60), (100, i, 180)).save(self.root / f"chart{i}.png")
        for n in range(1, 6):
            with self.subTest(n=n):
                captions = [f"第{i}项比较" for i in range(1, n + 1)]
                meta = dict(report="Bank | Outlook", author="小林", figures=captions)
                (self.root / "meta.json").write_text(json.dumps(meta))
                ids = list(range(n, 0, -1))
                markers = "\n".join(f"[[FIG{i}]]" for i in ids)
                source = SOURCE.replace("[[FIG1]]", "").replace("[[FIG3]]", "")
                result = self.build(source.replace("[[FIG2]]", markers))
                self.assertEqual(
                    result["image_order"],
                    [f"chart{i}.png" for i in ids] + ["mid.jpg", "footer.jpg"],
                )
                page = (self.root / "article.html").read_text()
                self.assertNotIn(layout.REPORT, page)
                self.assertNotIn("撰稿：Mia", page)
                self.assertIn("撰稿：小林<br />责编：KC<br />排版：胡桃", page)
                self.assertIn("本期研报　Bank | Outlook", page)
                check = layout.Check()
                check.feed(page)
                self.assertEqual(
                    [alt for _, alt in check.images],
                    captions[::-1] + [layout.ALT["mid"], layout.ALT["footer"]],
                )

    def test_metadata_escaped_in_compact_proof(self):
        meta = dict(
            report="Bank & Co <script>alert(1)</script>",
            author="<img>",
            figures=['图" onerror="alert(1)', "乙", "丙"],
        )
        (self.root / "meta.json").write_text(json.dumps(meta))
        self.assertTrue(self.build(SOURCE + "文" * 6100)["compact"])
        page = (self.root / "article.html").read_text()
        self.assertIn("Bank &amp; Co &lt;script&gt;", page)
        self.assertIn("撰稿：&lt;img&gt;", page)
        self.assertIn('alt="图&quot; onerror=&quot;alert(1)"', page)
        self.assertNotIn('" onerror="', page)

    def test_invalid_metadata_and_marker_mismatches(self):
        valid = dict(report="Bank", author="小林", figures=["甲", "乙", "丙"])
        for meta in (
            None,
            {},
            dict(valid, report=" "),
            dict(valid, author=9),
            *(
                dict(valid, figures=v)
                for v in ([], "甲", ["甲"] * 6, ["甲", None, "丙"], ["甲"])
            ),
        ):
            with self.subTest(meta=meta), self.assertRaises(ValueError):
                (self.root / "meta.json").write_text(json.dumps(meta))
                self.build(SOURCE)

    def test_invalid_inputs_do_not_produce_a_proof(self):
        for change in (
            "",
            "[[FIG2]]",
            "[[FIG4]]",
            "[[FIG3]]正文",
            "[[FIG3]]\n[[CHECK]]",
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.build(SOURCE.replace("[[FIG3]]", change))
        (self.root / "chart1.png").write_bytes((self.root / "chart2.png").read_bytes())
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.build(SOURCE)
        (self.root / "mid.jpg").unlink()
        with self.assertRaises(FileNotFoundError):
            self.build(SOURCE)
        self.assertFalse((self.root / "article.html").exists())


if __name__ == "__main__":
    unittest.main()
