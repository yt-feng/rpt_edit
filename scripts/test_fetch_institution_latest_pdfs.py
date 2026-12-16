#!/usr/bin/env python3
"""Regression tests for institution PDF source resolution."""

from __future__ import annotations

import unittest
import copy
import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import fetch_institution_latest_pdfs as fetcher


def live_hold_fixture():
    from test_institution_source_health import live_manifest
    row = live_manifest()['downloaded'][0]
    row.update(published='2026-10-13T00:00:00+00:00', feed_pdf_candidates=[])
    item = dict(title=row['title'], guid=row['imf_live_download']['source_guid'],
                source_url=row['source_page_url'], date=row['published'], pdf_candidates=[],
                scrape_url=row['source_page_url'], coveo_unique_id='synthetic-coveo')
    source = dict(source=row['local_filename'], sha256=row['sha256'], size=row['bytes'])
    return row, item, source


COUNTRY_REPORT_URL = (
    "https://www.imf.org/-/media/files/publications/cr/2026/english/"
    "1zweea2026002.pdf"
)
MONGOLIA_COUNTRY_REPORT_URL = (
    "https://www.imf.org/-/media/files/publications/cr/2026/english/"
    "1mngea2026001.pdf"
)


class FakeResponse:
    def __init__(
        self,
        *,
        text: str = "",
        json_data: dict | None = None,
        status_code: int = 200,
    ) -> None:
        self.text = text
        self.content = text.encode("utf-8")
        self._json_data = json_data or {}
        self.status_code = status_code

    def json(self) -> dict:
        return self._json_data

    def raise_for_status(self) -> None:
        return None


class RecentPublicationTests(unittest.TestCase):
    def test_oecd_registry_uses_existing_page_identity_and_checks_report_pdf(self):
        key = "41257da5-en"
        page = f"https://www.oecd.org/en/publications/strengthening-moldova-s-student-assessment-system_{key}.html"
        known_pdf = ("https://www.oecd.org/content/dam/oecd/en/publications/reports/2026/11/"
                     "strengthening-moldova-s-student-assessment-system_0f29d96c/41257da5-en.pdf")
        other_pdf = known_pdf.replace(key + ".pdf", "abcd0000-en.pdf")
        row = {"DOI": "10.1787/" + key, "resource": {"primary": {"URL": page}},
               "title": ["Student assessment"], "published": {"date-parts": [[2026, 11, 30]]},
               "link": [{"URL": other_pdf}, {"URL": known_pdf}]}
        wrong_page = dict(row, resource={"primary": {"URL": "https://other.example/paper"}})
        undated = dict(row, published={"date-parts": [[2026, 11]]})
        response = FakeResponse(json_data={"message": {"items": [row, wrong_page, undated]}})
        with patch.object(fetcher, "http_get", return_value=response) as request:
            items = fetcher.collect_oecd_items(fetcher.INSTITUTIONS["oecd"], Mock(), 15, "2026-11-30")
        self.assertIn("until-pub-date:2026-11-30", request.call_args.kwargs["params"]["filter"])
        self.assertEqual(items, [dict(title="Student assessment", guid=page, source_url=page,
                                     date="2026-11-30", pdf_candidates=[known_pdf], scrape_url=page)])
        body = f'<a href="{other_pdf}">Related</a><a href="{known_pdf}">Download PDF</a>'
        self.assertEqual(fetcher.scrape_pdf_candidates(body, "https://www.oecd.org/en/publications/dated_family.html",
                                                       publication_url=page), [known_pdf])

    def test_joint_edition_skips_only_a_previously_accepted_original(self):
        adb_url = "https://www.adb.org/adbi/publications/labor-migration-in-asia"
        page = "https://www.oecd.org/en/publications/labor-migration-in-asia_48512df1-en.html"
        date = fetcher.datetime.now(fetcher.timezone.utc).date().isoformat()
        row = dict(title="Joint edition", date=date, source_url=page, guid=page, scrape_url=page,
                   pdf_candidates=["https://www.oecd.org/content/dam/oecd/en/publications/48512df1-en.pdf"],
                   adb_copublisher_url=adb_url)
        adb = dict(title="Joint edition", date=date, source_url=adb_url, guid="1193366", scrape_url=adb_url,
                   pdf_candidates=["https://www.adb.org/sites/default/files/publication/1193366/report.pdf"])

        def download(session, urls, destination, *args, **kwargs):
            destination.write_bytes(b"%PDF-1.7 report")
            return urls[0], "ok"

        for prior in (False, True):
            with self.subTest(prior=prior), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state = root / "seen.json"
                archive = root / "archive.jsonl"
                if prior:
                    archive.write_text(json.dumps({"institution": "adb", "source_page_url": adb_url, "published": date}) + "\n")
                args = ["fetcher", "--institutions", "oecd,adb", "--output-dir", str(root / "pdfs"),
                        "--seen-state-path", str(state), "--archive-path", str(archive)]
                # An old ADB archive predates the alias. When the OECD file is
                # the first available edition, its registered ADB peer is then seen.
                with (patch.object(fetcher.sys, "argv", args),
                      patch.object(fetcher, "collect_oecd_items", return_value=[row]),
                      patch.object(fetcher, "collect_rss_items", return_value=[] if prior else [adb]),
                      patch.object(fetcher, "download_pdf", side_effect=download) as get_pdf):
                    fetcher._main()
                self.assertEqual(get_pdf.call_count, 0 if prior else 1)
                seen = json.loads(state.read_text())["items"]
                self.assertEqual(seen["oecd:" + page]["status"], "duplicate_pdf" if prior else "downloaded")
                if not prior:
                    self.assertEqual(seen["adb:1193366"]["status"], "duplicate_pdf")
                    self.assertIn(f"copublished:{date}:{adb_url}", seen)

    def test_recorded_links_are_unique_official_and_exclude_joint_editions(self):
        batches = {path.name: json.loads(path.read_text())
                   for path in fetcher.OECD_LINKS_DIR.glob("oecd-????-??-??-publisher-links.json")}
        self.assertEqual(len(batches["oecd-2026-11-30-publisher-links.json"]), 41)
        self.assertEqual(len(batches["oecd-2026-12-16-publisher-links.json"]), 33)
        rows = [row for batch in batches.values() for row in batch]
        self.assertEqual(len(fetcher.reviewed_oecd_links()), len(rows))
        self.assertEqual(len({row["doi"] for row in rows}), len(rows))
        self.assertFalse({"10.1787/48512df1-en", "10.1787/64707ff8-en"} & {row["doi"] for row in rows})
        for row in rows:
            key = row["doi"].removeprefix("10.1787/")
            self.assertTrue(fetcher.oecd_report_pdf(row["pdf_url"], key))
            self.assertTrue(row["source_page_url"].endswith(f"_{key}.html"))

    def test_oecd_reviewed_files_require_a_live_crossref_match_across_batches(self):
        rows = []
        expected = []
        for date, key in [("2026-11-30", "41257da5-en"), ("2026-12-16", "072ba1b4-en")]:
            path = fetcher.OECD_LINKS_DIR / f"oecd-{date}-publisher-links.json"
            entry = next(x for x in json.loads(path.read_text()) if x["doi"] == "10.1787/" + key)
            page = entry["source_page_url"]
            row = {"DOI": entry["doi"], "resource": {"primary": {"URL": page}}, "title": ["A report"],
                   "published": {"date-parts": [list(map(int, date.split("-")))]}}
            rows.extend([row, dict(row, published={"date-parts": [[2026, 11, 29]]}),
                         dict(row, resource={"primary": {"URL": page.replace("publications/", "publications/other-")}})])
            expected.extend([[entry["pdf_url"]], [], []])
        response = FakeResponse(json_data={"message": {"items": rows}})
        with patch.object(fetcher, "http_get", return_value=response):
            items = fetcher.collect_oecd_items(fetcher.INSTITUTIONS["oecd"], Mock(), 15, "2026-12-16")
        self.assertEqual([item["pdf_candidates"] for item in items], expected)

    def test_copublisher_selects_only_english_full_report_matching_registered_doi(self):
        from test_imf_ieo_followup import pdf_bytes

        page = "https://health.ec.europa.eu/state-health-eu/health-glance-europe-2026_en"
        asset = "/document/download/62c458ad-f0d6-4460-80be-c3b023473cab_en?filename=2026_healthatglance_rep_en.pdf"
        body = "".join(f'<a href="{link}">Download</a>' for link in
                       (asset.replace("_rep_en.pdf", "_sum_en.pdf"), asset, "https://unrelated.example" + asset))
        with patch.object(fetcher, "http_get", return_value=FakeResponse(text=body)):
            self.assertEqual(fetcher.ec_health_report_links(Mock(), page, 10), ["https://health.ec.europa.eu" + asset])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.pdf"
            path.write_bytes(pdf_bytes("Cite as doi:10.1787/64707ff8-en."))
            canonical = "https://www.oecd.org/en/publications/health-at-a-glance-europe-2026_64707ff8-en.html"
            self.assertTrue(fetcher.pdf_cites_own_oecd_doi(path, canonical))
            self.assertFalse(fetcher.pdf_cites_own_oecd_doi(path, canonical.replace("64707ff8", "01234567")))

    def test_adb_absent_original_never_substitutes_an_appendix_or_another_report(self):
        page = "https://www.adb.org/publications/monetary-tightening-without-disinflation"
        root = "/sites/default/files/publication/1193111/ewp-870-monetary-tightening-without-disinflation"
        body = (f'<a href="{root}-appendix.pdf">Appendix</a>'
                '<a href="/sites/default/files/publication/1193000/unrelated.pdf">Related</a>')
        self.assertEqual(fetcher.scrape_pdf_candidates(body, page, publication_guid="1193111"), [])
        body += f'<a href="{root}.pdf">Download</a>'
        self.assertEqual(fetcher.scrape_pdf_candidates(body, page, publication_guid="1193111"),
                         ["https://www.adb.org" + root + ".pdf"])

    def test_required_feeds_use_plain_public_clients_and_preserve_adb_guid(self):
        for key in ("oecd", "adb"):
            cfg = fetcher.INSTITUTIONS[key]
            self.assertTrue(cfg["plain_session"])
            self.assertTrue(cfg["required_for_clean_zero"])
            self.assertFalse(cfg.get("impersonate"))
        xml = '<rss><channel><item><guid>1193366</guid><title>Published report</title><pubDate>2026-11-30</pubDate><link>https://www.adb.org/adbi/publications/labor-migration</link></item></channel></rss>'
        with patch.object(fetcher, "http_get", return_value=FakeResponse(text=xml)):
            items = fetcher.collect_rss_items(fetcher.INSTITUTIONS["adb"], Mock(), 15)
        self.assertEqual(items[0]["guid"], "1193366")


class WorldBankDownloadTests(unittest.TestCase):
    def test_curated_download_keeps_wds_link_for_archive_and_fallback(self):
        guid = "099944311182698746"
        path = f"/curated/en/{guid}/pdf/IDU-7f86c108-cb61-4118-bacf-8d76d29ad860.pdf"
        feed_url = "https://documents.worldbank.org" + path
        public_file = "https://documents1.worldbank.org" + path
        doc = {"guid": guid, "url": f"http://documents.worldbank.org/curated/en/{guid}", "pdfurl": feed_url}
        with patch.object(fetcher, "http_get", return_value=FakeResponse(json_data={"documents": {"D40139784": doc}})):
            item, = fetcher.collect_worldbank_items(fetcher.INSTITUTIONS["worldbank"], object(), 10, 1)
        self.assertEqual(fetcher.worldbank_download_candidates(item["pdf_candidates"]), [public_file, feed_url])
        self.assertEqual(item["pdf_candidates"], [feed_url])
        self.assertEqual((item["guid"], item["source_url"]), (guid, doc["url"]))

    def test_other_locations_and_already_canonical_urls_are_preserved(self):
        urls = ["https://documents.worldbank.org/other/report.pdf",
                "https://documents.worldbank.org.example.com/curated/en/123/pdf/report.pdf",
                "https://documents1.worldbank.org/curated/en/123/pdf/report.pdf"]
        self.assertEqual(fetcher.worldbank_download_candidates(urls), urls)


class BISRedesignTests(unittest.TestCase):
    FIXTURES = Path(__file__).parent / "fixtures" / "institution_sources"
    REPORT_URL = "https://www.bis.org/publications/working-paper-1376-what-determines-banks-excess-demand-reserves"

    def test_modern_feed_keeps_publications_dates_and_legacy_dedup(self) -> None:
        response = FakeResponse(text=(self.FIXTURES / "bis_research_redesign.rss").read_text())
        with patch.object(fetcher, "http_get", return_value=response) as get:
            items = fetcher.collect_rss_items(fetcher.INSTITUTIONS["bis"], object(), 10)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(len(items), 7)
        self.assertEqual(items[0]["source_url"], self.REPORT_URL)
        self.assertEqual(items[0]["guid"], "https://www.bis.org/publ/work1376.htm")
        self.assertEqual(items[0]["date"], "2026-09-07T00:00:00Z")
        self.assertEqual(items[0]["pdf_candidates"], [])
        self.assertEqual(items[0]["scrape_url"], self.REPORT_URL)
        self.assertEqual(items[2]["pdf_candidates"], ["https://www.bis.org/bcbs/publ/d600.pdf"])
        self.assertEqual(items[3]["pdf_candidates"], ["https://www.bis.org/fsi/publ/insights77.pdf"])
        self.assertEqual([item["pdf_candidates"][0] for item in items[4:]], [
            "https://www.bis.org/publ/arpdf/ar2026e.pdf",
            "https://www.bis.org/publ/qtrpdf/r_qt2606.pdf",
            "https://www.bis.org/publ/bppdf/bispap172.pdf",
        ])

    def test_scoped_download_ignores_related_reports_and_attachments(self) -> None:
        page = (self.FIXTURES / "bis_work1376_download.html").read_text()
        self.assertEqual(fetcher.scrape_pdf_candidates(page, self.REPORT_URL), [self.REPORT_URL + ".pdf"])

    def test_primary_download_can_point_to_official_file_storage(self) -> None:
        page = '<div class="hero-publication__buttons"><a class="btn btn--primary" href="/content/dam/bis/papers/work1376.pdf">PDF (38 Pages)</a></div>'
        self.assertEqual(fetcher.scrape_pdf_candidates(page, self.REPORT_URL), ["https://www.bis.org/content/dam/bis/papers/work1376.pdf"])

    def test_quarterly_review_download_uses_issue_hero_not_related_pdfs(self) -> None:
        page_url = "https://www.bis.org/publications/qr-202609"
        page = '''<div class="hero-quaterly container-xxl">
          <div class="col-12 hero-quaterly__buttons"><div class="button">
          <a class="btn btn--primary btn--size-large btn--inverted"
             href="https://www.bis.org/publications/qr-202609_0.pdf"
             aria-label="PDF (90 Pages)">PDF (90 Pages)</a></div></div></div>
          <div class="related"><a class="btn btn--primary"
             href="/publications/qr-202606.pdf">Previous issue</a></div>'''
        self.assertEqual(fetcher.scrape_pdf_candidates(page, page_url), [
            "https://www.bis.org/publications/qr-202609_0.pdf",
        ])

    def test_quarterly_review_without_issue_pdf_stays_unresolved(self) -> None:
        page = '''<div class="hero-quaterly__buttons"><a class="btn btn--outline"
          href="#">Share</a></div><a class="btn btn--primary"
          href="/publications/unrelated.pdf">Related report</a>'''
        self.assertEqual(fetcher.scrape_pdf_candidates(
            page, "https://www.bis.org/publications/qr-202609"), [])

    def test_missing_main_pdf_does_not_use_related_file_or_non_bis_host(self) -> None:
        page = '<a href="/publications/unrelated.pdf">Related paper</a><div class="hero-publication__buttons"><a class="btn btn--primary" href="https://example.org/report.pdf">PDF</a></div>'
        self.assertEqual(fetcher.scrape_pdf_candidates(page, self.REPORT_URL), [])

    def test_legacy_page_pdf_and_query_compatibility(self) -> None:
        cfg = fetcher.INSTITUTIONS["bis"]
        page_url = "https://www.bis.org/publ/work1376.htm"
        self.assertEqual(fetcher._derive_pdf_candidates(cfg, page_url + "?download=1"), ["https://www.bis.org/publ/work1376.pdf?download=1"])
        page = '<a href="work1376.pdf">Full paper</a><a href="work1375.pdf">Previous paper</a>'
        self.assertEqual(fetcher.scrape_pdf_candidates(page, page_url), ["https://www.bis.org/publ/work1376.pdf"])

    def test_known_series_keep_existing_seen_state_keys(self) -> None:
        for modern, old in (
            ("working-paper-1373-settlement-liquidity", "publ/work1373.htm"),
            ("bulletin-134-supervisory-screening", "publ/bisbull134.htm"),
            ("fsi-insight-77-high-expectation", "fsi/publ/insights77.htm"),
        ):
            with self.subTest(modern=modern):
                self.assertEqual(fetcher.bis_publication_guid("https://www.bis.org/publications/" + modern), "https://www.bis.org/" + old)

    def run_bis_main(self, directory: str, items: list[dict], seen: dict | None = None) -> tuple[int, dict, dict]:
        path = Path(directory)
        state_path = path / "seen.json"
        state_path.write_text(json.dumps({"version": 1, "items": seen or {}}))
        argv = ["fetcher", "--institutions", "bis", "--output-dir", str(path / "pdfs"), "--seen-state-path", str(state_path), "--archive-path", str(path / "archive.jsonl"), "--since-days", "7"]
        with (
            patch.object(fetcher.sys, "argv", argv),
            patch.object(fetcher, "collect_rss_items", return_value=items),
            patch.object(fetcher, "http_get", return_value=FakeResponse(text='<a href="/unrelated.pdf">Related paper</a>')),
            patch.object(fetcher, "write_github_output"),
            patch.object(fetcher, "write_source_health_summary"),
        ):
            code = fetcher.main()
        return code, json.loads(state_path.read_text()), json.loads((path / "pdfs" / "institution_run_manifest.json").read_text())

    def test_main_pdf_missing_is_reported_and_remains_retryable(self) -> None:
        item = {"title": "Fixture report", "source_url": self.REPORT_URL, "guid": self.REPORT_URL, "date": fetcher.datetime.now(fetcher.timezone.utc).isoformat(), "pdf_candidates": [], "scrape_url": self.REPORT_URL}
        with tempfile.TemporaryDirectory() as directory:
            code, state, manifest = self.run_bis_main(directory, [item])
        self.assertEqual(code, 2)
        self.assertNotIn("bis:" + self.REPORT_URL, state["items"])
        self.assertEqual(manifest["source_checks"][0]["resolution_failure_count"], 1)
        self.assertEqual(manifest["skipped"][0]["reason"], "main_pdf_missing")

    def test_a_recovered_publication_is_skipped_when_the_feed_only_exposes_its_guid(self) -> None:
        now = fetcher.datetime.now(fetcher.timezone.utc)
        guid = 'publisher-original-guid'
        item = {'title': 'Previously restored report', 'source_url': self.REPORT_URL, 'guid': guid,
                'date': now.isoformat(), 'pdf_candidates': [], 'scrape_url': self.REPORT_URL}
        alias = fetcher.recovered_publication_key('bis', self.REPORT_URL, item['date'],
                                                  fetcher.short_hash('bis:' + guid))
        seen = {alias: {'status': 'downloaded', 'first_seen': now.date().isoformat()}}
        with tempfile.TemporaryDirectory() as directory:
            code, _, manifest = self.run_bis_main(directory, [item], seen)
        self.assertEqual(code, 0)
        self.assertEqual(manifest['downloaded_count'], 0)
        self.assertEqual(manifest['source_checks'][0]['resolution_failure_count'], 0)

    def test_existing_seen_identity_and_recency_still_skip_downloads(self) -> None:
        now = fetcher.datetime.now(fetcher.timezone.utc)
        guid = fetcher.bis_publication_guid(self.REPORT_URL)
        items = [
            {"title": "Seen report", "source_url": self.REPORT_URL, "guid": guid, "date": now.isoformat(), "pdf_candidates": [], "scrape_url": self.REPORT_URL},
            {"title": "Older report", "source_url": self.REPORT_URL + "-older", "guid": "older", "date": (now - fetcher.timedelta(days=8)).isoformat(), "pdf_candidates": [], "scrape_url": self.REPORT_URL},
        ]
        seen = {"bis:" + guid: {"status": "downloaded", "first_seen": now.date().isoformat()}}
        with tempfile.TemporaryDirectory() as directory:
            code, state, manifest = self.run_bis_main(directory, items, seen)
        self.assertEqual(code, 0)
        self.assertEqual(manifest["source_checks"][0]["eligible_item_count"], 0)
        self.assertEqual(state["items"]["bis:" + guid]["status"], "downloaded")
        self.assertEqual(state["items"]["bis:older"]["status"], "too_old")

    def test_future_and_coming_soon_reports_stay_unseen_without_resolution_failures(self) -> None:
        now = fetcher.datetime.now(fetcher.timezone.utc)
        items = [
            {"title": "Future release", "source_url": self.REPORT_URL, "guid": "future",
             "date": (now + fetcher.timedelta(days=5)).isoformat(), "pdf_candidates": [], "scrape_url": self.REPORT_URL},
            {"title": "Coming Soon: Global report", "source_url": self.REPORT_URL, "guid": "pending",
             "date": now.isoformat(), "pdf_candidates": [], "scrape_url": self.REPORT_URL},
        ]
        with tempfile.TemporaryDirectory() as directory:
            code, state, manifest = self.run_bis_main(directory, items)
            self.assertEqual(code, 0)
            self.assertEqual(state["items"], {})
            self.assertEqual(manifest["source_checks"][0]["eligible_item_count"], 0)
            self.assertEqual(manifest["source_checks"][0]["resolution_failure_count"], 0)
            self.assertEqual([row["reason"] for row in manifest["skipped"]], ["publication_pending"] * 2)
            # A publication released later is re-evaluated, not lost to dedup.
            items[0]["date"] = now.isoformat()
            code, state, manifest = self.run_bis_main(directory, items)
            self.assertEqual(code, 2)
            self.assertEqual(manifest["source_checks"][0]["resolution_failure_count"], 1)
            self.assertEqual(state["items"], {})


class BCGDiscoveryEvidenceTests(unittest.TestCase):
    # URLs below are present in the committed consulting archive. HTML fragments
    # are synthetic link fixtures, not claims of a captured BCG page template.
    OLD_PAGE = "https://www.bcg.com/publications/2021/sustainable-investing-leadership-blueprint"
    CURRENT_PAGE = "https://www.bcg.com/publications/2026/asia-pacific-retail-leaders-growth-ai"
    OFFICIAL_PDF = "https://web-assets.bcg.com/pdf-src/prod-live/every-drop-counts-pathways-to-restore-germanys-water-balance.pdf"
    SEA_PDF = "https://cdn.sea.com/investor/4Q2025/JcKns4LaJC8bxcQdJwXz/2026.03.03%20Sea%20Fourth%20Quarter%20and%20Full%20Year%202025%20Results%20Deck.pdf"

    class Clock(fetcher.datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 10, 11, 12, tzinfo=fetcher.timezone.utc)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    def item(self, page=None, **changes):
        page = page or self.CURRENT_PAGE
        return dict({"title": "Current report citing research from 2014", "source_url": page,
                     "guid": page, "date": "2026-10-10T02:00:00Z", "pdf_candidates": [],
                     "scrape_url": page}, **changes)

    def run_bcg_main(self, directory, item, html_text="", *, since_days=7, redirect_url=None):
        root = Path(directory)
        response = FakeResponse(text=html_text)
        if redirect_url:
            response.url = redirect_url
        def download(session, candidates, destination, *args, **kwargs):
            destination.write_bytes(b"%PDF-1.7 synthetic report fixture")
            return candidates[0], "ok"
        argv = ["fetch", "--output-dir", str(root / "pdfs"), "--date", "261011", "--institutions", "bcg",
                "--archive-path", str(root / "archive.jsonl"), "--seen-state-path", str(root / "seen.json"),
                "--since-days", str(since_days)]
        with (patch.object(fetcher, "datetime", self.Clock), patch("sys.argv", argv),
              patch.dict("os.environ", {"PROXY_SUBSCRIPTION_URL": ""}),
              patch.object(fetcher, "collect_sitemap_items", return_value=[item]),
              patch.object(fetcher, "http_get", return_value=response) as get,
              patch.object(fetcher, "download_pdf", side_effect=download) as fetch_pdf,
              patch.object(fetcher, "write_github_output"), patch.object(fetcher, "write_source_health_summary")):
            code = fetcher.main()
        manifest = json.loads((root / "pdfs/institution_run_manifest.json").read_text())
        seen = json.loads((root / "seen.json").read_text())["items"]
        return code, manifest, seen, get.call_args_list, fetch_pdf.call_args_list

    def test_explicit_older_publication_year_ignores_fresh_sitemap_lastmod_and_stays_unseen(self):
        for page in (self.OLD_PAGE, "https://www.bcg.com/publications/2025/new-zealand-growing-our-advantage-in-agritech"):
            with self.subTest(page=page), tempfile.TemporaryDirectory() as directory:
                code, manifest, seen, gets, downloads = self.run_bcg_main(directory, self.item(page))
                self.assertEqual((code, gets, downloads, seen), (0, [], [], {}))
                self.assertEqual(manifest["skipped"][0]["reason"], "publication_year_before_window")
                self.assertEqual(manifest["source_checks"][0]["eligible_item_count"], 0)
                self.assertEqual(manifest["source_checks"][0]["resolution_failure_count"], 0)

    def test_current_year_report_quoting_old_years_and_unknown_year_page_are_not_guessed_old(self):
        for page in (self.CURRENT_PAGE, "https://www.bcg.com/publications/a-report-without-a-year"):
            with self.subTest(page=page), tempfile.TemporaryDirectory() as directory:
                code, manifest, seen, gets, downloads = self.run_bcg_main(
                    directory, self.item(page), f'<p>Research since 2014</p><a href="{self.OFFICIAL_PDF}">Download</a>')
                self.assertEqual((code, manifest["downloaded_count"], len(gets), len(downloads)), (0, 1, 1, 1))
                self.assertEqual(seen["bcg:" + page]["status"], "downloaded")

    def test_since_window_crossing_years_does_not_discard_that_year(self):
        page = "https://www.bcg.com/publications/2025/new-zealand-growing-our-advantage-in-agritech"
        with tempfile.TemporaryDirectory() as directory:
            code, manifest, _seen, _gets, downloads = self.run_bcg_main(
                directory, self.item(page), f'<a href="{self.OFFICIAL_PDF}">Download</a>', since_days=500)
        self.assertEqual((code, manifest["downloaded_count"], len(downloads)), (0, 1, 1))

    def test_year_guard_requires_explicit_publisher_path_not_title_query_or_other_host(self):
        self.assertEqual(fetcher.bcg_publication_year(self.OLD_PAGE), 2021)
        for url in ("https://www.bcg.com/publications/research-from-2014?date=2014",
                    "https://www.bcg.com/publications/2026/study-since-2014",
                    "https://other.example/publications/2014/report",
                    "https://www.bcg.com.evil.test/publications/2014/report"):
            with self.subTest(url=url):
                self.assertIn(fetcher.bcg_publication_year(url), (None, 2026))

    def test_external_only_citation_is_missing_main_report_and_not_marked_seen(self):
        for direct in (False, True):
            item = self.item(pdf_candidates=[self.SEA_PDF] if direct else [])
            with self.subTest(direct=direct), tempfile.TemporaryDirectory() as directory:
                code, manifest, seen, _gets, downloads = self.run_bcg_main(
                    directory, item, f'<a href="{self.SEA_PDF}">Referenced company filing</a>')
            self.assertEqual((code, seen, downloads), (2, {}, []))
            self.assertEqual(manifest["skipped"][0]["reason"], "main_pdf_missing")
            self.assertEqual(manifest["source_checks"][0]["resolution_failure_count"], 1)

    def test_ordinary_bcg_article_without_any_pdf_keeps_existing_no_pdf_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            code, manifest, seen, _gets, downloads = self.run_bcg_main(
                directory, self.item(), '<p>A normal web article with no PDF attachment.</p>')
        self.assertEqual((code, downloads), (0, []))
        self.assertEqual(manifest["skipped"][0]["reason"], "no_pdf")
        self.assertEqual(manifest["source_checks"][0]["resolution_failure_count"], 0)
        self.assertEqual(seen["bcg:" + self.CURRENT_PAGE]["status"], "no_pdf")

    def test_bcg_web_article_with_only_external_footnotes_is_not_a_missing_report(self):
        page = "https://www.bcg.com/publications/2026/united-states-the-ai-powered-holiday-what-retailers-need-to-know"
        markup = (Path(__file__).parent / "fixtures/institution_sources/bcg_holiday_citations.html").read_text()
        with tempfile.TemporaryDirectory() as directory:
            code, manifest, seen, _gets, downloads = self.run_bcg_main(directory, self.item(page), markup)
        self.assertEqual((code, downloads), (0, []))
        self.assertEqual(manifest["skipped"][0]["reason"], "no_pdf")
        self.assertEqual(manifest["source_checks"][0]["resolution_failure_count"], 0)
        self.assertEqual(seen["bcg:" + page]["status"], "no_pdf")

    def test_footnote_filter_preserves_official_pdf_and_non_bcg_sources(self):
        for label in ("5", "viii"):
            markup = f'<a data-href="{self.SEA_PDF}"><sup>{label}</sup></a><a href="{self.OFFICIAL_PDF}"><sup>1</sup></a>'
            self.assertEqual(fetcher.scrape_pdf_candidates(markup, self.CURRENT_PAGE), [self.OFFICIAL_PDF])
            for other_page in ("https://external.example/article", "https://www.bcg.com.evil.test/article"):
                self.assertEqual(set(fetcher.scrape_pdf_candidates(markup, other_page)), {self.SEA_PDF, self.OFFICIAL_PDF})

    def test_external_download_stays_unresolved_even_when_also_cited_as_footnote(self):
        citation = f'<a data-href="{self.SEA_PDF}"><sup>v</sup></a>'
        for download in (f'<a href="{self.SEA_PDF}">Download report</a>',
                         f'<meta name="citation_pdf_url" content="{self.SEA_PDF}">',
                         f'<script>var report = "{self.SEA_PDF}";</script>'):
            with self.subTest(download=download), tempfile.TemporaryDirectory() as directory:
                code, manifest, seen, _gets, downloads = self.run_bcg_main(directory, self.item(), citation + download)
            self.assertEqual((code, seen, downloads), (2, {}, []))
            self.assertEqual(manifest["skipped"][0]["reason"], "main_pdf_missing")

    def test_external_citation_before_official_report_cannot_win_generic_link_order(self):
        page = f'<a href="{self.SEA_PDF}">Citation</a><a href="{self.OFFICIAL_PDF}">Report</a>'
        with tempfile.TemporaryDirectory() as directory:
            code, manifest, _seen, _gets, downloads = self.run_bcg_main(directory, self.item(), page)
        self.assertEqual(code, 0)
        self.assertEqual(downloads[0].args[1], [self.OFFICIAL_PDF])
        self.assertEqual(manifest["downloaded"][0]["pdf_url"], self.OFFICIAL_PDF)

    def test_redirected_landing_cannot_remove_bcg_source_host_restriction(self):
        with tempfile.TemporaryDirectory() as directory:
            code, manifest, seen, _gets, downloads = self.run_bcg_main(
                directory, self.item(), f'<a href="{self.SEA_PDF}">Company filing</a>',
                redirect_url="https://external.example/reference-page")
        self.assertEqual((code, seen, downloads), (2, {}, []))
        self.assertEqual(manifest["skipped"][0]["reason"], "main_pdf_missing")

    def test_archived_bcg_owned_hosts_remain_allowed_and_other_institutions_unchanged(self):
        owned = [self.OFFICIAL_PDF, "https://media-publications.bcg.com/report.pdf", "https://www.bcg.com/report.pdf"]
        unrelated = [self.SEA_PDF, "https://www.hbs.edu/report.pdf",
                     "https://web-assets.bcg.com.evil.test/report.pdf", "https://web-assets.bcg.com@evil.test/report.pdf"]
        self.assertEqual(fetcher.filter_institution_pdf_candidates("bcg", owned + unrelated), owned)
        for institution in ("imf", "worldbank", "bis", "mckinsey", "bain"):
            self.assertEqual(fetcher.filter_institution_pdf_candidates(institution, unrelated), unrelated)


class DependencyHoldFetchTests(unittest.TestCase):
    def item(self, identity, title="Fixture report", *, landing=False):
        url = "https://www.bis.org/publ/" + identity + ".htm"
        return {"title": title, "source_url": url, "guid": url,
                "date": fetcher.datetime.now(fetcher.timezone.utc).isoformat(),
                "pdf_candidates": [] if landing else [url.removesuffix(".htm") + ".pdf"],
                "scrape_url": url if landing else ""}

    def held_name(self, item):
        key = "bis:" + item["guid"]
        return f"{fetcher.INSTITUTIONS['bis']['token']}_{fetcher.slug(item['title'])}_{fetcher.short_hash(key)}.pdf"

    def hold(self, item):
        return {'source': self.held_name(item), 'sha256': fetcher.hashlib.sha256(b'%PDF-1.7 fixture original').hexdigest(),
                'size': len(b'%PDF-1.7 fixture original')}

    def archive(self, path, item, **changes):
        record = dict(local_filename=self.held_name(item), source_page_url=item['source_url'], published=item['date'],
            pdf_url=item['source_url'].removesuffix('.htm')+'.pdf', bytes=self.hold(item)['size'],
            sha256=self.hold(item)['sha256'], feed_pdf_candidates=item['pdf_candidates'])
        record.update(changes)
        fetcher.append_archive(path/'archive.jsonl', record)
        return record

    def run_fetch(self, path, items, holds, *, force=False):
        hold_path = path / "holds.json"
        hold_path.write_text(json.dumps(holds))
        state_path = path / "seen.json"
        argv = ["fetcher", "--institutions", "bis", "--output-dir", str(path / "pdfs"),
                "--seen-state-path", str(state_path), "--archive-path", str(path / "archive.jsonl"),
                "--dependency-holds", str(hold_path), "--force-reprocess", str(force).lower()]
        def download(session, candidates, destination, *args, **kwargs):
            destination.write_bytes(b"%PDF-1.7 fixture original")
            return candidates[0], "ok"
        with (patch.object(fetcher.sys, "argv", argv),
              patch.object(fetcher, "collect_rss_items", return_value=items) as collect,
              patch.object(fetcher, "download_pdf", side_effect=download) as get_pdf,
              patch.object(fetcher, "http_get", side_effect=lambda session, url, *a, **kw: FakeResponse(text='<a href="'+url.removesuffix(".htm")+'.pdf">Report</a>')) as get_page,
              patch.object(fetcher, "collect_coveo_preview_candidates", side_effect=AssertionError("No preview request")),
              patch.object(fetcher, "write_github_output") as output,
              patch.object(fetcher, "write_source_health_summary"),
              patch.object(fetcher, "log")):
            code = fetcher.main()
        return (code, json.loads(state_path.read_text()),
                json.loads((path / "pdfs" / "institution_run_manifest.json").read_text()),
                get_pdf.call_args_list, get_page.call_args_list, output.call_args_list)

    def test_known_hold_checks_landing_without_pdf_and_new_identity_still_downloads(self):
        held = self.item("work-held", landing=True)
        fresh = self.item("work-new")  # Same title, different exact source identity.
        holds = {"schema": 1, "sources": [self.hold(held)]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            self.archive(path, held)
            code, state, manifest, pdf_calls, page_calls, outputs = self.run_fetch(path, [held, fresh], holds)
            self.assertEqual(code, 0)
            self.assertEqual(manifest["dependency_held_count"], 1)
            self.assertEqual(manifest["downloaded_count"], 1)
            self.assertEqual(manifest["source_checks"][0]["status"], "ok")
            self.assertEqual(manifest["source_checks"][0]["eligible_item_count"], 2)
            self.assertEqual(len(pdf_calls), 1)
            self.assertEqual(pdf_calls[0].args[1], fresh["pdf_candidates"])
            self.assertEqual(len(page_calls), 1)
            self.assertNotIn("bis:" + held["guid"], state["items"])
            self.assertEqual(state["items"]["bis:" + fresh["guid"]]["status"], "downloaded")
            archived = (path / "archive.jsonl").read_text()
            self.assertEqual(archived.count(held["source_url"]), 1)
            self.assertIn(fresh["source_url"], archived)
            # The next schedule must still classify the hold, not silently mark
            # it completed; the unrelated successful download is seen normally.
            again = self.run_fetch(path, [held, fresh], holds)
            self.assertEqual(again[2]["dependency_held_count"], 1)
            self.assertEqual(again[2]["downloaded_count"], 0)
            self.assertEqual(again[3], [])
            self.assertNotIn("bis:" + held["guid"], again[1]["items"])

    def test_hold_is_not_overridden_by_force_reprocess(self):
        item = self.item("work-held", landing=True)
        with tempfile.TemporaryDirectory() as directory:
            self.archive(Path(directory), item)
            result = self.run_fetch(Path(directory), [item],
                                    {"schema": 1, "sources": [self.hold(item)]}, force=True)
        self.assertEqual(result[0], 0)
        self.assertEqual(result[1]["items"], {})
        self.assertEqual(result[2]["dependency_held_count"], 1)
        self.assertEqual(result[2]["downloaded_count"], 0)
        self.assertEqual(result[3], [])
        self.assertEqual(len(result[4]), 1)

    def test_malformed_export_is_rejected_before_source_requests(self):
        source = self.hold(self.item('held'))
        for holds in ({'schema': True, 'sources': []}, {'schema': 2, 'sources': []},
                      {'schema': 1, 'sources': [dict(source, source='../report.pdf')]},
                      {'schema': 1, 'sources': [dict(source, source='bad\\name.pdf')]},
                      {'schema': 1, 'sources': [dict(source, source='bad\x00name.pdf')]},
                      {'schema': 1, 'sources': [dict(source, size=True)]},
                      {'schema': 1, 'sources': 'report.pdf'}, {'schema': 1, 'sources': [], 'extra': True}):
            with self.subTest(holds=holds), tempfile.TemporaryDirectory() as directory:
                with patch.object(fetcher, "collect_rss_items", side_effect=AssertionError("No source request")):
                    with self.assertRaisesRegex(ValueError, "dependency export invalid"):
                        self.run_fetch(Path(directory), [], holds)

    def test_same_guid_and_title_changed_date_or_direct_pdf_bypasses_hold(self):
        original = self.item('unchanged-guid')
        for changes in ({'date': (fetcher.datetime.now(fetcher.timezone.utc) - fetcher.timedelta(hours=1)).isoformat()},
                        {'pdf_candidates': ['https://www.bis.org/publ/revised.pdf']}):
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as directory:
                path = Path(directory); self.archive(path, original)
                changed = dict(original, **changes)
                result = self.run_fetch(path, [changed], {'schema': 1, 'sources': [self.hold(original)]})
                self.assertEqual(result[2]['dependency_held_count'], 0)
                self.assertEqual(result[2]['downloaded_count'], 1)
                self.assertEqual(len(result[3]), 1)
                row = result[2]['downloaded'][0]
                self.assertEqual(row['sha256'], self.hold(original)['sha256'])
                self.assertEqual(row['feed_pdf_candidates'], changed['pdf_candidates'])

    def test_coming_soon_filename_collision_never_suppresses_new_report(self):
        original = self.item('same-guid', title='Coming Soon')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            self.archive(path, original, pdf_url='https://www.imf.org/gfsr-oct2026.pdf')
            self.archive(path, original, pdf_url='https://www.imf.org/weo-oct2021.pdf')
            result = self.run_fetch(path, [original], {'schema': 1, 'sources': [self.hold(original)]})
            self.assertEqual(result[2]['dependency_held_count'], 0)
            self.assertEqual(result[2]['downloaded_count'], 1)

    def test_missing_wrong_size_or_wrong_sha_archive_never_suppresses(self):
        original = self.item('held')
        for changes in (None, {'bytes': 1}, {'sha256': '0'*64}, {'published': ''}):
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                if changes is not None: self.archive(path, original, **changes)
                result = self.run_fetch(path, [original], {'schema': 1, 'sources': [self.hold(original)]})
                self.assertEqual(result[2]['dependency_held_count'], 0)
                self.assertEqual(result[2]['downloaded_count'], 1)

    def test_legacy_unique_url_page_date_size_requires_matching_current_direct_pdf(self):
        original = self.item('held')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory); record = self.archive(path, original)
            del record['sha256']; del record['feed_pdf_candidates']
            (path/'archive.jsonl').write_text(json.dumps(record)+'\n')
            result = self.run_fetch(path, [original], {'schema': 1, 'sources': [self.hold(original)]})
            self.assertEqual(result[2]['dependency_held_count'], 1)
            versions = fetcher.dependency_hold_versions(path/'archive.jsonl', [self.hold(original)])
            self.assertFalse(fetcher.matches_dependency_hold(versions, self.held_name(original), dict(original, pdf_candidates=[])))

    def test_legacy_imf_working_paper_uses_only_exact_producer_candidate_pair(self):
        name = 'IMF_Does-Foreign-Borrowing-Lift-Growth_8aaa5d8a.pdf'
        primary = 'https://www.imf.org/-/media/files/publications/wp/2026/english/wpiea2026216-source-pdf.pdf'
        page = 'https://www.imf.org/en/publications/wp/issues/2026/10/03/does-foreign-borrowing-lift-growth-580148'
        date = '2026-10-02T04:00:00+00:00'
        candidates = fetcher.derive_imf_pdf_candidates({'imfseries': 'Working Papers', 'seriesvolumeno': '2026/216'})
        source = {'source': name, 'sha256': 'fc791b9b2374eadd7820527ea99e160a5d7802ac17fc5e1df658f2b6c876975b', 'size': 17202708}
        row = dict(local_filename=name, source_page_url=page, published=date, pdf_url=primary, bytes=source['size'])
        item = dict(source_url=page, date=date, pdf_candidates=candidates)
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'archive.jsonl'
            versions = fetcher.dependency_hold_versions(archive, [source], [row])
            self.assertEqual(candidates, [primary, primary.replace('-source-pdf', '')])
            self.assertTrue(fetcher.matches_dependency_hold(versions, name, item))
            for changes in ({'pdf_candidates': list(reversed(candidates))},
                            {'pdf_candidates': candidates + ['https://www.imf.org/other.pdf']},
                            {'pdf_candidates': [primary, 'https://www.imf.org/other.pdf']},
                            {'pdf_candidates': [value.replace('2026216', '2026217') for value in candidates]},
                            {'date': '2026-10-03T04:00:00+00:00'},
                            {'source_url': page + '-revised'}):
                with self.subTest(changes=changes):
                    self.assertFalse(fetcher.matches_dependency_hold(versions, name, dict(item, **changes)))
            # A legacy archive using the alternate URL cannot prove that the
            # currently preferred PDF is unchanged.
            alternate = fetcher.dependency_hold_versions(archive, [source], [dict(row, pdf_url=candidates[1])])
            self.assertFalse(fetcher.matches_dependency_hold(alternate, name, item))
            wrong_size = fetcher.dependency_hold_versions(archive, [source], [dict(row, bytes=1)])
            self.assertFalse(fetcher.matches_dependency_hold(wrong_size, name, item))
            # Modern records retain exact ordered feed-candidate matching.
            modern = fetcher.dependency_hold_versions(archive, [source], [dict(row, feed_pdf_candidates=candidates)])
            self.assertTrue(fetcher.matches_dependency_hold(modern, name, item))
            self.assertFalse(fetcher.matches_dependency_hold(modern, name, dict(item, pdf_candidates=[primary])))

    def test_live_empty_feed_hold_binds_current_identity_and_all_historical_bytes(self):
        row, item, source = live_hold_fixture()
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory)/'archive.jsonl'
            versions = fetcher.dependency_hold_versions(archive, [source], [row])
            self.assertTrue(fetcher.matches_dependency_hold(versions, source['source'], item))
            for changes in ({'guid': 'different'}, {'title': item['title']+' revised'},
                            {'source_url': item['source_url']+'-revised'}, {'date': '2026-10-12T00:00:00+00:00'},
                            {'pdf_candidates': [row['pdf_url']]}, {'pdf_candidates': ()}):
                with self.subTest(changes=changes):
                    self.assertFalse(fetcher.matches_dependency_hold(versions, source['source'], dict(item, **changes)))
            self.assertFalse(fetcher.matches_dependency_hold(versions, source['source'], item, []))
            for fields in ({'imf_live_download', 'institution', 'title'}, {'imf_live_download'},
                           {'sha256'}, {'feed_pdf_candidates'}):
                changed = {key: value for key, value in row.items() if key not in fields}
                with self.subTest(fields=fields):
                    held = fetcher.dependency_hold_versions(archive, [source], [changed])
                    self.assertFalse(fetcher.matches_dependency_hold(held, source['source'], item))
            legacy = {key: value for key, value in row.items() if key not in {'imf_live_download', 'institution', 'title', 'sha256'}}
            held = fetcher.dependency_hold_versions(archive, [source], [legacy, row])
            self.assertFalse(fetcher.matches_dependency_hold(held, source['source'], item))
            for change in ({'size': source['size']+1}, {'sha256': 'f'*64}):
                held = fetcher.dependency_hold_versions(archive, [dict(source, **change)], [row])
                self.assertFalse(fetcher.matches_dependency_hold(held, source['source'], item))

    def test_live_hold_rejects_incomplete_mixed_invalid_or_conflicting_proof(self):
        row, item, source = live_hold_fixture()
        variants = []
        for missing in row['imf_live_download']:
            value = copy.deepcopy(row); del value['imf_live_download'][missing]; variants.append(value)
        for changes in ({'imf_live_download_unknown': True}, {'acquisition_method': 'verified_original_cache'},
                        {'verified_original_pages': 14}, {'institution': 'bis'}, {'title': 'Different title'},
                        {'published': '2026-10-13'}, {'published': 'invalid'}, {'sha256': None}):
            variants.append(dict(row, **changes))
        for changes in ({'source_guid': 'wrong'}, {'source_url': row['source_page_url']+'-different'},
                        {'landing_status': True}, {'sha256': 'f'*64}, {'bytes': True},
                        {'pdf_url': 'https://unofficial.example/report.pdf'}, {'extra': True}):
            variants.append(dict(row, imf_live_download=dict(row['imf_live_download'], **changes)))
        with tempfile.TemporaryDirectory() as directory:
            for value in variants:
                with self.subTest(value=value):
                    held = fetcher.dependency_hold_versions(Path(directory)/'archive.jsonl', [source], [value])
                    self.assertFalse(fetcher.matches_dependency_hold(held, source['source'], item))
            conflicting = copy.deepcopy(row); conflicting['imf_live_download']['identity_sha256'] = 'f'*64
            held = fetcher.dependency_hold_versions(Path(directory)/'archive.jsonl', [source], [row, conflicting])
            self.assertFalse(fetcher.matches_dependency_hold(held, source['source'], item))

    def test_real_live_hold_skips_resolution_without_marking_seen_or_retiring_pending(self):
        row, item, source = live_hold_fixture()
        item['date'] = row['published'] = fetcher.datetime.now(fetcher.timezone.utc).isoformat()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory); holds = path/'holds.json'; pending_path = path/'pending.json'
            holds.write_text(json.dumps(dict(schema=1, sources=[source], versions=[row])))
            pending = fetcher.PendingIntake(pending_path, {}, now=fetcher.datetime.now(fetcher.timezone.utc))
            pending.admit(item, 7); pending.save()
            argv = ['fetcher', '--institutions', 'imf', '--output-dir', str(path/'pdfs'),
                    '--archive-path', str(path/'archive.jsonl'), '--seen-state-path', str(path/'seen.json'),
                    '--dependency-holds', str(holds), '--pending-intake-path', str(pending_path)]
            with (patch.object(fetcher.sys, 'argv', argv),
                  patch.object(fetcher, 'collect_coveo_items', return_value=[item]),
                  patch.object(fetcher, 'collect_coveo_preview_candidates', side_effect=AssertionError('No source resolution')),
                  patch.object(fetcher, 'download_pdf', side_effect=AssertionError('No original download')),
                  patch.object(fetcher, 'resolve_working_proxy', return_value=None),
                  patch.object(fetcher, 'log'), patch.object(fetcher, 'write_github_output'),
                  patch.object(fetcher, 'write_source_health_summary')):
                self.assertEqual(fetcher.main(), 0)
            manifest = json.loads((path/'pdfs/institution_run_manifest.json').read_text())
            self.assertEqual((manifest['dependency_held_count'], manifest['downloaded_count']), (1, 0))
            self.assertEqual(json.loads((path/'seen.json').read_text())['items'], {})
            self.assertIn('imf:'+item['guid'], json.loads(pending_path.read_text())['items'])
            self.assertFalse((path/'archive.jsonl').exists())

    def test_private_manifest_supplement_enables_missing_archive_but_conflicts_fail_open(self):
        item = self.item('held')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory); row = self.archive(path, item)
            (path/'archive.jsonl').unlink()
            holds = {'schema': 1, 'sources': [self.hold(item)], 'versions': [row]}
            result = self.run_fetch(path, [item], holds)
            self.assertEqual(result[2]['dependency_held_count'], 1)
            self.archive(path, item, pdf_url='https://www.bis.org/different.pdf')
            result = self.run_fetch(path, [item], holds)
            self.assertEqual(result[2]['dependency_held_count'], 0)
            self.assertEqual(result[2]['downloaded_count'], 1)

    def test_empty_candidate_lists_require_landing_resolution_and_changed_link_bypasses_hold(self):
        item = self.item('held', landing=True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory); self.archive(path, item)
            versions = fetcher.dependency_hold_versions(path/'archive.jsonl', [self.hold(item)])
            self.assertFalse(fetcher.matches_dependency_hold(versions, self.held_name(item), item))
            self.assertFalse(fetcher.matches_dependency_hold(versions, self.held_name(item), item,
                             ['https://www.bis.org/new.pdf']))
            self.assertTrue(fetcher.matches_dependency_hold(versions, self.held_name(item), item,
                            [item['source_url'].removesuffix('.htm')+'.pdf']))


class CoveoPreviewTests(unittest.TestCase):
    def test_cached_html_exposes_country_report_pdf(self) -> None:
        cached_html = (
            '<html><a href="/-/media/files/publications/cr/2026/english/'
            '1zweea2026002.pdf">Download PDF</a></html>'
        )

        candidates = fetcher.scrape_pdf_candidates(
            cached_html,
            "https://www.imf.org/en/Publications/CR/Issues/2026/08/07/zimbabwe",
        )

        self.assertEqual(candidates[0], COUNTRY_REPORT_URL)

    def test_cached_stock_number_resolves_fresh_country_report(self) -> None:
        cached_html = (
            '<li><p>Stock No<!-- -->:</p>'
            '<p role="presentation">1MNGEA2026001</p></li>'
        )

        candidates = fetcher.scrape_imf_preview_candidates(
            cached_html,
            (
                "https://www.imf.org/en/publications/cr/issues/2026/08/05/"
                "mongolia-2026-article-iv-consultation-discussions"
            ),
        )

        self.assertEqual(candidates[0], MONGOLIA_COUNTRY_REPORT_URL)
        self.assertEqual(
            candidates[1],
            MONGOLIA_COUNTRY_REPORT_URL.removesuffix(".pdf") + "-source-pdf.pdf",
        )

    def test_coveo_items_keep_preview_id_and_filter_rollups(self) -> None:
        payload = {
            "totalCount": 2,
            "results": [
                {
                    "title": "Zimbabwe: Staff Report",
                    "uniqueId": "country-report-cache-id",
                    "raw": {
                        "clickableuri": (
                            "https://www.imf.org/en/Publications/CR/Issues/2026/08/07/"
                            "zimbabwe-staff-report"
                        ),
                        "permanentid": "country-report",
                        "imfseries": "IMF Staff Country Reports",
                        "seriesvolumeno": "2026/212",
                    },
                },
                {
                    "title": "Commodity Special Feature",
                    "uniqueId": "rollup-cache-id",
                    "raw": {
                        "clickableuri": (
                            "https://www.imf.org/en/Publications/SPROLLs/"
                            "commodity-special-feature"
                        ),
                        "permanentid": "rollup",
                    },
                },
            ],
        }
        cfg = dict(fetcher.INSTITUTIONS["imf"])

        with patch.object(fetcher, "http_post", return_value=FakeResponse(json_data=payload)):
            items = fetcher.collect_coveo_items(cfg, object(), timeout=10, rows=25)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["guid"], "country-report")
        self.assertEqual(items[0]["coveo_unique_id"], "country-report-cache-id")

    def test_preview_helper_calls_coveo_html_endpoint(self) -> None:
        captured: dict = {}
        cached_html = f'<a href="{COUNTRY_REPORT_URL}">PDF</a>'

        def fake_http_get(session, url, timeout, **kwargs):
            captured.update({"url": url, "timeout": timeout, **kwargs})
            return FakeResponse(text=cached_html)

        cfg = dict(fetcher.INSTITUTIONS["imf"])
        with patch.object(fetcher, "http_get", side_effect=fake_http_get):
            candidates = fetcher.collect_coveo_preview_candidates(
                cfg,
                object(),
                "country-report-cache-id",
                "https://www.imf.org/en/Publications/CR/Issues/2026/08/07/zimbabwe",
                12,
            )

        self.assertEqual(candidates[0], COUNTRY_REPORT_URL)
        self.assertTrue(captured["url"].endswith("/rest/search/v2/html"))
        self.assertEqual(
            captured["params"],
            {
                "organizationId": "imfproduction561s308u",
                "uniqueId": "country-report-cache-id",
            },
        )
        self.assertTrue(captured["headers"]["Authorization"].startswith("Bearer "))


class DuckDuckGoFallbackTests(unittest.TestCase):
    RESULT_HTML = (
        '<html><a href="https://www.mckinsey.com/~/media/mckinsey/'
        'featured-insights/2026/example-report.pdf">Example report</a></html>'
    )
    STORE_HTML = (
        '<article><h5><span>Independent official report</span></h5>'
        '<time datetime="2026-08-22T12:00:00Z">August 22, 2026</time>'
        '<a href="#/download/%2F~%2Fmedia%2Fmckinsey%2Fofficial-report.pdf">'
        'Report (20 pages)</a></article>'
    )

    @staticmethod
    def config() -> dict:
        return {
            "query": "site:mckinsey.com filetype:pdf",
            "recent_years": 0,
            "fallback_pdf_listing_urls": [
                "https://www.mckinsey.com/featured-insights/insights-store",
            ],
        }

    def test_browser_timeout_falls_back_to_plain_requests(self) -> None:
        browser = Mock()
        browser.get.side_effect = fetcher.requests.Timeout("fixture timeout")
        session = Mock()
        session.get.return_value = FakeResponse(text=self.RESULT_HTML)

        with (
            patch.object(fetcher, "_HAS_CFFI", True),
            patch.object(fetcher, "cffi_requests", browser),
        ):
            items = fetcher.collect_ddg_items(self.config(), session, timeout=60, df="")

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Example report")
        self.assertEqual(browser.get.call_count, 1)
        self.assertEqual(session.get.call_count, 1)
        self.assertEqual(session.get.call_args.kwargs["timeout"], 25)

    def test_ddg_challenge_falls_back_to_official_listing(self) -> None:
        session = Mock()
        session.get.side_effect = [
            FakeResponse(
                text='<form class="challenge-form">bots use DuckDuckGo too.</form>',
                status_code=202,
            ),
            FakeResponse(text=self.STORE_HTML),
        ]

        with patch.object(fetcher, "_HAS_CFFI", False):
            items = fetcher.collect_ddg_items(self.config(), session, timeout=10, df="")

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Independent official report")
        self.assertEqual(items[0]["date"], "2026-08-22T12:00:00Z")
        self.assertEqual(
            items[0]["source_url"],
            "https://www.mckinsey.com/~/media/mckinsey/official-report.pdf",
        )
        called_urls = [call.args[0] for call in session.get.call_args_list]
        self.assertEqual(
            called_urls,
            [
                "https://html.duckduckgo.com/html/",
                "https://www.mckinsey.com/featured-insights/insights-store",
            ],
        )

    def test_official_listing_parser_uses_publication_date_for_recent_filter(self) -> None:
        year = str(fetcher.datetime.now(fetcher.timezone.utc).year)
        store_html = self.STORE_HTML.replace("2026", year)
        session = Mock()
        session.get.side_effect = [
            fetcher.requests.Timeout("fixture timeout"),
            FakeResponse(text=store_html),
        ]
        cfg = self.config()
        cfg["recent_years"] = 1

        with patch.object(fetcher, "_HAS_CFFI", False):
            items = fetcher.collect_ddg_items(cfg, session, timeout=10, df="")

        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["date"].startswith(year))

    def test_all_transport_failures_raise_source_health_error(self) -> None:
        session = Mock()
        session.get.side_effect = fetcher.requests.Timeout("fixture timeout")

        with (
            patch.object(fetcher, "_HAS_CFFI", False),
            self.assertRaisesRegex(RuntimeError, "unavailable across all routes"),
        ):
            fetcher.collect_ddg_items(self.config(), session, timeout=10, df="")

        self.assertEqual(session.get.call_count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
