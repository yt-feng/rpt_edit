"""Exercise the normal (non-comparison) route without credentials or publication."""

import json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
import preview_readings_once as writer
import reading_proof_layout as layout
import reading_proof_restore as restore


class StoryTests(unittest.TestCase):
    def test_editorial_review_is_local_and_preserves_meaning(self):
        self.assertEqual(writer.headline_prefix("大摩研报"), "摩根士丹利")
        self.assertEqual(writer.headline_prefix("高盛研报"), "高盛")
        self.assertEqual(writer.headline_prefix("小摩"), "摩根大通")
        lines = [
            "# 大摩研报：守2550亿，按2020亿定价",
            "**不是**需求，而是估值。",
            "先看订单，再看利润。",
            "首先看这个。",
            "真正的核心在于盈利。",
        ]
        with patch.object(writer.requests, "post", side_effect=AssertionError):
            self.assertEqual(
                [x["line"] for x in writer.editorial_notes("\n".join(lines))],
                list(range(1, 6)),
            )
            self.assertEqual(
                writer.editorial_notes(
                    "# 高盛：铜矿供应收紧，明年铜价或将上涨\n先进制程的订单再度增加。泛林下调了预测，科天却上调了。"
                ),
                [],
            )

    def test_review_flags_rating_and_editorial_aside(self):
        got = writer.editorial_notes(
            "# 某机构：两家公司获相反评级\n一家买入，一家持有。\n说完这个对比，报告的主要判断已经完整。"
        )
        self.assertEqual([x["line"] for x in got], [1, 3])

    def test_incomplete_planning_keeps_usage_without_paid_retry(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, DEEPSEEK_API_KEY="test"
        ), patch.object(writer, "OUT", Path(td)), patch.object(
            writer, "CALLS", []
        ), patch.object(
            writer.requests, "post"
        ) as post:
            post.return_value.json.return_value = dict(
                status="incomplete",
                incomplete_details={"reason": "max_output_tokens"},
                usage={"output_tokens": 123},
                output=[],
            )
            with self.assertRaisesRegex(RuntimeError, "Incomplete plan"):
                writer.call("plan", "example", fast=True)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(
                post.call_args.kwargs["json"]["reasoning"]["effort"], "none"
            )
            record = json.loads((Path(td) / "calls.json").read_text())[0]
            self.assertEqual(record["usage"]["output_tokens"], 123)
            self.assertEqual(
                record["incomplete_details"]["reason"], "max_output_tokens"
            )
            self.assertFalse((Path(td) / "article.md").exists())

    def test_no_rewrite_on_failure(self):
        with patch.dict(os.environ, DEEPSEEK_API_KEY="test"), patch.object(
            writer.requests, "post", side_effect=TimeoutError
        ) as post:
            with self.assertRaises(TimeoutError):
                writer.call("draft", "example")
            self.assertEqual(post.call_count, 1)

    def test_tool_ceiling_includes_failed_fetch(self):
        seen = []

        def tool(name, *args):
            seen.append(name)
            return dict(
                results=[dict(url="https://example.org/" + str(i)) for i in range(10)]
            )

        with patch("reading_proof_evidence._tool", side_effect=tool):
            writer.generic_research(
                "test", ["one", "two", "three"], ["example.org"], "2026-12-01"
            )
            self.assertEqual(seen.count("fetch"), 3)
            self.assertLessEqual(seen.count("search"), 2)
            seen.clear()
            writer.generic_research("test", [], ["example.org"], "2026-12-01")
            self.assertFalse(seen)

    def test_site_queries_use_allowed_publisher(self):
        with patch("reading_proof_evidence._tool", return_value={}) as tool:
            research = writer.generic_research(
                "test",
                ["orders", "investment"],
                ["example.org"],
                "2026-12-10",
                ["example.org", "unlisted.com"],
            )
        self.assertEqual(research["queries"], ["site:example.org orders", "investment"])
        self.assertEqual(
            research["queries"], [v.args[1]["query"] for v in tool.call_args_list]
        )

    def test_graph_selection_supports_ids_and_printed_figures(self):
        hints = [
            dict(id="IMG-A" + chr(65 + i), context="Figure " + str(i + 1) + ": results")
            for i in range(8)
        ]
        self.assertEqual(writer.chart_indices([5, 6, 8], hints, 3), [4, 5, 7])
        self.assertEqual(
            writer.chart_indices(["IMG-AH", "IMG-AF", "IMG-AB", 99], hints, 3),
            [7, 5, 1],
        )
        self.assertEqual(
            writer.chart_indices(["invalid", {}, "IMG-AF", "IMG-AF"], hints, 3),
            [5, 0, 1],
        )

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
            self.assertLess(len(t), 48000)

    def test_one_unrelated_report_through_render(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "review"
            (root / "source_mineru.md").write_text("铜库存\n![仓储成本](chart.png)")
            Image.new("RGB", (600, 400), "blue").save(root / "chart.png")
            responses = dict(
                copyedit='{"edits":[]}',
                plan='{"picks":["IMG-AA"],"queries":[],"brief":"库存","headline":"示例：铜去了哪里","angles":["库存流向"]}',
                charts="铜库存",
                draft="# 示例：铜去了哪里\n库存\n## 运费\n运费\n[[FIG1]]\n## 仓储\n仓储\n## 到港\n到港\n## 买家\n买家\n## 期限\n期限\n## 运价\n运价下降后，买家才有利润。",
            )
            stages = []

            def fake(stage, prompt, *a, **kw):
                self.assertNotIn("泛林财报", prompt)
                if stage in ("charts", "draft"):
                    self.assertIn("附件1 [[FIG1]]", prompt)
                    self.assertIn("仓储成本", prompt)
                if stage == "draft":
                    self.assertIn("库存流向", prompt)
                    self.assertIn("禁止辩论句式", prompt)
                    self.assertIn("# 示例：", prompt)
                stages.append((stage, kw.get("fast", False) or bool(a)))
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
            self.assertEqual(
                stages,
                [
                    ("plan", True),
                    ("charts", True),
                    ("draft", False),
                    ("copyedit", False),
                ],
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
