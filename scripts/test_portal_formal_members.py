#!/usr/bin/env python3
"""Synthetic fixtures only. No account or storage configuration is required."""
from datetime import timedelta
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import portal_formal_members as m

STOP = m.instant("2026-12-26T00:00:00+08:00")
EMAIL = "person@example.org"
HOT_ID = "hot:0123456789abcdef"
NONE = dict(access_mode="none", status="inactive", active=False, download_limit=0)


def full(**kwargs):
    return dict(dict(access_mode="all", status="active", active=True, lifetime=True, download_limit=0), **kwargs)


def change(when, email=EMAIL, previous=None, new=None):
    grant = dict(new or full(), updated_at=when.isoformat())
    return dict(type="user_access_update", email=email, previous=previous or NONE, next=grant,
                updated_at=when.isoformat(), updated_by="private-operator")


def account(created, uid="secret-user", email=EMAIL, **kwargs):
    return dict(dict(id=uid, email=email, role="user", created_at=created.isoformat(),
                     disabled=False, effective_access=full()), **kwargs)


def snapshot(*users):
    return dict(schema="portal-growth-current-users-v1", complete=True, user_count=len(users),
                users=list(users), generated_at=(STOP + timedelta(hours=3)).isoformat())


def event(row, **extra):
    return dict(dict(type="account_auth", action="register", status="success", session_id="secret-session",
                     user=dict(id=row["uid"], role="user", email=row["email"]),
                     ts=(row["created"] + timedelta(seconds=3)).isoformat(),
                     landing_path="/ko/reports/0123456789abcdef01234567.html", placement="report_detail",
                     referrer_host="chatgpt.com"), **extra)


class FakeR2:
    def __init__(self):
        self.objects = {}
        self.requests = []
        self.reads = []

    def list_objects_v2(self, **params):
        self.requests.append(params)
        lower = params.get("ContinuationToken") or params.get("StartAfter", "")
        keys = sorted(k for k in self.objects if k.startswith(params["Prefix"]) and k > lower)
        return {"Contents": [{"Key": k} for k in keys[:1]], "IsTruncated": len(keys) > 1,
                "NextContinuationToken": keys[0] if keys else ""}

    def get_object(self, Bucket, Key):
        self.reads.append(Key)
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, **kwargs):
        self.metadata = kwargs
        self.objects[kwargs["Key"]] = kwargs["Body"]


class FormalTest(unittest.TestCase):
    def test_upgrades_expired_renewals_closures_and_dedup(self):
        start = STOP - 28 * m.DAY
        limited = change(start, new=full(download_limit=3))
        scope = change(start + m.DAY, previous=limited["next"], new=full(access_mode="filters"))
        first = change(start + 2*m.DAY, previous=scope["next"])
        close = change(start + 3*m.DAY, previous=first["next"], new=NONE)
        restore = change(start + 4*m.DAY, previous=close["next"])
        old = change(start - 40*m.DAY, "expired@example.org",
                     new=full(lifetime=False, current_period_end=(start - m.DAY).isoformat()))
        renewal = change(start, old["email"], previous=dict(old["next"], active=False))
        rows = [limited, scope, first, first, close, restore, old, renewal, change(STOP)]
        grants, changes = m.first_grants(reversed(rows), start, STOP)
        self.assertEqual(grants[EMAIL], start + 2*m.DAY)
        self.assertEqual(grants[old["email"]], start - 40*m.DAY)
        self.assertEqual(changes, {"first": 1, "limited_or_other": 2, "close": 1, "renewal_or_update": 2})

    def test_prior_full_evidence_history_gap_and_invalid_access(self):
        before = (STOP - 50*m.DAY).isoformat()
        for previous in [full(active=False, updated_at=before), dict(NONE, updated_at=before)]:
            grants, changes = m.first_grants([change(STOP - m.DAY, previous=previous)], STOP - 28*m.DAY, STOP)
            self.assertEqual(grants, {})
            self.assertNotIn("first", changes)
        for new in [full(source="vid2ppt_trial"), full(duration_value="trial_3d"), full(download_limit=None),
                    full(lifetime=False, current_period_end=before), full(status="inactive")]:
            self.assertFalse(m.formal(new, STOP))

    def test_mature_cohorts_exclude_pending_and_current_state_is_separate(self):
        begin = STOP - 63*m.DAY
        older = account(begin, "older", "older@example.org")
        prior = account(begin + 28*m.DAY, "prior", "prior@example.org")
        recent = account(STOP - 8*m.DAY, effective_access=NONE)
        pending = account(STOP - m.DAY, "pending", "pending@example.org")
        admin = account(STOP - m.DAY, "root", "admin@example.org", role="super")
        rows = [change(begin + 7*m.DAY, older["email"]), change(STOP - 10*m.DAY, prior["email"]),
                change(STOP - 5*m.DAY), change(STOP - m.DAY, new=NONE), change(STOP - m.DAY, admin["email"])]
        out = m.report(snapshot(older, prior, recent, pending, admin), rows, lambda r: [event(r)], "example.org", set(), STOP)
        self.assertEqual(out["registrations_pending_7d"], 1)
        self.assertEqual(out["registrations_28d"], 2)
        self.assertEqual([group["rate"] for group in out["mature_28d"]], [0, 0.5])
        self.assertEqual(out["registered_and_granted_63d"]["n"], 3)
        self.assertEqual(out["first_grants_28d"]["n"], 2)
        self.assertEqual(out["prior_registrants_granted_28d"]["n"], 1)
        self.assertEqual(out["new_registrants_granted_28d"]["n"], 1)
        self.assertEqual(out["new_still_active_28d"]["n"], 0)
        self.assertEqual(out["first_unlinked_28d"], 1)
        self.assertEqual(len(out["daily"]), 63)
        self.assertEqual(out["first_grants_28d"]["hot_touches"], {"unknown": 2})
        self.assertEqual(out["first_grants_28d"]["first_touch_sources"], {"unknown": 2})
        for value in (EMAIL, "secret-", "private-operator", "admin@example.org", "chatgpt.com"):
            self.assertNotIn(value, json.dumps(out))

    def test_registration_requires_authentication_explicit_session_and_no_conflict(self):
        row = dict(created=STOP - m.DAY, grant=STOP, uid="target", email=EMAIL)
        good = event(row)
        for change_set in [dict(session_id=""), dict(status="error"), dict(action="login"), dict(user=None),
                           dict(user={"id": "other", "role": "user"}), dict(verified_bot=True),
                           dict(ts=STOP.isoformat()), dict(ts=(STOP - 2*m.DAY).isoformat())]:
            self.assertEqual(m.attribution(row, [event(row, **change_set)], "")["match"], "unknown")
        for other in [event(row, session_id="second"), event(row, user={"id": "other"}),
                      event(row, referrer_host="bing.com"), event(row, user=dict(good["user"], email="bad@example.org"))]:
            self.assertEqual(m.attribution(row, [good, other], "")["match"], "conflict")
        self.assertEqual(m.attribution(row, [good, good], "")["match"], "matched")

    def test_source_landing_and_guide_allowlists(self):
        row = dict(created=STOP - m.DAY, grant=STOP, uid="target", email=EMAIL)
        new = event(row, first_touch_source="bing", first_touch_landing="institution",
                    hot_touch="guide_link", hot_touch_id=HOT_ID)
        attr = m.attribution(row, [new], "example.org")
        self.assertEqual(attr["first_touch_sources"], "bing")
        self.assertEqual(attr["registration_sources"], "chatgpt")
        self.assertEqual(attr["landing_pages"], "report")
        self.assertEqual(attr["hot_touches"], "guide_link")
        for n, ids, expected in [(1, {HOT_ID}, {}), (2, set(), {}), (2, {HOT_ID}, {HOT_ID: 2})]:
            self.assertEqual(m.distribution([dict(attr=attr)]*n, ids)["public_guide_counts_min_2"], expected)
        private = event(row, first_touch_source=EMAIL, first_touch_landing=EMAIL,
                        hot_touch="guide_link", hot_touch_id=EMAIL, placement=EMAIL, referrer_host=EMAIL)
        self.assertNotIn(EMAIL, str(m.attribution(row, [private], "example.org")))
        for host, expected in [("cn.bing.com", "bing"), ("chatgpt.com.bad", "referral"), ("example.org", "self"),
                               ("direct", "direct"), ("", "unknown"), ("www.google.com", "google")]:
            self.assertEqual(m.source({"referrer_host": host}, "example.org"), expected)

    def test_channels_and_landing_groups_match_entry_categories(self):
        row = dict(created=STOP - m.DAY, grant=STOP, uid="target", email=EMAIL)
        for host, proof, provider in [("direct", "chatgpt/tag_only", "chatgpt"),
                                      ("chat.openai.com", "chatgpt/both", "chatgpt"),
                                      ("example.org", "chatgpt/tag_self", "chatgpt"),
                                      ("bing.com", "conflict/conflict", "unknown")]:
            value = m.attribution(row, [event(row, referrer_host=host, utm_source="chatgpt.com",
                                              landing_path="/cn/")], "example.org")
            self.assertEqual((value["entry_signals"], value["registration_sources"]), (proof, provider))
            self.assertEqual((value["registration_languages"], value["landing_pages"]), ("cn", "cn_catalog"))
            self.assertEqual(m.distribution([dict(attr=value)], set())["entry_signals"], {proof: 1})
        self.assertEqual(m.source(dict(utm_source="tiktok", utm_medium="social"), "example.org"), "social")
        for path, group in {"/reports/latest/": "latest", "/reports/recent/": "recent", "/doc": "detail", "/zh-Hant/reports/institutions/a/": "institution",
                            "/en/reports/topics/example/": "topic", "/reports/topics.html": "index",
                            "/blog": "blog", "/index.html": "home", "": "unknown"}.items():
            self.assertEqual(m.landing(path), group)
        for args, group in [(dict(utm_medium="cpc", utm_source="google"), "campaign"),
                            (dict(utm_source="newsletter"), "email"), (dict(utm_source="weixin"), "social"),
                            (dict(referrer_host="google.com.sg"), "google"),
                            (dict(referrer_host="gemini.google.com"), "gemini")]:
            self.assertEqual(m.source(args, "example.org"), group)

    def test_verified_http_catalog_excludes_retired_and_non_public_fields(self):
        from unittest.mock import MagicMock
        http = MagicMock()
        client = http.Session.return_value.__enter__.return_value
        api = client.get.return_value
        api.status_code = 200
        api.json.return_value = dict(item_count=3, items=[
            dict(id="1"*24, title="Public", description="secret"),
            dict(id="2"*24, title="Hidden"), dict(id="3"*24, title="Other",bank_code="JEF")],
            retired_report_ids=["2"*24])
        with patch.dict("sys.modules", {"requests": http, "requests.adapters": MagicMock(),
                                        "urllib3.util.retry": MagicMock()}):
            reports = m.public_reports("example.org")
            self.assertEqual(set(reports), {"1"*24})
            self.assertNotIn("secret", str(reports))
            api.status_code = 403
            with self.assertRaises(ValueError):
                m.public_reports("example.org")
            api.status_code = 200
            api.json.return_value["item_count"] = 4
            with self.assertRaises(ValueError):
                m.public_reports("example.org")

    def test_report_entry_and_secondary_view(self):
        created = STOP - 2*m.DAY
        rid = "0123456789abcdef01234567"
        path = "/ko/reports/" + rid + ".html"
        def lookup(row):
            if row["created"] == created:
                return [event(row, visitor_id="secret-visitor", path=path, landing_path=path+"?secret-query",
                              utm_source="chatgpt.com", client_ts=created.isoformat(),
                              session_started_at=(created-timedelta(minutes=2)).isoformat())]
            return [dict(session_id="secret-session", visitor_id="secret-visitor", type="page_view",
                         page="seo-report", source="catalog", report_id=rid, path=path,
                         utm_source="chatgpt.com", referrer_host="example.org",
                         landing_path=path, ts=(created-timedelta(minutes=2)).isoformat())]
        for catalog in ({}, {rid: dict(title="Public")}):
            data = m.report(snapshot(account(created)), [change(STOP-m.DAY)], lookup, "example.org", set(), STOP, catalog)
            self.assertNotIn("secret-", json.dumps(data))
            entries = data["report_entries_63d"]
            if not catalog:
                self.assertNotIn(rid, json.dumps(data))
                self.assertEqual(entries["missing"], {"unresolved": 1})
                continue
            item, = entries["items"]
            self.assertEqual(item["proof"], {"both": 1})
            self.assertEqual(item["arrival"], {"tag_self": 1})
            self.assertEqual(item["arrival_tag"], {"domain_tag": 1})
            self.assertEqual(item["signup_tag"], {"domain_tag": 1})
            self.assertEqual(item["view"], {"confirmed": 1})
            self.assertEqual(item["at"], {"same_report": 1})
            self.assertEqual(item["locale"], {"ko": 1})
        self.assertEqual(m.report_key("/yue"+path[3:]), (rid, "yue"))
        for bad in ("/zz"+path[3:], path.upper(), "/doc.html?id="+rid):
            self.assertIsNone(m.report_key(bad))
        for host, answer in (("direct", "tag_only"), ("chatgpt.com.evil", "conflict"), ("x.chat.openai.com", "both")):
            self.assertEqual(m.channel_proof(dict(referrer_host=host, utm_source="chatgpt")), answer)
        self.assertEqual(m.channel_proof(dict(utm_source="https://bad.chatgpt.com")), "unconfirmed")

    def test_blog_index_conflicts_tags_and_unknown_are_separate(self):
        rows = []
        path = "/blog/20260825-1234567890abcdef.html"
        for i, links in enumerate([["/blog/"],[path+"?secret=1"],["/blog/other"],[path,"/blog/"]]):
            row = dict(created=STOP-m.DAY, grant=STOP, uid=str(i), email=EMAIL,active=True)
            row["attr"] = m.attribution(row, [event(row, landing_path=url, session_id="s"+str(i)) for url in links], "")
            rows.append(row)
        with patch("portal_public_readings.public_article",return_value=dict(path=path,title="Public")) as verify:
            groups = m.article_entries(rows, {}, "example.org", get=lambda _: None)
            self.assertEqual(verify.call_count,1)
            self.assertEqual(verify.call_args.args[0], path)
            self.assertEqual({r["status"]:r["n"] for r in groups},dict(index=1, article=1,unknown=2))
            self.assertNotIn("secret",json.dumps(groups))
            self.assertNotIn("/blog/other",json.dumps(groups))

    def test_age_never_conflates_date_types_or_manufactures_precision(self):
        from portal_entry_evidence import age_band, title_day
        self.assertEqual(title_day(dict(title="主题跟踪-260201",original="Survey-20260201.pdf")), "2026-02-01")
        self.assertEqual(title_day(dict(title="主题跟踪-260201",original="Survey-20260202")), "")
        self.assertEqual(title_day(dict(title="主题跟踪-260231")), "")
        for offset, expected in ((-1,"later"),(0,"0-14"),(14,"0-14"),(15,"15-90"),(90,"15-90"),
                                 (91,"91-180"),(180,"91-180"),(181,"181+")):
            self.assertEqual(age_band(STOP.date(),str((STOP-m.DAY*offset).date())), expected)
        self.assertEqual(age_band(STOP.date(),None), "unknown")

    def test_report_entry_conflicts(self):
        row = dict(created=STOP-m.DAY, grant=STOP, uid="target", email=EMAIL)
        row["attr"] = m.attribution(row, [event(row), event(row, landing_path="/reports/"+"1"*24+".html")], "")
        self.assertEqual(m.entry_summary([row], {}, None, m.instant)["missing"], {"conflict":1})
        row["attr"] = m.attribution(row, [event(row)], "")
        self.assertEqual(m.entry_summary([row,dict(row,uid="other")], {}, None, m.instant)["missing"], {"conflict":2})

    def test_incomplete_duplicate_and_ambiguous_accounts(self):
        user = account(STOP)
        for bad in [dict(snapshot(user), complete=False), snapshot(user, user),
                    snapshot(dict(user, effective_access=full(source="error")))]:
            with self.assertRaises(ValueError):
                m.accounts(bad)
        users = m.accounts(snapshot(user, dict(user, id="duplicate")))
        self.assertEqual([row["email"] for row in users], [None, None])

    def test_private_workflow_end_to_end_and_no_output_on_failure(self):
        r2 = FakeR2()
        created = STOP - 3*m.DAY
        user = account(created)
        row = dict(created=created, grant=STOP - m.DAY, uid=user["id"], email=EMAIL)
        evt = event(row, first_touch_source="bing", hot_touch="guide_link", hot_touch_id=HOT_ID)
        key = f"{m.ROOTS[1]}{created.date()}/{m.stamp(m.instant(evt['ts']))}-test.json"
        r2.objects[key] = json.dumps(evt).encode()
        r2.objects[m.AUDIT + "private"] = json.dumps(change(row["grant"])).encode()
        r2.objects[m.GUIDES] = json.dumps(dict(items=[dict(id=HOT_ID)])).encode()
        out = io.StringIO()
        with (patch.dict(m.os.environ, {"PORTAL_SITE_URL": "https://example.org"}),
              patch.object(m, "client_from_env", return_value=(r2, "private")),
              patch.object(m.sys, "argv", ["program", "snapshot"]),
              patch.object(m.Path, "read_bytes", return_value=json.dumps(snapshot(user)).encode()),
              patch.object(m.logging, "disable"), patch.object(m, "public_reports", return_value={"0"*24: {"title":"Public"}}),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(out)):
            self.assertEqual(m.main(), 0)
            archive = json.loads(r2.objects[m.OUT + "2026-12-25.json"])
            group = archive["new_still_active_28d"]
            self.assertEqual(group["first_touch_sources"], {"bing": 1})
            self.assertEqual(group["registration_sources"], {"chatgpt": 1})
            self.assertEqual(group["hot_touch_coverage"], 1)
            self.assertNotIn(HOT_ID, str(archive))
            with patch.object(r2, "get_object", side_effect=RuntimeError(EMAIL)):
                self.assertEqual(m.main(), 1)
        self.assertNotIn(EMAIL, out.getvalue())
        self.assertNotRegex(out.getvalue(), r"[0-9]")

    def test_registration_inside_packet_recovered_from_intact_mirror(self):
        r2 = FakeR2()
        store = m.PrivateArchive(r2, "private")
        row = dict(created=STOP, grant=STOP + m.DAY, uid="target", email=EMAIL)
        when = STOP + timedelta(seconds=3)
        suffix = f"{when.date()}/{m.stamp(when)}-batch-abc.json"
        events = [event(row, id="a", type="page_view"), event(row, id="b")]
        r2.objects[m.ROOTS[0] + suffix] = b'{"schema":"portal-analytics-batch-v1","events":[{}]}'
        r2.objects[m.ROOTS[1] + suffix] = json.dumps({"schema":"portal-analytics-batch-v1","events":events}).encode()
        self.assertEqual(store.events(row), events)

    def test_bounded_queries_both_roots_midnight_pagination_and_readback(self):
        r2 = FakeR2()
        store = m.PrivateArchive(r2, "private")
        row = dict(created=STOP - timedelta(seconds=2), grant=STOP + m.DAY, uid="target", email=EMAIL)
        for n in [-4, 0, 1, 3, 78]:
            ts = row["created"] + timedelta(seconds=n)
            suffix = f"{ts.date()}/{m.stamp(ts)}-test.json"
            data = json.dumps(event(row, ts=ts.isoformat())).encode()
            if n != 3:
                r2.objects[m.ROOTS[0]+suffix] = data if n != 0 else b"broken"
            r2.objects[m.ROOTS[1]+suffix] = data
        self.assertEqual(len(store.events(row)), 3)
        self.assertEqual(len(r2.reads), 4)
        for request in r2.requests:
            self.assertRegex(request["Prefix"], r"T\d\d-\d\d-$")
            self.assertTrue(request.get("StartAfter") or request.get("ContinuationToken"))
        self.assertTrue(any("ContinuationToken" in req for req in r2.requests))
        with self.assertRaises(ValueError):
            store.save({"through": "2026-12-25"})
        store.save({"through": "2026-12-25", "privacy": dict(raw_events=False, private_paths=False, account_identifiers=False)})
        self.assertEqual(r2.metadata["Key"], m.OUT + "2026-12-25.json")
        self.assertEqual(r2.metadata["CacheControl"], "private, no-store")


if __name__ == "__main__":
    unittest.main()
