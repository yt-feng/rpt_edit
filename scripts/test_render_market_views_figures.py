#!/usr/bin/env python3
"""Regression tests for writing selected MinerU figures into the PDF body."""

from __future__ import annotations

import json
import hashlib
import re
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from PIL import Image
import fitz

from render_market_views_reportlab_pdf import build_pdf, clean_text, verify_ending_image, require_private_ending


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def make_image(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (900, 520), color).save(path)


class RenderMarketViewsFigureTests(unittest.TestCase):
    def make_summary(self, root: Path, *, broken_figure: bool = False) -> tuple[Path, Path]:
        summary_dir = root / "market_view_summaries" / "260812"
        summary_dir.mkdir(parents=True)
        make_image(root / "prompts" / "zsxq_img.jpg", (10, 30, 60))
        figure_path = summary_dir / "figures" / "fig_001.png"
        figure_path.parent.mkdir()
        if broken_figure:
            figure_path.write_text("not an image", encoding="utf-8")
        else:
            make_image(figure_path, (30, 90, 150))
        write_json(summary_dir / "report_inputs.json", [{
            "id": "R001",
            "title": "JPM：Revenue outlook",
            "source_group": "bank_research",
            "source_label": "投行/券商",
            "institution_name": "JPM",
            "digest": "Revenue growth accelerated.",
            "extract": "Revenue growth accelerated.",
        }])
        write_json(summary_dir / "figure_candidates.json", [{
            "figure_id": "F001",
            "report_id": "R001",
            "report_title": "JPM：Revenue outlook",
            "label": "MinerU 图表 1",
            "context": "JPM：Revenue outlook｜原始报告图表",
            "figure_type": "source_exhibit",
            "latex_path": "figures/fig_001.png",
        }])
        write_json(summary_dir / "market_views_structured.json", {
            "title": "Market Views",
            "subtitle": "Daily roundup",
            "executive_summary": ["Revenue growth accelerated."],
            "bank_roundup": {
                "title": "全球投行叙事汇编",
                "summary": "One report.",
                "sections": [{
                    "heading": "Technology",
                    "thesis": "Revenue growth accelerated.",
                    "consensus": ["Growth accelerated."],
                    "divergences": [],
                    "bank_views": [{
                        "bank": "JPM",
                        "view": "Revenue growth accelerated.",
                        "data_points": [],
                        "marginal_change": "",
                        "report_ids": ["R001"],
                    }],
                    "data_points": [],
                    "figure_ids": ["F001"],
                    "references": ["R001"],
                }],
            },
            "supporting_roundups": [],
            "closing": "",
        })
        return summary_dir, summary_dir / "market_views_260812.pdf"

    def test_reader_excerpts_name_the_company_and_keep_complete_english_words(self):
        from build_market_views_pdf import compose_market_summary
        from market_views_publication_budget import bound_roundups, concise
        statement = "The company raised its guidance for the year as cloud computing orders accelerated."
        first = statement + " " + statement
        short = "Orders rose."
        bank = {"sections": [{"bank_views": [{"bank": "MS", "view": first, "report_ids": ["R001"]},
                                             {"bank": "JPM", "view": short, "report_ids": ["R002"]}]}]}
        bounded, _ = bound_roundups(bank, [], module_chars=200)
        self.assertEqual(bounded["sections"][0]["bank_views"][0]["view"], first)
        self.assertEqual(concise(first, 100), statement)
        titles = [{"id": "R001", "institution_name": "MS", "title": "MS-Example Corp. New orders"}]
        issue = compose_market_summary(bank, [], titles)
        self.assertIn("Example Corp.", issue["executive_summary"][0])
        with tempfile.TemporaryDirectory() as tmp:
            root, pdf = self.make_summary(Path(tmp))
            path = root / "market_views_structured.json"
            content = json.loads(path.read_text())
            content["bank_roundup"]["sections"][0]["bank_views"][0]["view"] = "Example（XYZ） upstream sales： Q3"
            write_json(path, content)
            build_pdf(root, pdf)
            with fitz.open(pdf) as doc:
                self.assertIn("Example(XYZ) upstream sales: Q3", doc[1].get_text())
                self.assertNotIn("ZapfDingbats", [font[3] for font in doc[1].get_fonts()])

    def test_archived_digest_reader_navigation_survives_public_export(self):
        from prepare_public_market_view_pdf import prepare_public_copy
        with tempfile.TemporaryDirectory() as tmp:
            root, pdf = self.make_summary(Path(tmp))
            inputs = root / "report_inputs.json"
            reports = json.loads(inputs.read_text())
            reports[0]["title"] = "01-JPM-Cloud demand-261211.pdf"
            write_json(inputs, reports)
            data = root / "market_views_structured.json"
            edition = json.loads(data.read_text())
            edition.update(source_kind="daily-digest", source_excerpt_edition=True,
                           delivery_coverage={"included_reports": 1, "expected_reports": 2},
                           skipped_reports=[{"source_pdf": "missing-title.pdf"}],
                           closing="本期按交付时限整理，跳过文件 missing-title.pdf。",
                           subtitle="来源摘要｜已整理 1/2")
            write_json(data, edition)
            build_pdf(root, pdf)
            public = root / "public.pdf"
            prepare_public_copy(pdf, public)
            for path in [pdf, public]:
                with self.subTest(path=path.name), fitz.open(path) as doc:
                    text = "".join(p.get_text() for p in doc)
                    for marker in ("R001", ".pdf", "MinerU", "跳过", "交付时限", "已整理", "missing-title"):
                        self.assertNotIn(marker, text)
                    self.assertIn("Cloud demand", text)
                    self.assertEqual("扫码查看更多研报" in text, path == pdf)
                    sources = next(p.number for p in doc if "本期研究来源" in p.get_text() and p.number)
                    targets = [{link.get("page") for link in p.get_links()} for p in doc]
                    self.assertIn(1, targets[0])
                    self.assertIn(sources, targets[1])
                    self.assertIn(1, targets[sources])
                    self.assertIn(0, targets[sources])
                    self.assertIn(0, targets[1])

    def test_unavailable_archived_synthesis_uses_attributed_excerpts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root, pdf = self.make_summary(Path(temp_dir))
            path = root / "market_views_structured.json"
            edition = json.loads(path.read_text())
            edition.update(source_kind="ocr-synthesis", executive_summary=["综合模型暂不可用"])
            edition["bank_roundup"]["sections"][0]["thesis"] = "综合模型暂不可用"
            write_json(path, edition)
            records = root / "ocr_sources/R001/summaries.json"
            records.parent.mkdir(parents=True)
            write_json(records, [{"summary": "JPM维持买入评级。", "pages": [1]},
                                 {"summary": "分析师确认观点真实，且薪酬与具体推荐无关联，上升15%。", "pages": [2]},
                                 {"summary": "JPM预计下半年收入增长达到12%，主要来自新增订单。", "pages": [7, 8]}])
            charts = root / "figure_candidates.json"
            rows = json.loads(charts.read_text())
            rows[0].update(source_pages=[7], chart_spec={
                "kind": "bar", "title": "收入同比增速", "unit": "%", "labels": ["H1", "H2"],
                "series": [{"name": "增速", "values": [9, 12]}], "source_pages": [7]})
            write_json(charts, rows)
            original = records.read_bytes()
            build_pdf(root, pdf)
            with fitz.open(pdf) as document:
                text = re.sub(r"\s+", "", "".join(page.get_text() for page in document))
                self.assertIn("新增订单", document[0].get_text())
                self.assertNotIn("买入评级", text)
                self.assertNotIn("薪酬与具体推荐", text)
                self.assertNotIn("JPM·JPM", text)
                self.assertIn("收入同比增速", text)
                self.assertIn("单位：%", text)
                self.assertIn("[1]第7–8页", text)
                self.assertNotIn("R001", text)
                self.assertNotIn("综合模型暂不可用", text)
                self.assertIn("本期导读", text)
                self.assertTrue(document[0].get_links())
            self.assertEqual(records.read_bytes(), original)

    def test_private_ending_for_standard_and_ocr(self):
        repo = Path(__file__).resolve().parents[1]
        workflows = repo / ".github/workflows"
        steps = (workflows / "market-views-latex-pdf.yml").read_text().split("\n      - name: ")
        materialize = next(step for step in steps if "materialize_private_social_asset.sh" in step)
        render = next(step for step in steps if "scripts/render_market_views_reportlab_pdf.py " in step)
        self.assertLess(steps.index(materialize), steps.index(render))
        for step in (materialize, render):
            self.assertEqual(re.findall(r"^        if: (.+)$", step, re.M),
                             ["${{ env.SHOULD_BUILD != 'false' }}"])
        self.assertIn('MARKET_VIEWS_REQUIRE_PRIVATE_ENDING: "1"', render)
        guard = (workflows / "market-views-daily-guard.yml").read_text()
        self.assertIn('MARKET_VIEWS_REQUIRE_PRIVATE_ENDING: "1"', guard)
        for job in (guard, materialize):
            self.assertIn("secrets.MARKET_VIEWS_CARD_KEY_V1", job)
            self.assertIn("materialize_private_social_asset.sh prompts --market-views", job)
        self.assertIn("--figures-per-bank-section 4", (workflows / "market-views-latex-pdf.yml").read_text())
        placeholder = repo / "prompts/zsxq_img.jpg"
        with self.assertRaisesRegex(RuntimeError, "not materialized"):
            require_private_ending(placeholder)
        for kind in ("mineru-recovery", "ocr-synthesis", "daily-digest"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                folder, output = self.make_summary(Path(tmp))
                data = folder / "market_views_structured.json"
                write_json(data, dict(json.loads(data.read_text()), source_kind=kind))
                image = Path(tmp) / "prompts/zsxq_img.jpg"
                with patch.dict("os.environ", MARKET_VIEWS_REQUIRE_PRIVATE_ENDING="1"), patch(
                    "render_market_views_reportlab_pdf.repo_asset_path", return_value=image
                ):
                    build_pdf(folder, output)
                with fitz.open(output) as doc:
                    self.assertIn("扫码查看更多研报", "".join(doc[-1].get_text().split()))
                    self.assertNotIn("portal.example.invalid", doc[-1].get_text())
                    verify_ending_image(doc, image)
                    bbox = fitz.Rect(doc[-1].get_image_info()[0]["bbox"])
                    self.assertGreater(bbox.width, 400)
                    self.assertAlmostEqual(bbox.x0, doc[-1].rect.width - bbox.x1, places=2)
                    with self.assertRaisesRegex(RuntimeError, "does not match"):
                        verify_ending_image(doc, placeholder)
                from prepare_public_market_view_pdf import prepare_public_copy
                public = folder / "public.pdf"
                prepare_public_copy(output, public)
                with fitz.open(output) as private, fitz.open(public) as archived:
                    self.assertEqual(len(archived), len(private) - 1)

    def test_writes_render_stats_for_mineru_figure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_dir, output = self.make_summary(Path(temp_dir))

            build_pdf(summary_dir, output)

            stats = json.loads((summary_dir / "market_views_render_stats.json").read_text(encoding="utf-8"))
            self.assertEqual(stats["figure_candidate_count"], 1)
            self.assertEqual(stats["selected_figure_count"], 1)
            self.assertEqual(stats["rendered_figure_count"], 1)
            self.assertEqual(stats["rendered_figure_ids"], ["F001"])
            self.assertGreater(output.stat().st_size, 1024)

    def test_cross_report_edition_is_bounded_navigable_and_retains_sources(self):
        from copy import deepcopy
        from market_views_publication_budget import bound_roundups
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_dir, output = self.make_summary(Path(temp_dir))
            path = summary_dir / "market_views_structured.json"
            summary = json.loads(path.read_text())
            summary.update(source_kind="ocr-synthesis", synthesis_mode="cross-report-v1")
            section = summary["bank_roundup"]["sections"][0]
            summary["executive_summary"] = [f"第{i}组数据。" + "需求和估值的跨报告比较。" * 8 for i in range(4)]
            summary["subtitle"] = "观察资本开支与订单的关系"
            summary["closing"] = "核对下月营收。"
            section["thesis"] = "需求和估值的跨报告比较。" * 400
            section["bank_views"][0].update(view="经营增长并未同步转化为现金流，机构结论取决于投资周期。" * 1500,
                                           sources=[{"report_id": "R001", "pages": list(range(1, 11)) + [40]}])
            section["catalysts"] = ["观察下一季度订单与库存变化。"]
            summary["bank_roundup"]["sections"] = [{**deepcopy(section), "heading": f"研究主题 {i}"} for i in range(10)]
            original = deepcopy(summary["bank_roundup"])
            budgeted, _ = bound_roundups(original, [])
            self.assertEqual(original, summary["bank_roundup"])
            self.assertTrue(all(row["references"] == ["R001"] for row in budgeted["sections"]))
            write_json(path, summary)
            original_bytes = path.read_bytes()
            build_pdf(summary_dir, output)
            with fitz.open(output) as document:
                self.assertLessEqual(len(document), 70)
                self.assertGreaterEqual(len(document.get_toc()), 10)
                self.assertIn("本期导读", document[0].get_text())
                self.assertIn("Disclaimer", document[0].get_text())
                self.assertTrue(document[0].get_links())
                text = "".join(page.get_text() for page in document)
                self.assertIn("[1]", text)
                self.assertNotIn("R001", text)
                self.assertIn("接下来关注什么", text)
                self.assertIn("40页", text)
            stats = json.loads((summary_dir / "market_views_render_stats.json").read_text())
            self.assertEqual(stats["module_count"], 10)
            self.assertLessEqual(stats["page_count"], stats["max_pages"])
            self.assertEqual(path.read_bytes(), original_bytes)

    def test_detailed_edition_keeps_three_complete_supporting_passages(self):
        from build_market_views_pdf import report_view_fallback
        from market_views_publication_budget import bound_roundups
        sentences = [
            "We expect revenue growth to accelerate as the new orders enter the delivery phase.",
            "Customer demand for new equipment has continued to grow at a faster pace than expected at the beginning of the year as new facilities open.",
            "Management raised its outlook for annual sales as orders improved during the second quarter.",
            "Operating margins are expected to rise further as manufacturing costs decline across regions.",
        ]
        report = {"id": "R001", "title": "JPM - Equipment", "extract": " ".join(sentences)}
        view = report_view_fallback(report)
        self.assertEqual(view["data_points"], sentences[1:])
        bounded, _ = bound_roundups({"sections": [{"bank_views": [view]}]}, [])
        self.assertEqual(bounded["sections"][0]["bank_views"][0]["data_points"], sentences[1:])
        with tempfile.TemporaryDirectory() as tmp:
            root, pdf = self.make_summary(Path(tmp))
            path = root / "market_views_structured.json"
            summary = json.loads(path.read_text())
            summary["bank_roundup"]["sections"][0]["bank_views"] = [view]
            write_json(path, summary)
            build_pdf(root, pdf)
            with fitz.open(pdf) as doc:
                text = " ".join(" ".join(p.get_text() for p in doc).split())
                for sentence in sentences:
                    self.assertIn(sentence, text)

    def test_cross_report_retains_multiple_comparisons_from_same_sources(self):
        from render_market_views_reportlab_pdf import normalized_bank_roundup
        reports = {"R001": {"id": "R001", "source_group": "bank_research"}}
        views = [{"bank": "Bank", "view": text, "report_ids": ["R001"],
                  "sources": [{"report_id": "R001", "pages": [page]}]}
                 for text, page in [("需求比较", 2), ("估值比较", 40)]]
        summary = {"synthesis_mode": "cross-report-v1", "bank_roundup": {"sections": [
            {"references": ["R001"], "bank_views": views}]}}
        normalized = normalized_bank_roundup(summary, reports, {})["sections"][0]["bank_views"]
        self.assertEqual([row["view"] for row in normalized], ["需求比较", "估值比较"])
        self.assertEqual(normalized[-1]["sources"][0]["pages"], [40])

    def test_primary_directory_never_exceeds_ten_modules_or_loses_sources(self):
        from build_market_views_pdf import normalize_bank_plan
        reports = [{"id": f"R{i:03}", "title": "Research"} for i in range(1, 161)]
        raw = {"categories": [{"heading": f"Topic {i}", "report_ids": [row["id"]]}
                              for i, row in enumerate(reports)]}
        plan = normalize_bank_plan(raw, reports)
        refs = [rid for item in plan for rid in item["report_ids"]]
        self.assertLessEqual(len(plan), 10)
        self.assertEqual(len(refs), len(set(refs)))
        self.assertEqual(set(refs), {row["id"] for row in reports})

    def test_source_aliases_stay_in_internal_stats_only(self) -> None:
        from pypdf import PdfReader
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_dir, output = self.make_summary(Path(temp_dir))
            inputs = json.loads((summary_dir / "report_inputs.json").read_text())
            inputs[0]["source_aliases"] = [
                {"source_pdf": "alias-a.pdf", "content_sha256": "a" * 64, "path": "source/alias-a"},
                {"source_pdf": "alias-b.pdf", "content_sha256": "a" * 64, "path": "source/alias-b"},
            ]
            write_json(summary_dir / "report_inputs.json", inputs)
            build_pdf(summary_dir, output)
            text = "\n".join(page.extract_text() for page in PdfReader(output).pages)
            self.assertNotIn("原文件共", text)
            self.assertNotIn("来源绑定", text)
            self.assertNotIn("alias-a.pdf", text)
            self.assertIn("本期研究来源", text)
            stats = json.loads((summary_dir / "market_views_render_stats.json").read_text())
            self.assertEqual((stats["source_count"], stats["source_alias_count"]), (1, 2))
            stats = json.loads((summary_dir / "market_views_render_stats.json").read_text())
            self.assertEqual(stats["rendered_figure_count"], 1)

    def test_rejects_selected_figure_that_cannot_be_rendered(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_dir, output = self.make_summary(Path(temp_dir), broken_figure=True)

            with self.assertRaisesRegex(RuntimeError, "not rendered"):
                build_pdf(summary_dir, output)

    def test_pending_number_display_accepts_only_complete_producer_markers(self) -> None:
        from build_market_views_pdf import latex_escape
        # :04d is a minimum width, including supplemental IDs above 9999.
        known = ("[数值待核对:n0001]", "[漏识数值待核对:s0001]", "[漏识数值待核对:s10000]")
        for escape in (clean_text, latex_escape):
            for marker in known:
                with self.subTest(escape=escape.__name__, marker=marker):
                    self.assertEqual(escape("12" + marker + "34"), "12（该数值待核对）34")
            for unknown in ("[数值待核对:n12]", "[数值待核对:p2n3]", "[数值待核对:arbitrary]",
                            "[数值待核对:s0001]", "[漏识数值待核对:n0001]", "[数值待核对:n0001",
                            "[数值待核对:n0001 trailing]", "n0001", "[数值待核对:n０００１]"):
                with self.subTest(escape=escape.__name__, unknown=unknown):
                    self.assertEqual(escape(unknown), unknown)

    def test_pdf_and_latex_show_pending_numbers_without_internal_ids_or_evidence_mutation(self) -> None:
        from build_market_views_pdf import render_latex
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_dir, output = self.make_summary(Path(temp_dir))
            summary_path = summary_dir / "market_views_structured.json"
            figure_path = summary_dir / "figure_candidates.json"
            inputs_path = summary_dir / "report_inputs.json"
            summary = json.loads(summary_path.read_text())
            summary["title"] = "Market Views [数值待核对:n0001]"
            section = summary["bank_roundup"]["sections"][0]
            section["bank_views"][0]["view"] = "字段[数值待核对:n0002]尚待核对；已确认数值222%、203.46。"
            section["bank_views"][0]["data_points"] = ["日期2026-09-28；补充字段[漏识数值待核对:s0001]。"]
            figures = json.loads(figure_path.read_text())
            figures[0]["context"] = "Exhibit [数值待核对:n0003]；原页数字保留。"
            inputs = json.loads(inputs_path.read_text())
            inputs[0]["digest"] = "Input evidence [数值待核对:n0002]"
            inputs[0]["has_pending_numeric_values"] = True
            write_json(summary_path, summary)
            write_json(figure_path, figures)
            write_json(inputs_path, inputs)
            preserved = [summary_path, figure_path, inputs_path, summary_dir / "figures/fig_001.png"]
            hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in preserved}
            latex = render_latex(summary, {row["id"]: row for row in inputs},
                                 {row["figure_id"]: row for row in figures}, "261002")
            build_pdf(summary_dir, output)
            with fitz.open(output) as document:
                text = re.sub(r"\s+", "", "\n".join(page.get_text() for page in document))
                self.assertEqual(sum(len(page.get_image_info()) for page in document), 2)
            for label, value in (("pdf", text), ("latex", latex)):
                with self.subTest(output=label):
                    self.assertIn("该数值待核对", value)
                    for internal in ("n0001", "n0002", "n0003", "s0001", "[数值待核对:", "[漏识数值待核对:"):
                        self.assertNotIn(internal, value)
                    for confirmed in ("222", "203.46", "2026-09-28"):
                        self.assertIn(confirmed, value)
            self.assertIn("222%", text)
            self.assertIn(r"222\%", latex)
            self.assertEqual(hashes, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in preserved})
            stats = json.loads((summary_dir / "market_views_render_stats.json").read_text())
            self.assertEqual(stats["rendered_figure_ids"], ["F001"])

    def test_portrait_original_pages_keep_wrapped_captions_on_the_same_page(self) -> None:
        """Three 1224x1584 originals can fit while the last caption cannot."""
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_dir, output = self.make_summary(Path(temp_dir))
            figures = []
            for index in range(1, 5):
                relative = f"figures/portrait_{index}.png"
                Image.new("RGB", (1224, 1584), (index * 40, 70, 110)).save(summary_dir / relative)
                figures.append({
                    "figure_id": f"F{index:03d}", "report_id": "R001", "figure_type": "source_exhibit",
                    "label": f"Source-page-{index}", "latex_path": relative,
                    "context": ("Original report evidence" if index != 3 else
                                "MHCV industry is on an upcycle since H2FY26, with demand holding intact; "
                                "CV operators are passing through price hikes relatively faster; "
                                "original tables and source footnotes remain available for review."),
                })
            write_json(summary_dir / "figure_candidates.json", figures)
            summary = json.loads((summary_dir / "market_views_structured.json").read_text())
            section = summary["bank_roundup"]["sections"][0]
            section["figure_ids"] = [row["figure_id"] for row in figures]
            section["bank_views"][0]["view"] = (
                "Revenue margins and financing conditions change across the cycle. " * 44
            )
            write_json(summary_dir / "market_views_structured.json", summary)
            build_pdf(summary_dir, output)
            with fitz.open(output) as document:
                seen = []
                image_count = 0
                for page in document:
                    images = page.get_image_info()
                    image_count += len(images)
                    for block in page.get_text("blocks"):
                        if block[6] != 0 or "Source-page-" not in block[4]:
                            continue
                        label = next(row["label"] for row in figures if row["label"] in block[4])
                        seen.append(label)
                        preceding = [fitz.Rect(row["bbox"]) for row in images
                                     if 0 <= block[1] - row["bbox"][3] < 8]
                        self.assertEqual(len(preceding), 1, f"{label} must immediately follow its full image on the same page")
                        self.assertTrue(page.rect.contains(preceding[0]))
                        self.assertTrue(page.rect.contains(fitz.Rect(block[:4])))
                        self.assertLess(block[3], page.rect.height - 42,
                                        "Caption must not overlap the footer")
                        if label == "Source-page-3":
                            tail = page.search_for("original tables and source footnotes remain available for review.")
                            self.assertTrue(tail, "The complete wrapped caption stays with its original page image")
                            self.assertGreater(tail[-1].y1, block[3], "Exercise a caption that wraps beyond its first line")
                self.assertEqual(sorted(seen), sorted(row["label"] for row in figures))
                self.assertEqual(image_count, 5, "All four originals and the existing ending image remain")
            stats = json.loads((summary_dir / "market_views_render_stats.json").read_text())
            self.assertEqual(stats["rendered_figure_ids"], ["F001", "F002", "F003", "F004"])


if __name__ == "__main__":
    unittest.main()
