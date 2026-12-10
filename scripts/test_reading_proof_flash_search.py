from unittest import TestCase
from unittest.mock import patch

import reading_proof_flash_search as search


class FlashSearchTests(TestCase):
    def collect(
        self,
        day="December 1, 2026",
        line="Order intake in the first half rose to JPY 50 billion.",
        url="https://www.hds.co.jp/ir/results",
        raw="Harmonic Drive orders in public markets. PRIVATE_DO_NOT_SEND",
        domains=("sec.gov", "hds.co.jp"),
        redirect=None,
    ):
        calls = []

        def tool(kind, args, key, trace, deadline):
            calls.append((kind, args))
            trace.append([kind, 200])
            if kind == "search":
                return {"results": [{"title": "Financial results", "url": url}]}
            if line is None:
                return {}
            return {
                "url": redirect or url,
                "content": f"Quarterly financial results\n{day}\n{line}",
            }

        with patch.object(search, "_tool", side_effect=tool):
            return search.collect("unit-test", raw, domains, "2026-12-04"), calls

    def test_success(self):
        r, c = self.collect()
        self.assertEqual([k for k, _ in c], ["search", "fetch"])
        self.assertNotIn("PRIVATE", str(c))
        self.assertTrue(
            r["queries"][0].startswith("site:hds.co.jp Harmonic Drive Systems")
        )
        self.assertEqual(r["documents"][0]["date"], "2026-12-01")
        self.assertIn("JPY 50 billion", r["documents"][0]["passage"])

    def test_rated_subject_over_customer_in_heading(self):
        result, _ = self.collect(
            raw="Tesla expansion. For Harmonic Drive Systems we reiterate our BUY view on order intake.",
            domains=["tesla.com", "hds.co.jp"],
        )
        self.assertTrue(result["queries"][0].startswith("site:hds.co.jp"))

    def test_dated_relevant_passage_required(self):
        for args in (
            dict(day=""),
            dict(day="December 8, 2026"),
            dict(day="We will present on December 1, 2026"),
            dict(line="Today our employees planted 80 thousand trees."),
            dict(line="orders discussion in the year 2025"),
            dict(line=None),
        ):
            with self.subTest(args=args):
                result, calls = self.collect(**args)
                self.assertFalse(result["documents"])
                self.assertLessEqual(len(calls), 2)

    def test_scope_and_host(self):
        for args in (
            dict(raw="Unknown co. order intake"),
            dict(raw="intelligence revenue", domains=["intel.com"]),
            dict(domains=["sec.gov"]),
            dict(raw="Harmonic Drive financing"),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.collect(**args)[1], [])
        for args in (
            dict(url="https://hds.co.jp.example.org/ir/results"),
            dict(url="https://hds.co.jp@evil.org/ir"),
            dict(redirect="https://evil.org/ir"),
        ):
            with self.subTest(args=args):
                self.assertFalse(self.collect(**args)[0]["documents"])
