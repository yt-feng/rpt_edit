import json
from pathlib import Path
import tempfile
import unittest

from reading_flash_format import to_markdown
from reading_proof_copyedit import sha, verify
from reading_proof_layout import parse


class FlashFormatTests(unittest.TestCase):
    def setUp(self):
        self.data = dict(
            title="**# # 机构：发现**",
            opening=["开场一。\n\n开场二。"],
            sections=[
                dict(heading="## ## 一", paragraphs=["甲。", "乙。\n\n丙。"]),
                dict(heading="二", paragraphs=["丁。"]),
                dict(heading="三", paragraphs=["**戊。**"]),
            ],
            figure_sections=[2, 1, 1],
        )

    def render(self, count=3):
        return to_markdown(json.dumps(self.data, ensure_ascii=False), count)

    def test_fenced_result_and_non_monotonic_placements(self):
        raw = json.dumps(self.data, ensure_ascii=False)
        expected = "# 机构：发现\n\n开场一。\n\n开场二。\n\n## 一\n\n甲。\n\n[[FIG2]]\n\n乙。\n\n[[FIG3]]\n\n丙。\n\n## 二\n\n丁。\n\n[[FIG1]]\n\n## 三\n\n**戊。**"
        self.assertEqual(to_markdown(f"```JSON\n{raw}\n```", 3), expected)
        self.assertEqual(self.render(), expected)
        self.assertEqual(parse(expected, 3)[0], "机构：发现")
        self.data["figure_sections"] = [2, 2, 2]
        self.assertIn("丁。\n\n[[FIG1]]\n\n[[FIG2]]\n\n[[FIG3]]", self.render())

    def test_invalid_placements_and_roles(self):
        for placements in ([3], [1, 0, 2], [1, 2, 4], [False, 1, 2], ["1", 2, 2]):
            with self.subTest(placements=placements):
                self.data["figure_sections"] = placements
                with self.assertRaisesRegex(ValueError, "figure_sections"):
                    self.render()
        self.data["figure_sections"] = []
        self.assertNotIn("[[FIG", self.render(0))
        self.data["sections"][0]["paragraphs"].append("原文伪造[[FIG1]]")
        with self.assertRaisesRegex(ValueError, "figure markers"):
            self.render(0)
        with self.assertRaisesRegex(ValueError, "JSON object"):
            to_markdown("[]", 0)

    def test_replay_saved_response_and_tampering(self):
        raw = json.dumps(self.data, ensure_ascii=False)
        final = to_markdown(raw, 3)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            for name, value in {
                "draft.txt": raw,
                "calls.json": json.dumps([dict(stage="draft", sha256=sha(raw))]),
                "article.md": final,
                "decision.json": json.dumps(
                    dict(format="flash-json-v1", figure_count=3, sha256=sha(final))
                ),
            }.items():
                (p / name).write_text(value)
            self.assertEqual(verify(p), final)
            (p / "article.md").write_text(final + "多余的字")
            with self.assertRaisesRegex(ValueError, "Cannot reproduce"):
                verify(p)
            (p / "draft.txt").write_text(raw + " ")
            with self.assertRaisesRegex(ValueError, "receipt"):
                verify(p)
