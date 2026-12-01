"""Exercise RSS cutover, exact PDF admission and deduplication through the regular intake."""
from datetime import date, datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape

import requests

import fetch_institution_latest_pdfs as fetch
import institution_source_health as health


WIPO_PAGE = "https://www.wipo.int/publications/en/details.jsp?id=4886"
WIPO_PDF = "https://www.wipo.int/edocs/pubdocs/en/wipo-pub-941-2026-en-world-intellectual-property-indicators-2026.pdf"
ECB_PDF = "https://www.ecb.europa.eu/pub/pdf/scpwps/ecb.wp3302~7ff8a286bc.en.pdf"
DEC2 = datetime(2026, 12, 2, 1, tzinfo=timezone.utc)


def rss(entries):
    return "<rss><channel>" + "".join(
        "<item>" + "".join(f"<{tag}>{escape(text)}</{tag}>" for tag, text in entry.items()) + "</item>"
        for entry in entries) + "</channel></rss>"


def publication(title, link, guid, description=""):
    return dict(title=title, link=link, guid=guid, pubDate="Mon, 30 Nov 2026", description=description)


class ResearchPipelineTests(unittest.TestCase):
    def run_fetch(self, root, sources, day, now, responses, limit=4):
        calls = []

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        def send(adapter, req, **kwargs):
            calls.append(req.url)
            self.assertIn(req.url, responses)
            body = responses[req.url]
            response = requests.Response()
            response.request, response.url, response.status_code = req, req.url, 200
            if isinstance(body, tuple):
                body, response.url = body
            response._content = body if isinstance(body, bytes) else body.encode()
            response._content_consumed = True
            return response

        argv = ["fetch", "--date", day, "--institutions", sources, "--since-days", "7",
                "--max-total", str(limit), "--output-dir", str(root / "out"),
                "--seen-state-path", str(root / "seen.json"), "--archive-path", str(root / "archive.jsonl")]
        with (patch.object(fetch.sys, "argv", argv), patch.object(fetch, "datetime", Clock),
              patch.object(requests.adapters.HTTPAdapter, "send", send), patch.object(fetch, "write_github_output"),
              patch.object(fetch, "write_source_health_summary")):
            result = fetch._main()
        manifest = json.loads((root / "out/institution_run_manifest.json").read_text())
        health.classify(manifest, producer_exit_code=result, log_exit_code=0, date_folder=day, institutions=sources)
        return manifest, calls

    def setUp(self):
        self.wipo_feed = fetch.INSTITUTIONS["wipo"]["feeds"][0]
        self.ecb_feed = fetch.INSTITUTIONS["ecb"]["feeds"][0]
        wipo = publication("World Intellectual Property Indicators 2026", WIPO_PAGE, "4886")
        self.other = publication("A multivariate scenario simulator", ECB_PDF.replace("3302", "3314"),
                                 ECB_PDF.replace("3302", "3314"), "Statistical simulations of inflation")
        self.other["pubDate"] += " 11:00:00 +0100"
        ecb = publication("How banks interpret borrowers’ AI exposure", ECB_PDF, ECB_PDF,
                          "We estimate exposure using firm-level data.")
        ecb["pubDate"] += " 11:00:00 +0100"
        self.responses = {self.wipo_feed: rss([wipo]), self.ecb_feed: rss([self.other, ecb]),
                          WIPO_PAGE: f'<div id="download"><h2>Download</h2><a href="{WIPO_PDF}">English</a></div>',
                          WIPO_PDF: b"%PDF-1.5\nstatistical indicators", ECB_PDF: b"%PDF-1.4\nempirical report"}

    def test_cutover_checks_edition_and_actual_shanghai_day_before_requests_or_state_updates(self):
        for folder, now in (("261201", DEC2), ("261202", datetime(2026, 12, 1, 15, 59, tzinfo=timezone.utc))):
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                with self.assertRaisesRegex(SystemExit, "No selected institutions"):
                    self.run_fetch(root, "wipo,ecb", folder, now, {})
                self.assertFalse((root / "seen.json").exists())
                self.assertFalse((root / "archive.jsonl").exists())
        self.assertNotIn("ecb", health.enabled_sources("all", edition_day=date(2026, 12, 1)))
        self.assertEqual(health.enabled_sources("all", edition_day=DEC2.date())[-2:], ["wipo", "ecb"])

    def test_sources_share_active_caps_validate_originals_and_skip_durably_accepted_items(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            first, calls = self.run_fetch(root, "wipo,ecb", "261202", DEC2, self.responses, limit=1)
            self.assertEqual([r["pdf_url"] for r in first["downloaded"]], [WIPO_PDF])
            self.assertNotIn(self.ecb_feed, calls)
            rest, calls = self.run_fetch(root, "wipo,ecb", "261202", DEC2, self.responses)
            self.assertEqual([r["pdf_url"] for r in rest["downloaded"]], [ECB_PDF])
            self.assertNotIn(WIPO_PAGE, calls)
            self.assertNotIn(self.other["link"], calls)
            seen = json.loads((root / "seen.json").read_text())["items"]
            self.assertEqual(set(seen), {"wipo:4886", "ecb:ecb-wp-3302"})
            last, calls = self.run_fetch(root, "wipo,ecb", "261202", DEC2, self.responses)
            self.assertEqual(last["downloaded_count"], 0)
            self.assertEqual(calls, [self.wipo_feed, self.ecb_feed])

    def test_matching_research_must_resolve_its_own_pdf_and_nonmatching_feed_is_clean(self):
        for original, final_url in (
            (WIPO_PDF, WIPO_PDF.replace("wipo.int", "example.org")),
            (WIPO_PDF, WIPO_PDF.replace("941-2026", "941-2025")),
            (WIPO_PDF.replace("www.wipo", "wipo"), WIPO_PDF.replace("wipo.int", "example.org")),
        ):
            with self.subTest(original=original, final_url=final_url), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                responses = dict(self.responses)
                responses[WIPO_PAGE] = responses[WIPO_PAGE].replace(WIPO_PDF, original)
                responses[original] = (b"%PDF-other", final_url)
                responses[self.ecb_feed] = rss([self.other])
                result, calls = self.run_fetch(root, "wipo,ecb", "261202", DEC2, responses)
                self.assertEqual([(r["institution"], r["status"]) for r in result["source_checks"]],
                                 [("wipo", "error"), ("ecb", "ok")])
                self.assertNotIn(self.other["link"], calls)
                self.assertEqual(result["downloaded_count"], 0)
                self.assertNotIn("wipo:4886", json.loads((root / "seen.json").read_text())["items"])


if __name__ == "__main__":
    unittest.main()
