import json
from pathlib import Path
import tempfile
import unittest

from reading_flash_format import from_markdown, to_markdown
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

    def test_v2_matches_paragraphs_and_overrides_wrong_section(self):
        self.data["sections"] = [
            dict(
                heading="交付",
                paragraphs=["2027年订单持续增加。", "蓝河的毛利率在36%附近。"],
            ),
            dict(
                heading="公司",
                paragraphs=["今年收入还在增长。", "库存下降12%，去年下降4%。"],
            ),
            dict(heading="区域", paragraphs=["亚洲出口额增长8%，欧洲增长2%。"]),
        ]
        raw = json.dumps(self.data)
        captions = [
            "Exhibit 9: Inventory declined by 12% vs 4%",
            "Figure 10: Gross margin reached 36% in 2027",
            "Figure 11: Exports: Asia 8%, Europe 2%",
        ]
        md = to_markdown(raw, 3, captions)
        for n, (s, p) in enumerate([(1, 1), (0, 1), (2, 0)], 1):
            self.assertIn(
                self.data["sections"][s]["paragraphs"][p] + f"\n\n[[FIG{n}]]", md
            )
        self.data.pop("figure_sections")
        self.assertEqual(md, to_markdown(json.dumps(self.data), 3, captions))
        # Removing insertions leaves the same model text and paragraph order.
        from reading_proof_copyedit import paragraphs

        without_figures = [v for v in paragraphs(md) if not v.startswith("[[FIG")]
        self.data["figure_sections"] = []
        self.assertEqual(
            without_figures, paragraphs(to_markdown(json.dumps(self.data), 0))
        )

    def test_v2_respects_valid_hints_and_spreads_unrelated_figures(self):
        self.data["sections"][0]["paragraphs"] = ["2027年的价格。", "第二季度产能。"]
        self.data["sections"][1]["paragraphs"] = ["2027年的订单。"]
        self.data["sections"][2]["paragraphs"] = ["2028年的投资。"]
        captions = ["2027E", "图 2", "Figure 13: 2028"]
        self.data["figure_sections"] = [3, None, 0]
        md = to_markdown(json.dumps(self.data), 3, captions)
        self.assertIn("2028年的投资。\n\n[[FIG1]]", md)
        self.assertIn("2027年的订单。\n\n[[FIG2]]", md)
        self.data.pop("figure_sections")
        md = to_markdown(json.dumps(self.data), 3, captions)
        self.assertIn("2027年的价格。\n\n[[FIG1]]", md)
        self.assertIn("2027年的订单。\n\n[[FIG2]]", md)
        self.assertIn("2028年的投资。\n\n[[FIG3]]", md)
        with self.assertRaisesRegex(ValueError, "one source caption"):
            to_markdown(json.dumps(self.data), 3, captions[:2])

    def test_v2_provenance_replays_selected_source_captions(self):
        self.data["sections"][1]["paragraphs"] = ["净利润增长60%。"]
        raw = json.dumps(self.data)
        captions = ["Net profit grew 60%", "", ""]
        md = to_markdown(raw, 3, captions)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "draft.txt").write_text(raw)
            (p / "calls.json").write_text(
                json.dumps([dict(stage="draft", sha256=sha(raw))])
            )
            (p / "article.md").write_text(md)
            (p / "selection.json").write_text(
                json.dumps([dict(context=c) for c in captions])
            )
            (p / "decision.json").write_text(
                json.dumps(dict(format="flash-json-v2", figure_count=3, sha256=sha(md)))
            )
            self.assertEqual(verify(p), md)
            (p / "article.md").write_text(md.replace("[[FIG1]]", ""))
            with self.assertRaisesRegex(ValueError, "Cannot reproduce"):
                verify(p)

    def test_markdown_keeps_prose_and_can_match_an_opening(self):
        prose = "# 某机构：订单变化\n\n两家公司收入占比分别是42%和18%。\n\n## 客户\n交货期延长。\n[[FIG99]]\n## 供应\n订单增多。\n![伪造](unused.png)\n## 估值\n盈利回升。"
        raw = "```markdown\n" + prose + "\n```"
        final = from_markdown(raw, ["Revenue mix is 42% and 18%."])
        self.assertIn("两家公司收入占比分别是42%和18%。\n\n[[FIG1]]\n\n## 客户", final)
        self.assertNotIn("FIG99", final)
        self.assertNotIn("unused.png", final)
        self.assertEqual(parse(final, 1)[0], "某机构：订单变化")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "draft.txt").write_text(raw)
            (p / "calls.json").write_text(
                json.dumps([dict(stage="draft", sha256=sha(raw))])
            )
            (p / "decision.json").write_text(
                json.dumps(
                    dict(format="flash-markdown-v1", figure_count=1, sha256=sha(final))
                )
            )
            (p / "selection.json").write_text(
                json.dumps([dict(context="Revenue mix is 42% and 18%.")])
            )
            (p / "article.md").write_text(final)
            self.assertEqual(verify(p), final)
            (p / "article.md").write_text(final.replace("客户", "买家"))
            with self.assertRaisesRegex(ValueError, "Cannot reproduce"):
                verify(p)

    def test_market_share_percentage_next_to_chinese_text(self):
        text = "# 机构：供应变化\n导语提到份额42%。\n## 月度订单\n订单上升。\n## 成本\n库存更高。\n## 供应\n供给增加。"
        self.assertIn("份额42%。\n\n[[FIG1]]", from_markdown(text, ["Market share 42%"]))

    def test_close_alternative_avoids_stacking_figures(self):
        self.data["sections"] = [
            dict(
                heading="公司收入",
                paragraphs=["收入增长42%。", "收入增长42%，经营改善。"],
            ),
            dict(heading="供给", paragraphs=["发货增加。"]),
            dict(heading="现金流", paragraphs=["现金周转。"]),
        ]
        self.data["figure_sections"] = [1, 1]
        caps = ["Revenue increased 42%", "Revenue growth 42%"]
        result = to_markdown(json.dumps(self.data), 2, captions=caps)
        self.assertIn("收入增长42%。\n\n[[FIG1]]", result)
        self.assertIn("收入增长42%，经营改善。\n\n[[FIG2]]", result)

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
