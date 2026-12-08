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
        self.assertEqual(result["image_order"], ["chart2.png", "chart1.png", "mid.jpg", "chart3.png", "footer.jpg"])
        self.assertTrue(result["within_limits"])
        page = (self.root / "article.html").read_text()
        self.assertEqual(page.count('src="data:image/'), 5)
        self.assertNotIn("https://", page)
        self.assertIn("<strong>开头</strong>有比较，A &lt; B &amp; C。", page)
        for part in ("撰稿：Mia", "责编：KC", "排版：胡桃", "本期研报", layout.REPORT, layout.UPDATE):
            self.assertIn(part, page)

    def test_over_budget_keeps_all_prose_and_uses_later_break(self):
        result = self.build(SOURCE.replace("第四段", "第四段" + "长文。" * 2400))
        self.assertEqual(result["mid_after_section"], 3)
        self.assertTrue(result["compact"])
        self.assertFalse(result["within_limits"])
        self.assertGreater(result["wechat_bytes"], 18000)
        page = (self.root / "article.html").read_text()
        self.assertIn("长文。" * 2400 + "，保留最后一句。", page)

    def test_invalid_inputs_do_not_produce_a_proof(self):
        for change in ("", "[[FIG2]]", "[[FIG4]]", "[[FIG3]]正文", "[[FIG3]]\n[[CHECK]]"):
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
