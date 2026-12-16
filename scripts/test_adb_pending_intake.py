"""Use the November 30 production incident to exercise ADB's normal intake."""
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape

import requests

import adb_pending_intake as adb
import fetch_institution_latest_pdfs as fetcher
from institution_source_health import classify


FIXTURE = json.loads((Path(__file__).parent / "fixtures/institution_sources/adb_rate_limit_20261130.json").read_text())
NOW = datetime.fromisoformat(FIXTURE["manifest"]["generated_at"])
ROWS = FIXTURE["refused_rss_items"]
SPECIAL_PDF = "https://www.adb.org/sites/default/files/publication/1192461/key-indicators-2026-special-supplement.pdf"
SPECIAL_TITLE = f'<meta property="og:title" content="{escape(ROWS[0]["title"])}">'
SPECIAL_PAGE = SPECIAL_TITLE + f'<a href="{SPECIAL_PDF}">Download</a>'


def feed(rows):
    items = [f'<item><guid>{r["guid"]}</guid><link>{r["source_url"]}</link><title>{escape(r["title"])}</title>'
             f'<pubDate>{r["date"]}</pubDate></item>' for r in rows]
    return "<rss><channel>" + "".join(items) + "</channel></rss>"


class IntakeTests(unittest.TestCase):
    def run_fetch(self, root, now, responder, *, cap=25):
        calls = []

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        def reply(adapter, request, **kwargs):
            calls.append(request.url)
            code, body, headers = responder(request.url)
            resp = requests.Response()
            resp.request, resp.url, resp.status_code = request, request.url, code
            resp.headers.update(headers)
            resp._content = body.encode() if isinstance(body, str) else body
            resp._content_consumed = True
            return resp

        argv = ["fetcher", "--institutions", "adb", "--output-dir", str(root / "pdfs"),
                "--date", now.strftime("%y%m%d"), "--since-days", "7", "--max-per-institution", str(cap),
                "--archive-path", str(root / "archive.jsonl"), "--seen-state-path", str(root / "seen.json"),
                "--adb-pending-intake-path", str(root / "adb.json")]
        with (patch.object(fetcher.sys, "argv", argv), patch.object(fetcher, "datetime", Clock),
              patch.object(adb, "datetime", Clock), patch.object(requests.adapters.HTTPAdapter, "send", reply),
              patch.object(fetcher.time, "sleep", side_effect=AssertionError("no immediate throttle retry")),
              patch.object(fetcher, "write_github_output"), patch.object(fetcher, "write_source_health_summary")):
            code = fetcher._main()
        manifest = json.loads((root / "pdfs/institution_run_manifest.json").read_text())
        classify(manifest, producer_exit_code=code, log_exit_code=0, date_folder=now.strftime("%y%m%d"), institutions="adb")
        return calls, manifest

    def test_real_incident_and_existing_accepted_originals(self):
        manifest = FIXTURE["manifest"]
        health = classify(manifest, producer_exit_code=0, log_exit_code=0, date_folder="261130", institutions="adb")
        self.assertEqual(health["source_health_failed_institutions"], "adb")
        check = manifest["source_checks"][0]
        self.assertEqual((check["item_count"], check["new_pdf_count"], check["resolution_failure_count"]), (10, 4, 6))
        self.assertEqual(len({row["guid"] for row in ROWS}), 6)
        self.assertFalse({r["source_url"] for r in ROWS} & {r["source_page_url"] for r in manifest["downloaded"]})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "adb.json"
            queue = adb.AdbIntake(path, {}, NOW, FIXTURE["run_id"])
            for row in ROWS:
                queue.remember(row, 7)
            saved = adb.AdbIntake(path, {}, NOW)
            self.assertEqual(set(saved.items), {r["guid"] for r in ROWS})

    def test_incident_reproduces_persisted_official_items_and_preserves_acceptance(self):
        queue_path = Path(__file__).resolve().parents[1] / "institution_feeds/pending_intake/adb.json"
        # State evolves in production. Only original incident entries still pending
        # must match the publisher RSS and the incident that admitted them.
        data = adb.AdbIntake(queue_path, {}, NOW)
        expected = {item["guid"]: item for item in ROWS}
        for guid, row in data.items.items():
            if row["run_id"] == FIXTURE["run_id"]:
                self.assertEqual((row["source_url"], row["published"], row["title"]),
                                 (expected[guid]["source_url"], expected[guid]["date"], expected[guid]["title"]))

    def test_retry_after_seconds_and_default_next_source_day(self):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW.astimezone(tz)
        for header, expected in (("", "2026-12-01T00:00:00+08:00"), ("3", "2026-12-01T00:00:00+08:00"),
                                 ("86400", "2026-12-01T03:27:26.381065+00:00")):
            with self.subTest(header=header), tempfile.TemporaryDirectory() as tmp:
                queue = adb.AdbIntake(Path(tmp) / "adb.json", {}, NOW)
                response = requests.Response()
                response.url, response.status_code = ROWS[0]["source_url"], 429
                response.headers["Retry-After"] = header
                with patch.object(adb, "datetime", Clock):
                    queue.rate_limit(response)
                self.assertEqual(queue.retry_at, datetime.fromisoformat(expected))

    def test_adb_key_indicators_special_supplement_is_its_own_publication(self):
        slug = "key-indicators-2026-special-supplement"
        page = ROWS[0]["source_url"]
        link = "/sites/default/files/publication/1192461/" + slug + ".pdf"
        title = SPECIAL_TITLE
        body = title + f'<a href="{link}">Download</a>'

        def candidates(markup, *, requested=page, landing=page):
            return fetcher.scrape_pdf_candidates(markup, landing, publication_url=requested, publication_guid="1192461")

        self.assertEqual(candidates(body), [SPECIAL_PDF])
        other = f'<a href="{link.replace(slug, "tables")}">Data tables</a>'
        self.assertEqual(candidates(other + body), [SPECIAL_PDF])
        for invalid in (title + other,
                        body.replace("1192461", "1192462"),
                        body.replace(slug, "key-indicators-2025-special-supplement"),
                        body.replace(".pdf", "-appendix.pdf"),
                        body.replace(link, "https://other.example" + link),
                        body.replace(title, "")):
            with self.subTest(invalid=invalid):
                self.assertEqual(candidates(invalid), [])
        ordinary = page.removesuffix("-special-supplement")
        self.assertEqual(candidates(body, requested=ordinary, landing=ordinary), [])
        self.assertEqual(candidates(body, requested=ordinary), [])
        self.assertEqual(candidates(body, landing=ordinary), [])

    def test_429_keeps_all_eligible_items_without_retrying_or_consuming_them(self):
        first = ROWS[0]
        pdf = SPECIAL_PDF
        for refused in (first["source_url"], pdf):
            with self.subTest(refused=refused), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                def respond(url):
                    if url.endswith("/rss/publications"):
                        return 200, feed(ROWS), {}
                    if url == refused:
                        return 429, "Please retry later", {"Retry-After": "Wed, 02 Dec 2026 14:00:00 GMT"}
                    if url == first["source_url"]:
                        return 200, SPECIAL_PAGE, {}
                    self.fail(f"unexpected HTTP request {url}")
                calls, manifest = self.run_fetch(root, NOW, respond)
                self.assertEqual(calls[-1], refused)
                self.assertEqual(manifest["source_checks"][0]["resolution_failure_count"], 6)
                pending = json.loads((root / "adb.json").read_text())
                self.assertEqual(set(pending["items"]), {r["guid"] for r in ROWS})
                self.assertEqual(adb.moment(pending["retry_at"]), datetime(2026, 12, 2, 14, tzinfo=timezone.utc))
                calls, _ = self.run_fetch(root, datetime(2026, 12, 1, 2, tzinfo=timezone.utc),
                                          lambda url: self.fail("must respect pending Retry-After"))
                self.assertEqual(calls, [])

    def test_expired_item_missing_from_rss_replays_once_after_accepted_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = adb.AdbIntake(root / "adb.json", {}, NOW, FIXTURE["run_id"])
            for item in ROWS:
                queue.remember(item, 7)
            first = ROWS[0]
            pdf = SPECIAL_PDF
            def respond(url):
                if url.endswith("/rss/publications"):
                    return 200, feed([]), {}
                if url == first["source_url"]:
                    return 200, SPECIAL_PAGE, {}
                if url == pdf:
                    return 200, b"%PDF-1.5\nexact original", {}
                self.fail(url)
            after_cutoff = datetime(2026, 12, 9, 4, tzinfo=timezone.utc)
            # A stale earlier run may have written too_old, which is not an accepted handoff.
            (root / "seen.json").write_text(json.dumps({"version": 1, "items": {
                "adb:" + first["guid"]: {"first_seen": "2026-12-02", "status": "too_old"}}}))
            calls, manifest = self.run_fetch(root, after_cutoff, respond, cap=1)
            self.assertEqual(calls.count(pdf), 1)
            self.assertEqual([r["source_page_url"] for r in manifest["downloaded"]], [first["source_url"]])
            self.assertEqual(len(adb.AdbIntake(root / "adb.json", {}, after_cutoff).items), 6)
            committed_seen = json.loads((root / "seen.json").read_text())["items"]
            self.assertEqual(set(adb.AdbIntake(root / "adb.json", committed_seen, after_cutoff).items),
                             {r["guid"] for r in ROWS[1:]})

    def test_recovered_aliases_free_retry_slots_before_the_queue_limit(self):
        def alias(row):
            return fetcher.recovered_publication_key(
                "adb", row["source_url"], row["date"], fetcher.short_hash("adb:" + row["guid"]))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "adb.json"
            queue = adb.AdbIntake(path, {}, NOW, FIXTURE["run_id"])
            for row in ROWS:
                queue.remember(row, 7)
            accepted = {"status": "downloaded", "first_seen": "2026-12-03"}
            target, other = ROWS[4:]
            seen = {
                alias(ROWS[0]): accepted,
                alias(ROWS[1]): {**accepted, "status": "duplicate_pdf"},
                "adb:" + ROWS[2]["guid"]: accepted,
                "adb:" + ROWS[3]["guid"]: accepted,
                alias(ROWS[3]): accepted,
                alias(target): {**accepted, "status": "too_old"},
                alias({**target, "source_url": other["source_url"]}): accepted,
                alias({**target, "guid": other["guid"]}): accepted,
                alias({**target, "date": "2026-11-26"}): accepted,
            }
            (root / "seen.json").write_text(json.dumps({"version": 1, "items": seen}))
            after_cutoff = datetime(2026, 12, 9, 4, tzinfo=timezone.utc)
            self.assertEqual(list(adb.AdbIntake(path, seen, after_cutoff).items), [target["guid"], other["guid"]])
            # A recovery verifying the raw queue still receives every original GUID.
            self.assertEqual(list(adb.AdbIntake(path, {}, after_cutoff).items), [r["guid"] for r in ROWS])

            def respond(url):
                if url.endswith("/rss/publications"):
                    return 200, feed([]), {}
                self.assertEqual(url, target["source_url"])
                return 429, "Please retry later", {}

            calls, _ = self.run_fetch(root, after_cutoff, respond, cap=1)
            self.assertEqual(calls, ["https://www.adb.org/rss/publications", target["source_url"]])
            saved = json.loads(path.read_text())
            self.assertEqual(list(saved["items"]), [other["guid"], target["guid"]])
            self.assertEqual(saved["retry_at"], "2026-12-10T00:00:00+08:00")
            self.assertEqual(json.loads((root / "seen.json").read_text())["items"], seen)


if __name__ == "__main__":
    unittest.main()
