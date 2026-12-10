import copy
from datetime import date, timedelta
import io
import json
import unittest
from unittest import mock

import audit_portal_research_coverage as coverage
from audit_portal_seo_live import FetchResult
import portal_keyword_opportunities as kw
import summarize_portal_growth_range as growth


DAY = date(2026, 11, 12)
START = DAY - timedelta(days=6)
DATES = {d.isoformat() for d in growth.date_range(START, DAY)}
REPORT = "a" * 24
PAGE = f"/reports/{REPORT}.html"
CATALOG = {"items": [{"id": REPORT, "title": "NVIDIA HBM memory outlook", "bank_name": "Goldman Sachs", "date_folder": "261111"},
                     {"id": "b" * 24, "title": "NVIDIA excluded", "bank_name": "Jefferies", "date_folder": "261112"}]}


def session(key, path=PAGE, ref="", searches=(), medium=""):
    row = growth.Session(key, "private-visitor", DAY, path, referrer_host=ref, utm_medium=medium)
    row.events = [{"type": "search", "query": query} for query in searches]
    return row


def report(rows=(), gsc=None, verify=lambda path: True):
    return kw.build_opportunities(rows, CATALOG, START, DAY, DATES, verify, gsc=gsc)


class Missing(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class Bucket:
    def __init__(self):
        self.data = {}
        self.writes = 0

    def get_object(self, Bucket, Key):
        if Key not in self.data:
            raise Missing()
        etag, payload = self.data[Key]
        return {"ETag": etag, "Body": io.BytesIO(payload)}

    def put_object(self, Bucket, Key, Body, **options):
        if Key in self.data:
            assert options["IfMatch"] == self.data[Key][0]
        else:
            assert options["IfNoneMatch"] == "*"
        self.writes += 1
        self.data[Key] = str(self.writes), Body


class Tests(unittest.TestCase):
    def test_on_site_and_referrer_signals_count_unique_sessions_without_exposing_queries(self):
        rows = [session("private-one", "/ja" + PAGE, "www.google.com", ["Nvidia confidential@example.invalid"] * 4),
                session("private-two", PAGE, "chatgpt.com"), session("private-three", PAGE, "google.com.evil.invalid"),
                session("private-four", PAGE, "google.com", medium="cpc"), session("private-five", "/", "", ["NVidia"])]
        value = report(rows)
        nvidia = next(r for r in value["opportunities"] if r["key"] == "company:nvidia")
        self.assertEqual((nvidia["signal_sessions"], nvidia["onsite_search_sessions"], nvidia["search_referral_sessions"],
                          nvidia["ai_referral_sessions"]), (3, 2, 1, 1))
        self.assertEqual(nvidia["public_reports"], 1)
        self.assertEqual(nvidia["landing_path"], PAGE)
        for private in ("private-one", "confidential@example.invalid", "private-visitor", "google.com.evil.invalid"):
            self.assertNotIn(private, json.dumps(value))
        self.assertIsNone(nvidia["gsc"])
        kw.validate_report(value)

    def test_observed_locale_entry_and_verified_subject_destination_have_distinct_roles(self):
        gsc = {"schema": "portal-gsc-keyword-signals-v1", "start_date": "2026-08-01", "end_date": "2026-10-31",
               "rows": [{"key": "company:nvidia", "landing_path": "/vi/", "clicks": 0, "impressions": 1,
                         "intents": {"analyst-views": {"clicks": 0, "impressions": 1}}},
                        {"key": "company:amd", "landing_path": "/private/unsafe", "clicks": 0, "impressions": 1}]}
        result = report(gsc=gsc)
        one = result["opportunities"][0]
        self.assertEqual(one["gsc"]["observed_landing_pages"], [{"path": "/vi/", "clicks": 0, "impressions": 1}])
        self.assertEqual(one["gsc"]["intents"]["analyst-views"]["impressions"], 1)
        self.assertEqual((one["landing_path"], one["onsite_search_sessions"], one["search_referral_sessions"]), (PAGE, 0, 0))
        self.assertIsNone(result["unmatched"][0]["landing_path"])
        self.assertNotIn("/private/unsafe", json.dumps(result))
        kw.validate_report(result)
        denied = report(gsc=gsc, verify=lambda path: False)
        self.assertEqual(denied["opportunities"], [])
        self.assertEqual({r["key"] for r in denied["unmatched"]}, {"company:amd", "company:nvidia"})
        with self.assertRaises(ValueError):
            report(gsc={**gsc, "rows": [gsc["rows"][0]] * 2})

    def test_gold_and_gpu_proposals_require_the_subject_to_be_present(self):
        self.assertIn("subject:gpu", kw.research_keys("Enterprise GPUs"))
        self.assertIn("subject:gold", kw.research_keys("黄金与利率"))
        self.assertNotIn("subject:gold", kw.research_keys("Goldman Sachs copper report"))
        self.assertNotIn("subject:gpu", kw.research_keys("Nvidia shares"))

    def test_existing_sources_do_not_mint_an_unverified_or_offsite_canonical(self):
        url = "https://example.invalid" + PAGE
        def response(html, status=200):
            return FetchResult(status, url, {}, html.encode())
        verify = kw.live_page_check("https://example.invalid")
        for result, ok in [(response(f'<link rel="canonical" href="{url}">'), True),
                           (response('<link rel="canonical" href="https://other.invalid/">'), False),
                           (response(f'<link rel="canonical" href="{url}"><meta name="robots" content="noindex">'), False),
                           (response("", 410), False)]:
            with mock.patch.object(kw, "HttpFetcher", return_value=lambda *a, **k: result):
                self.assertEqual(verify(PAGE), ok)
        with mock.patch.object(kw.time, "sleep"), mock.patch.object(kw, "HttpFetcher", return_value=lambda *a, **k: response("", 503)), self.assertRaises(RuntimeError):
            verify(PAGE)

    def test_weekly_archives_retry_cleanly_and_never_roll_back_latest(self):
        value = report([session("a", ref="chatgpt.com"), session("b", ref="bing.com")])
        store = Bucket()
        kw.publish_report(value, store, "test")
        kw.publish_report(value, store, "test")
        self.assertEqual(store.writes, 2)
        old = {**value, "start_date": "2026-10-01", "end_date": "2026-10-07",
               "landing_funnel": {**value["landing_funnel"], "previous_start": "2026-09-24", "previous_end": "2026-09-30"}}
        old["landing_funnel"].pop("homepage_experience")  # Historical archive schema.
        kw.publish_report(old, store, "test")
        self.assertEqual(store.writes, 3)
        latest = json.loads(store.data["_analytics/keyword-opportunities/latest.json"][1])
        self.assertEqual(latest["end_date"], DAY.isoformat())
        unsafe = copy.deepcopy(value)
        unsafe["opportunities"][0]["debug"] = "private free text"
        with self.assertRaises(ValueError):
            kw.publish_report(unsafe, store, "test")

    def test_funnel_compares_exact_landing_channel_and_successful_actions_with_low_sample_suppression(self):
        current = [session("session:a", "/", "google.com"), session("session:b", "/", "bing.com"),
                   session("session:c", "/", "chatgpt.com"), session("fallback:private", "/", "google.com")]
        current[0].events = [{"type": "report_open"}, {"type": "report_chat_interaction", "action": "submit"},
                             {"type": "report_chat_interaction", "action": "submit"},
                             {"type": "report_request", "action": "submitted"}]
        previous = [session("session:prior1", "/", "google.com"), session("session:prior2", "/", "bing.com")]
        covered = {d.isoformat() for d in growth.date_range(START - timedelta(days=7), DAY)}
        result = kw.build_opportunities(current, CATALOG, START, DAY, covered, lambda p: True, previous=previous)
        kw.validate_report(result)
        funnel = result["landing_funnel"]
        self.assertTrue(funnel["previous_comparable"])
        search = next(r for r in funnel["rows"] if r["source"] == "search_referral_sessions")
        self.assertEqual(search["current"]["sessions"], 2)
        self.assertEqual(search["change"]["sessions"], 0)
        self.assertEqual(search["change"]["ai_question_sessions"], 1)
        self.assertEqual(search["current"]["report_request_sessions"], 1)
        self.assertIsNone(search["current"]["membership_or_access_application_sessions"])
        ai = next(r for r in funnel["rows"] if r["source"] == "ai_referral_sessions")
        self.assertIsNone(ai["current"]["sessions"])
        self.assertIsNone(ai["change"]["ai_question_sessions"])

    def test_home_layout_uses_observed_first_view_across_all_sources(self):
        def visitor(name, path, ref, views, outcomes=()):
            row = session("session:" + name, path, ref)
            row.events = [dict(type="page_view", path=path, page="home", **view) for view in views] + list(outcomes)
            return row

        authenticated_view = {"placement": "home_research", "user": {"id": "private-account"}}
        outcomes = [{"type": "report_chat_interaction", "action": action} for action in
                    ("composer_impression", "composer_start", "composer_start", "submit")]
        outcomes += [{"type": "account_auth", "action": "register", "status": "success"}, {"type": "report_open"}]
        direct = visitor("direct", "/", "", [authenticated_view], outcomes)
        social = visitor("social", "/index.html", "linkedin.com", [authenticated_view, {"placement": "home_hero"}], outcomes)
        catalog = visitor("catalog", "/", "example.invalid", [{"placement": "home_hero"}])
        legacy = [visitor("legacy" + str(i), "/", "other.example", [{}], [{"type": "report_open", "action": "loading_viewed"}]) for i in range(2)]
        root_without_view = session("session:no-view", "/")
        nested = visitor("nested", "/vi/", "", [authenticated_view])
        reports = []
        for i in range(2):
            row = session(f"session:r{i}", PAGE if i else "/en/report.html")
            row.events = [{"type": "membership_request", "request_kind": "membership", "action": "submitted", "session_id": row.key}]
            reports.append(row)
        current = [direct, direct, social, catalog, root_without_view, nested, *reports, *legacy]
        result = report(current)
        kw.validate_report(result)
        experience = result["landing_funnel"]["homepage_experience"]
        view = experience["current"]
        research = view["layouts"]["home_research"]
        self.assertIsNone(experience["previous"])
        self.assertEqual(research["sessions"], 2)
        for metric in ("verified_signed_in_at_entry_sessions", "research_start_sessions", "research_submit_sessions",
                       "registration_success_sessions", "report_open_sessions"):
            self.assertEqual(research["counts"][metric], 2)
            self.assertEqual(research["rates"][metric], 1.0)
        self.assertIsNone(research["counts"]["membership_or_access_application_sessions"])
        self.assertEqual(view["layouts"]["home_hero"]["state"], "suppressed")
        self.assertEqual(view["layouts"]["legacy_unclassified"]["sessions"], 2)
        self.assertIsNone(view["layouts"]["home_hero"]["rates"]["registration_success_sessions"])
        self.assertEqual(view["report_detail_entry"]["counts"]["membership_or_access_application_sessions"], 2)
        self.assertNotIn("private-account", json.dumps(experience))
        self.assertNotIn("linkedin", json.dumps(experience))

    def test_home_layout_partial_coverage_and_small_outcomes(self):
        current = [session("session:" + str(i), "/") for i in range(3)]
        for row in current:
            row.events = [{"type": "page_view", "placement": "home_hero", "path": "/"}]
        current[0].events.append({"type": "account_auth", "action": "register", "status": "success"})
        current[1].events.append({"type": "account_auth", "action": "register", "status": "error"})
        covered = {DAY.isoformat(), (START - timedelta(days=1)).isoformat()}
        result = kw.build_opportunities(current, CATALOG, START, DAY, covered, lambda p: True, previous=[])
        kw.validate_report(result)
        experience = result["landing_funnel"]["homepage_experience"]
        for period in ("current", "previous"):
            self.assertFalse(experience[period]["complete"])
            self.assertEqual(experience[period]["days_with_events"], 1)
        catalog = experience["current"]["layouts"]["home_hero"]
        self.assertEqual(catalog["sessions"], 3)
        self.assertEqual(catalog["counts"]["verified_signed_in_at_entry_sessions"], 0)
        self.assertIsNone(catalog["counts"]["registration_success_sessions"])
        self.assertIsNone(catalog["rates"]["registration_success_sessions"])
        catalog["rates"]["registration_success_sessions"] = 1/3
        with self.assertRaises(ValueError):
            kw.validate_report(result)

    def test_report_landing_funnel_requires_ordered_observations_and_preserves_old_private_archives(self):
        actions = ("cta_impression", "cta_click", "form_open", "form_start", "form_submit", "submitted")

        def visit(index):
            row = session(f"session:funnel-{index}")
            row.events = [
                dict(type="membership_request", request_kind="membership", placement="report_landing",
                     measurement_version="membership-v1", path=PAGE, session_id=f"funnel-{index}",
                     client_ts=f"2026-11-12T10:00:0{step}Z", action=action, status="success" if step == 5 else "guest")
                for step, action in enumerate(actions)
            ]
            return row

        def window(items):
            return report(items)["landing_funnel"]["homepage_experience"]["current"]

        rows = [visit(i) for i in range(5)]
        rows[0].events[-1]["action"] = "deduplicated"
        rows[1].events.reverse()  # Batch arrival order need not match browser event times.
        rows[2].events += rows[2].events[:]
        rows[3].events[3]["request_kind"] = "access"
        rows[4].events[0]["path"] = "/reports/" + "b" * 24 + ".html"
        result = report(rows)
        kw.validate_report(result)
        summary = result["landing_funnel"]["homepage_experience"]["current"]["report_landing_application"]
        self.assertEqual(list(summary["counts"].values()), [4, 4, 4, 3, 3, 3])
        self.assertEqual(summary["rates_from_previous"]["form_start"], .75)
        self.assertNotIn("funnel-0", json.dumps(summary))
        self.assertNotIn(PAGE, json.dumps(summary))
        del result["landing_funnel"]["homepage_experience"]["current"]["report_landing_application"]
        kw.validate_report(result)

        # Prior static clients or equal/missing browser timestamps cannot establish ordered outcomes.
        for row in rows:
            row.events[0]["placement"] = "deep_link"
        historic = window([rows[0], rows[3]])
        self.assertTrue(all(value is None for value in historic["report_landing_application"]["counts"].values()))
        ambiguous = [visit(6), visit(7)]
        ambiguous[0].events[1]["client_ts"] = ambiguous[0].events[2]["client_ts"]
        ambiguous[1].events[2].pop("client_ts")
        measured = window(ambiguous)["report_landing_application"]
        self.assertEqual(measured["counts"]["cta_click"], 2)
        self.assertIsNone(measured["counts"]["form_open"])
        self.assertIsNone(measured["rates_from_previous"]["form_open"])
        for row in ambiguous:
            for step, event in enumerate(row.events):
                event.update(client_ts="2026-11-12T10:00:00Z", journey_sequence=step + 1)
        self.assertEqual(window(ambiguous)["report_landing_application"]["counts"]["application_accepted"], 2)
        ambiguous[0].events[2]["journey_sequence"] = 2  # Duplicate order, different actions.
        self.assertIsNone(window(ambiguous)["report_landing_application"]["counts"]["form_open"])
        cross_report = [visit(8), visit(9)]
        for row in cross_report:
            for event in row.events[2:]:
                event["path"] = "/reports/" + "b" * 24 + ".html"
        measured = window(cross_report)["report_landing_application"]["counts"]
        self.assertEqual(measured["cta_click"], 2)
        self.assertIsNone(measured["form_open"])
        self.assertIsNone(measured["application_accepted"])
        for row in cross_report:
            for event in row.events:
                event.update(path=PAGE, request_kind="access")
        self.assertTrue(all(n is None for n in window(cross_report)["report_landing_application"]["counts"].values()))
        for row in cross_report:
            row.landing_path = "/report.html"
            for event in row.events:
                event.update(path="/report.html", request_kind="membership")
        self.assertTrue(all(n is None for n in window(cross_report)["report_landing_application"]["counts"].values()))

    def test_large_chart_audit_counts_stream_tokens_instead_of_buffering_the_index(self):
        fixture = {"report_count": 2, "item_count": 3, "updated_at_bjt": "2026-12-07",
                   "reports": [{"report_id": REPORT, "charts": [{"id": "a"}, {}]}, {"charts": [{"id": "b"}]}]}
        class Chunks(io.BytesIO):
            def read(self, count=-1):
                assert 0 <= count <= 65536
                return super().read(count)
        result = coverage.chart_coverage(Chunks(json.dumps(fixture).encode()), {REPORT})
        self.assertEqual((result["reports_matching_catalog"], result["reports_missing_report_id"],
                          result["measured_images"], result["images_with_id"]), (1, 1, 3, 2))


if __name__ == "__main__":
    unittest.main()
