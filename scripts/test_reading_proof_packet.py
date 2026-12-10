import unittest

from reading_proof_packet import named_decisions, select_indices, source_packet


def exhibit(name):
    return {"path": name + ".png", "context": name}


class Exhibits(unittest.TestCase):
    def test_three_complementary_charts_without_disclosures(self):
        charts = [
            exhibit(t)
            for t in [
                "Exhibit 1: Corn inventories and US crop supply in 2027",
                "Exhibit 2: Corn inventories and US crop supply in 2027",
                "Exhibit 3: Investor survey of grain fund positioning, 2026",
                "Figure 4: Historical price target history 2020 to 2028",
                "Figure 5: Valuation methodology and year-end 2027 yield",
                "图6：油料压榨利润率2026年预计下降15%",
                "Figure 7: Important regulatory disclosures on 2027 investment returns",
                "Figure 8: logo",
            ]
        ]
        self.assertEqual(select_indices(charts, 8), [0, 2, 5])
        self.assertEqual(select_indices(charts, 0), [])
        self.assertEqual(len(select_indices(charts, 2)), 2)
        self.assertEqual(
            select_indices([exhibit(""), exhibit("Valuation methodology")]), []
        )

    def test_neighboring_caption_does_not_override_primary(self):
        charts = [
            exhibit(
                "Figure 7: China market share trends 2015–2025\nImportant disclosures are provided in the Appendix"
            ),
            exhibit("Important Disclosures\nFigure 8: Analyst certification"),
        ]
        self.assertEqual(select_indices(charts), [0])


class Excerpts(unittest.TestCase):
    def test_decision_packet_locates_opposite_revisions_under_each_issuer(self):
        source = "## Sample (示例甲)\nWe cut our 2027 profit estimate by 5%.\n## Another\nWe raise our net profit forecast by 11%."
        text = named_decisions(source)
        self.assertIn("示例甲", text)
        self.assertIn("Another\nWe raise our net profit forecast by 11%", text)
        self.assertLessEqual(len(named_decisions(source, 80).encode()), 80)

    def test_bound_order_and_distributed_analysis(self):
        blocks = ["# Outlook", "An opening for the report."]
        for year in range(2005, 2030):
            blocks.append(f"## Results in {year}")
            blocks.append(
                f"Year {year} evidence. Market share improved 18%, orders grew 27%, and pricing revisions will shape the next cycle."
            )
            blocks.append(f"Repeat table {year}.  " + "1234 " * 150)
        raw = "\n\n".join(blocks)
        result = source_packet(raw, 900)
        self.assertLessEqual(len(result.encode()), 900)
        self.assertTrue(result.startswith("# Outlook"))
        marks = [i for i in range(2005, 2030) if f"Year {i} evidence" in result]
        self.assertGreaterEqual(len(marks), 5)
        self.assertTrue(any(m >= 2024 for m in marks))
        self.assertEqual(
            [result.index(f"Year {m} evidence") for m in marks],
            sorted(result.index(f"Year {m} evidence") for m in marks),
        )
        self.assertNotIn("1234", result)

    def test_disclosures_historical_links_and_tables(self):
        raw = """# Metals outlook
Supply is likely to rise.
See our price target methodology and important research disclosures for details.
## Valuation methodology
A pseudo valuation model.
## At the refinery
Demand for zinc increased 15% in 2026.
## Links to previous reports
2017 research reprint.
## Inventory drawdowns
Copper demand and inventories moved 4%.
<table><tr><td>Metal</td><td>2026</td></tr><tr><td>Zinc</td><td>25%</td></tr></table>
<table><tr><td>Dense matrix</td></tr>LONG</table>
Source: Broker research
## Important Disclosures
A protected appendix.
## Additional Information
Legal boilerplate.
        """.replace("LONG", "1" * 10000)
        result = source_packet(raw)
        for text in ["Demand for zinc", "Copper demand", "Metal | 2026 / Zinc | 25%"]:
            self.assertIn(text, result)
        for text in [
            "pseudo",
            "reprint",
            "boilerplate",
            "methodology",
            "Dense matrix",
            "Source:",
            "<td>",
        ]:
            self.assertNotIn(text, result)

    def test_multibyte_limit_and_empty(self):
        self.assertEqual(source_packet("", 100), "")
        self.assertEqual(source_packet("黄金预计上涨", 0), "")
        for cap in range(1, 25):
            text = source_packet("黄金大涨15%，通胀预期发生变化。", cap)
            self.assertLessEqual(len(text.encode()), cap)
            self.assertNotIn("�", text)
