import copy
from datetime import date, timedelta
import json
import unittest

import portal_catalog_entities as entity
import portal_keyword_opportunities as kw
import summarize_portal_growth_range as growth


FIRST = "a" * 24
SECOND = "b" * 24
DAY = date(2026, 10, 14)
START = DAY - timedelta(days=6)
CATALOG = {"items": [
    {"id": FIRST, "title": "MS-Qualys Inc(QLYS.US)FY revenue update", "title_zh": "摩根士丹利-昆力斯公司（QLYS.US）财报", "date_folder": "261010"},
    {"id": SECOND, "title": "Qualys, Inc. (QLYS.OQ): quarterly outlook", "date_folder": "261011"},
    {"id": "c" * 24, "title": "Jefferies-Qualys, Inc.(QLYS.US): older", "bank_name": "Jefferies"},
    {"id": "d" * 24, "title": "Alibaba (BABA.US): coverage", "date_folder": "261011"},
]}


def session(number, term="", path="/", host=""):
    return growth.Session("session:" + str(number), "hidden-visitor", DAY, path, referrer_host=host,
                          events=[{"type": "search", "query": term}] if term else [])


def snapshot(verify=lambda path: True):
    rows = [session(0, "ＱＬＹＳ．ＵＳ private@example.invalid"), session(1,"Qualys private phrase"),
            session(2, "昆力斯公司 新报告"), session(3, "QUALYS"), session(4, path="/reports/" + FIRST + ".html", host="google.com")]
    return kw.build_opportunities(rows, CATALOG, START, DAY, {d.isoformat() for d in growth.date_range(START, DAY)}, verify)


class Tests(unittest.TestCase):
    def test_actual_pipeline_extracts_private_candidates_and_keeps_queries_out(self):
        report = snapshot()
        kw.validate_report(report, CATALOG)
        self.assertEqual(len(report["discovered_entities"]), 1)
        row = report["discovered_entities"][0]
        self.assertEqual((row["ticker"], row["public_reports"], row["signal_sessions"], row["onsite_search_sessions"],
                          row["search_referral_sessions"]), ("QLYS.US", 2, 5, 4, 1))
        self.assertEqual(set(row["verified_paths"]), {f"/reports/{rid}.html" for rid in (FIRST, SECOND)})
        self.assertIn(row["landing_path"], row["verified_paths"])
        for term in ("private@example", "private phrase", "hidden-visitor", "session:"):
            self.assertNotIn(term, json.dumps(report))
        self.assertNotIn("QLYS.US", json.dumps(report["opportunities"]))
        bad = copy.deepcopy(report)
        bad["discovered_entities"][0]["name"] = "Fabricated company designation"
        with self.assertRaises(ValueError):
            kw.validate_report(bad, CATALOG)
        with self.assertRaises(ValueError):
            kw.validate_report(report)
        bad = copy.deepcopy(report)
        bad["discovered_entities"][0].update(landing_path="/reports/" + "c" * 24 + ".html", verified_paths=["/reports/" + "c" * 24 + ".html"])
        with self.assertRaises(ValueError):
            kw.validate_report(bad, CATALOG)

    def test_repeated_session_does_not_reach_threshold_and_unavailable_pages_only_go_to_gap(self):
        rows = [session(0, "Qualys"), session(1, "Qualys")]
        rows[0].events *= 30
        rows.append(session(2,"PreQualys company"))
        orphan = session(3,"Qualys"); orphan.key = "fallback:private"
        rows.append(orphan)
        result = kw.build_opportunities(rows, CATALOG, START, DAY, [], lambda path: True)
        self.assertEqual(result["discovered_entities"], [])
        gap = snapshot(lambda path: False)["discovered_entities"][0]
        self.assertEqual(gap["verified_paths"], [])
        self.assertIsNone(gap["landing_path"])

    def test_qualified_codes_and_names_do_not_accept_ambiguous_words_or_bare_numbers(self):
        other = [{"id":"e"*24, "title":"First Robotics (0930.HK): outlook"},
                 {"id":"f"*24, "title":"First Robotics (1234.TW): outlook"},
                 {"id":"1"*24, "title":"Other Name (1234.TW): outlook"},
                 {"id":"2"*24, "title":"Technology (TEST.US): 2026 investment"},
                 {"id":"3"*24, "title":"Energy Weekly Report (9999.HK): summary"}]
        cat = {"items": CATALOG["items"] + other}
        records = {r["id"] for r in cat["items"] if not r.get("bank_name")}
        entries, trie, _ = entity.catalog_entity_index(cat, records)
        self.assertIn("0930.HK", entries)
        self.assertNotIn("1234.TW", entries)
        self.assertNotIn("BABA.US", entries)
        self.assertNotIn("TEST.US", entries)
        self.assertNotIn("9999.HK", entries)
        self.assertEqual(entity.match_query("First Robotics 0930 and PreQualys outlook", entries, trie), set())
        self.assertEqual(entity.match_query("930.hk share price", entries, trie), {"0930.HK"})
        self.assertEqual(entity.match_query("Qualys Inc. and ＱＬＹＳ．ＯＱ", entries, trie), {"QLYS.US"})
        self.assertEqual(entity.match_query("private QLYS 2026", entries, trie), set())
        self.assertEqual(entity.match_query("昆力斯", entries, trie), set())
        self.assertEqual(entity.match_query("昆力斯公司研究报告", entries, trie), {"QLYS.US"})


if __name__ == "__main__":
    unittest.main()
