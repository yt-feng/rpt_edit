#!/usr/bin/env python3

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import summarize_portal_growth_range as growth


def event(
    event_id: str,
    day: str,
    session: str,
    visitor: str,
    *,
    event_type: str = "page_view",
    path: str = "/",
    report_id: str = "",
    referrer_host: str = "",
    query: str = "",
    action: str = "",
    status: str = "",
    returning: bool = True,
    **extra: object,
) -> dict[str, object]:
    row: dict[str, object] = {
        "id": event_id,
        "ts": f"{day}T09:00:00+08:00",
        "date": day,
        "type": event_type,
        "session_id": session,
        "session_started_at": f"{day}T09:00:00+08:00",
        "visitor_id": visitor,
        "is_returning": returning,
        "landing_path": path,
        "path": path,
        "report_id": report_id,
        "referrer_host": referrer_host,
        "query": query,
        "action": action,
        "status": status,
        "bot_hint": "likely_human",
        "device_type": "desktop",
    }
    row.update(extra)
    return row


def post_event(identifier: str, session: str, kind: str, second: int | None, *, state: str = "guest", **extra: object) -> dict[str, object]:
    event_type = "download_success" if kind == "download" else ("report_open" if kind == "post_download_related_open" else "account_auth")
    action = extra.pop("download_action", "password_download") if kind == "download" else kind
    return event(identifier, "2026-10-25", session, "private-visitor-for-post-download",
                 event_type=event_type, action=action, status="success", placement="post_download",
                 client_ts=f"2026-10-25T09:00:{second:02d}+08:00" if second is not None else None,
                 access_state=state, **extra)


class EntrySignalTests(unittest.TestCase):
    def test_exact_tags_cross_checks_and_social_totals(self):
        day = "2026-01-01"
        rows = []
        for index, (tag, ref, medium) in enumerate([
            ("ChatGPT.COM", "direct", ""), ("chatgpt", "chat.openai.com", ""),
            ("chatgpt.com", "example.org", ""), ("", "chatgpt.com", ""),
            ("chatgpt", "claude.ai", ""), ("", "gemini.google.com", ""),
            ("perplexity.ai", "", ""), ("", "chatgpt.com.attacker.invalid", ""),
            ("private-chatgpt", "", ""), ("chatgpt.com", "", "paid"),
            ("substack", "", "social"), ("twitter", "", "social"),
        ]):
            for j in range(2):
                key = str(10 * index + j)
                rows.append(event(key, day, key, key, path="/cn/", referrer_host=ref, utm_source=tag,
                                  utm_medium=medium, utm_campaign="buffer" if medium else "private-campaign"))
        report = growth.build_growth_review(rows, day, day, site_host="example.org")
        period, = report["discovery_outcomes"]
        def values(channel, group):
            return {r["label"]: r["sessions"] for r in period["rows"]
                    if r["channel"] == channel and r["dimension"] == group}
        self.assertEqual(values("ai_referral", "provider"), {
            "chatgpt": 8, "conflict": 2, "gemini": 2, "perplexity": 2})
        self.assertEqual(values("ai_referral", "provider_signal"), {
            "chatgpt/tag_only": 2, "chatgpt/both": 2, "chatgpt/tag_self": 2,
            "chatgpt/referrer": 2, "conflict/conflict": 2, "gemini/referrer": 2, "perplexity/tag_only": 2})
        self.assertEqual(values("ai_referral", "provider_family"), {"chatgpt/cn_catalog": 8})
        self.assertEqual(values("ai_referral", "provider_language")["chatgpt/cn"], 8)
        self.assertEqual(values("ai_referral", "tagged_ai"), {"all": 10, "chatgpt": 6, "perplexity": 2})
        self.assertEqual(values("buffer_social", "provider"), {"twitter": 2, "substack": 2})
        self.assertNotIn("private-", json.dumps(period))
        self.assertIn("chatgpt/both", growth.markdown_summary(report))
        growth.validate_aggregate_review(report)

    def test_tagged_denominator_survives_suppression_without_naming_generic_or_disputed_tags(self):
        day = "2026-01-01"
        rows = []
        for j, (source, referrer, medium) in enumerate([
                ("chatgpt.com", "", ""), ("chatgpt", "chatgpt.com", ""), ("ai", "chatgpt.com", ""),
                ("chatgpt", "claude.ai", ""), ("", "chatgpt.com", ""), ("chatgpt", "", "email"),
                ("chatgpt", "", "cpc"), ("private-chatgpt", "chatgpt.com", "")]):
            rows.append(event(str(j), day, str(j), str(j), utm_source=source, referrer_host=referrer, utm_medium=medium))
        period, = growth.build_growth_review(rows, day, day)["discovery_outcomes"]
        def counts(d):
            return {r["label"]: r["sessions"] for r in period["rows"]
                    if r["channel"] == "ai_referral" and r["dimension"] == d}
        self.assertEqual(counts("total"), {"all":5})
        self.assertEqual(counts("provider"), {"chatgpt":4})
        self.assertEqual(counts("tagged_ai"), {"all":4, "chatgpt":2})
        self.assertEqual(counts("provider_signal"), {"chatgpt/referrer":2})

    def test_first_and_return_do_not_sum_overlapping_proof_types(self):
        day = "2026-01-01"
        rows = []
        for i in range(2):
            for j, (target, second) in enumerate([
                    ("first/chatgpt/tag_only", 0), ("return/chatgpt/referrer", 2),
                    ("return/chatgpt/both", 4), ("return/chatgpt/conflict", 1), ("", 3)]):
                rows.append(event(f"{i}-{j}", day, str(i), str(i), event_type="page_view" if target else "account_auth",
                                  target="entry-v1/"+target if target else "", action="" if target else "register",
                                  status="success", referrer_host="bing.com", client_ts=f"{day}T09:00:0{second}+08:00"))
        report = growth.build_growth_review(rows, day, day)
        period, = report["discovery_outcomes"]
        def signals(dim):
            return {r["label"]:(r["sessions"],r["later_registration"])for r in period["rows"] if r["dimension"] == dim}
        self.assertEqual(signals("navigation_phase"), {"first/chatgpt":(2,2), "return/chatgpt":(2,2)})
        self.assertEqual(signals("navigation"), {"first/chatgpt/tag_only":(2,2), "return/chatgpt/referrer":(2,2),
                                                 "return/chatgpt/both":(2,0)})
        self.assertNotIn("chatgpt/conflict", growth.markdown_summary(report))
        growth.validate_aggregate_review(report)

    def test_return_click_keeps_primary_channel_and_requires_strict_order(self):
        day = "2026-01-01"
        rows = []
        for i in range(2):
            for j, (kind, target, second) in enumerate([
                ("page_view", "", 0), ("page_view", "entry-v1/return/chatgpt/referrer", 2),
                ("page_view", "entry-v1/return/chatgpt/referrer", 4),
                ("page_view", "entry-v1/return/private-data/tag_only", 4),
                ("account_auth", "", 1 + 2*i),
            ]):
                rows.append(event(f"{i}-{j}", day, str(i), str(i), event_type=kind, target=target,
                                  referrer_host="bing.com", action="register" if kind == "account_auth" else "",
                                  status="success", client_ts=f"{day}T09:00:0{second}+08:00"))
        report = growth.build_growth_review(rows, day, day)
        period, = report["discovery_outcomes"]
        nav, = [row for row in period["rows"] if row["dimension"] == "navigation"]
        self.assertEqual((nav["sessions"], nav["label"], nav["later_registration"]), (2, "return/chatgpt/referrer", 1))
        self.assertNotIn("private-data", json.dumps(period))
        self.assertIn("return/chatgpt/referrer", growth.markdown_summary(report))
        total, = [row for row in period["rows"] if row["dimension"] == "total"]
        self.assertEqual((total["channel"], total["registration_sessions"]), ("organic_search", 2))
        self.assertEqual(growth.page_family("/en/reports/abc.html"), "public_report")


class IntakeResultsTests(unittest.TestCase):
    first = date(2026, 1, 1)
    last = date(2026, 1, 7)
    rid = 'a' * 24
    other = 'b' * 24

    def make(self, key, rid=None, day='2026-01-01', channel='chatgpt.com', ready=None, reverse=False):
        rid = rid or self.rid
        base = '/reports/' + rid + '.html'
        session = growth.Session(key, 'hidden', date.fromisoformat(day), base, referrer_host=channel)
        def add(kind, action, stamp, target, **attrs):
            session.events.append(event(str(len(session.events)), day, key, 'hidden',
                                        event_type=kind, path=base, report_id=target, action=action,
                                        status='success', client_ts=day+'T09:00:0'+str(stamp)+'+08:00', **attrs))
        add('page_view', '', 0, rid)
        if ready:
            add('report_open', 'detail_load_ready', 2, ready)
            add('account_auth', 'register', 1 if reverse else 3, '')
        return session

    def get(self, sessions, dates, threshold=2):
        rows, = growth.intake_results(sessions, set(), self.first, self.last, dates, threshold)
        return rows, {(r['scope'], r['bucket']):r for r in rows['rows'] if r['channel']=='combined'}

    def test_provider_subsets_follow_same_reports_and_preserve_original_totals(self):
        sessions = [self.make('external-1', ready=self.rid), self.make('external-2'),
                    self.make('tag1', self.other, day='2026-01-04', channel='', ready=self.other),
                    self.make('tag2', self.other, day='2026-01-07', channel='', ready=self.rid),
                    self.make('contradiction', channel='perplexity.ai'), self.make('paid', channel=''),
                    self.make('search', channel='google.com'), self.make('other', channel='perplexity.ai'),
                    self.make('later', 'c'*24, day='2026-01-07')]
        for item in sessions[2:6]:
            item.utm_source = 'ChatGPT.com'
        sessions[5].utm_medium = 'cpc'
        result, groups = self.get(sessions, {self.rid:self.first, self.other:self.first, 'c'*24:self.last})
        self.assertEqual(groups['cohort','7']['sessions'], 7)
        self.assertEqual(groups['landing','all']['sessions'], 8)
        self.assertEqual({r['channel'] for r in result['rows']}, {'combined','ai_referral'})
        subset = {r['evidence']:r for r in result['provider_rows']
                  if r['scope']=='cohort' and r['bucket']=='7'}
        self.assertEqual(set(subset), {'all','external','tagged'})
        self.assertEqual({r['provider'] for r in result['provider_rows']}, {'chatgpt'})
        week = subset['all']
        self.assertEqual((week['sessions'],week['records_reached'],week['registered']), (4,2,3))
        self.assertEqual((week['ready_same_record'],week['ready_then_registration']), (2,2))
        self.assertEqual(week['first_two_days']['sessions'],2)
        self.assertEqual(subset['external']['sessions'],2)
        self.assertEqual(subset['tagged']['registered'],2)
        self.assertNotIn('first_two_days', subset['tagged'])
        self.assertNotIn('external-1', json.dumps(result))
        self.assertNotIn(self.rid, json.dumps(result))

    def test_provider_subsets_hide_small_sibling_and_exclude_top_within_provider(self):
        sessions = [self.make(str(i), ready=self.rid) if i<4 else self.make(str(i),self.other)
                    for i in range(6)]
        sessions[-1].utm_source = 'chatgpt'
        sessions[-1].referrer_host = ''
        dates = {self.rid:self.first, self.other:self.first}
        result, _ = self.get(sessions, dates, 2)
        self.assertEqual({r['evidence'] for r in result['provider_rows']}, {'all'})
        row, = [r for r in result['provider_rows'] if r['scope']=='cohort' and r['bucket']=='7']
        self.assertEqual(row['excluding_largest']['sessions'],2)
        self.assertEqual(row['excluding_largest']['registered'],0)
        self.assertEqual(self.get(sessions, dates, 7)[0]['provider_rows'],[])

    def test_full_intake_includes_unvisited_records_and_clips_immature_dates(self):
        dates = {self.rid:self.first, self.other:self.first, 'c'*24:self.last}
        sessions = [self.make(str(k),ready=self.rid) for k in range(3)]
        sessions += [self.make('next',day='2026-01-03'), self.make('late','c'*24,day='2026-01-07'),
                     self.make('direct',channel='')]
        out, groups = self.get(sessions, dates)
        self.assertEqual(out['first_seen'], 3)
        self.assertEqual(out['complete_intakes'], {'2':2,'7':2})
        self.assertEqual(groups['landing','all']['sessions'], 5)
        self.assertEqual(groups['cohort','2']['sessions'], 3)
        seven = groups['cohort','7']
        self.assertEqual(seven['sessions'], 4)
        self.assertEqual(seven['records_reached'], 1)
        self.assertEqual(seven['records_with_outcome'], 1)
        self.assertEqual(seven['largest_record_sessions'], 4)
        self.assertNotIn(self.rid, json.dumps(out))
        self.assertNotIn('hidden', json.dumps(out))

    def test_order_same_document_and_window_are_required(self):
        rows = [self.make('same',ready=self.rid), self.make('second',ready=self.other),
                self.make('before',ready=self.rid,reverse=True), self.make('later',ready=self.rid)]
        rows[-1].events[-1]['date']='2026-01-03'
        rows[-1].events[-1]['ts']=rows[-1].events[-1]['client_ts']='2026-01-03T10:00:00+08:00'
        _, groups = self.get(rows, {self.rid:self.first})
        self.assertEqual(groups['cohort','2']['registered'], 3)
        self.assertEqual(groups['cohort','2']['ready_same_record'], 3)
        self.assertEqual(groups['cohort','2']['ready_then_registration'], 1)
        self.assertEqual(groups['cohort','7']['ready_then_registration'], 2)
        self.assertEqual(groups['landing','all']['registered'], 4)

    def test_first_two_days_follow_the_week_population_and_its_own_cutoff(self):
        end = date(2026, 1, 14)
        late, unseen = 'c'*24, 'd'*24
        dates = {self.rid: date(2026,1,2), self.other: date(2026,1,8),
                 late: date(2026,1,9), unseen: date(2026,1,3)}
        rows = [self.make('one',day='2026-01-02',ready=self.rid),
                self.make('two',day='2026-01-03',ready=self.rid),
                self.make('repeat',day='2026-01-04'),
                self.make('later',self.other,day='2026-01-14'),
                self.make('outside',self.other,day='2026-01-15'),
                self.make('new-1',late,day='2026-01-09'),
                self.make('new-2',late,day='2026-01-09')]
        later_event = rows[1].events[-1]
        later_event['date']='2026-01-04'
        later_event['ts']=later_event['client_ts']='2026-01-04T00:00:01+08:00'
        data, = growth.intake_results(rows,set(),self.first,end,dates,2,closed_week=True)
        self.assertFalse(any(x['scope']=='week_start' for x in data['rows']))
        by_day = {x['bucket']:x for x in data['rows'] if x['scope']=='cohort' and x['channel']=='combined'}
        self.assertEqual(data['complete_intakes']['7'],3)
        week = by_day['7']
        self.assertEqual((week['records_reached'],week['sessions'],week['registered']),(2,4,2))
        early = week['first_two_days']
        self.assertEqual((early['records_reached'],early['sessions'],early['ready_same_record']),(1,2,2))
        self.assertEqual((early['registered'],early['ready_then_registration']),(1,1))
        self.assertEqual(by_day['2']['ready_same_record'],0)
        self.assertNotIn('first_two_days',by_day['2'])
        self.assertNotIn(self.rid,json.dumps(data))
        self.assertNotIn('hidden',json.dumps(data))

    def test_aligned_summary_respects_both_sample_floors_and_repeat_visits(self):
        dates = {self.rid:self.first, self.other:self.first}
        def group(n,m,threshold=2):
            rows=[self.make(str(i))for i in range(n)]
            rows += [self.make('day3-'+str(i), self.other, day='2026-01-03')for i in range(m)]
            return self.get(rows,dates,threshold)[1]['cohort','7']
        for n,m,floor in [(0,3,2),(1,3,2),(3,1,2),(2,4,3),(4,2,3)]:
            self.assertNotIn('first_two_days',group(n,m,floor))
        self.assertEqual(group(2,0)['first_two_days']['records_reached'],1)
        self.assertEqual(group(3,3,3)['first_two_days']['sessions'],3)

    def test_aligned_summary_preserves_channel_and_concentration(self):
        rows = [self.make('a'+str(i),ready=self.rid) for i in range(3)]
        rows += [self.make('b'+str(i), self.other, channel='bing.example') for i in range(2)]
        data, groups = self.get(rows,{self.rid:self.first,self.other:self.first})
        early=groups['cohort','7']['first_two_days']
        self.assertEqual(early['largest_record_sessions'],3)
        self.assertEqual(early['excluding_largest']['sessions'],2)
        self.assertEqual(early['excluding_largest']['registered'],0)
        sources={r['channel']:r['first_two_days']['records_reached'] for r in data['rows']
                 if (r['scope'],r['bucket'])==('cohort','7')}
        self.assertEqual(sources,{'combined':2,'ai_referral':1,'organic_search':1})

    def test_no_guessing_on_missing_dates_and_low_counts(self):
        dates = {self.other:self.last}
        rows = [self.make('x'), self.make('y',self.other)]
        _, groups = self.get(rows, dates)
        self.assertEqual(groups['age','unverified']['sessions'], 2)
        self.assertNotIn(('cohort','2'),groups)
        self.assertEqual(self.get(rows, dates, 3)[0]['rows'], [])
        self.assertEqual(growth.intake_results(rows,set(),self.first,self.last,None,2),[])

    def test_uses_only_unambiguous_dates_in_public_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'catalog.json'
            sample = dict(id=self.rid, first_seen_at_bjt='2026-01-01 09:38:01 +0800')
            rows = [sample, dict(sample,id=self.other), dict(sample,id='c'*24,bank_code='JEF'),
                    dict(id='d'*24, published_at='2026-01-02'), dict(sample,id='e'*24),dict(sample,id='e'*24)]
            path.write_text(json.dumps(dict(items=rows,retired_report_ids=[self.other])))
            self.assertEqual(growth.catalog_first_days(path), {self.rid:self.first})
            path.write_text(json.dumps(dict(items=rows,item_count=30)))
            with self.assertRaises(ValueError):
                growth.catalog_first_days(path)

    def test_summary_retains_separate_windows_and_never_commingles_identifier(self):
        rows = [event(str(i), '2026-01-01', str(i), 'v', path='/reports/'+self.rid+'.html',
                      referrer_host='chatgpt.com') for i in range(3)]
        result = growth.build_growth_review(rows,'2026-01-01','2026-01-14',first_days={self.rid:self.first})
        self.assertEqual([w['first_seen']for w in result['intake_outcomes']], [1,0])
        self.assertIn('新入库首 7 天', growth.markdown_summary(result))
        self.assertNotIn(self.rid,json.dumps(result['intake_outcomes']))
        week, = result['complete_intake_week']
        self.assertEqual(week['observation_dates'], {
            '7':['2026-01-02','2026-01-08'], '2':['2026-01-07','2026-01-13']})
        self.assertEqual(week['complete_intakes'], {'2':0, '7':0})

    def test_full_week_uses_complete_intake_dates_with_follow_through(self):
        start, end = self.first, date(2026,1,14)
        dates = {format(i,'024x'):date(2026,1,i) for i in range(1,15)}
        sessions = [self.make(str(i), rid=format(i,'024x'), day=f'2026-01-{i+6:02d}') for i in range(1,9)]
        data, = growth.intake_results(sessions,set(),start,end,dates,2,closed_week=True)
        self.assertEqual(data['complete_intakes'], {'2':7, '7':7})
        row, = [r for r in data['rows'] if (r['channel'],r['scope'],r['bucket'])==('combined','cohort','7')]
        self.assertEqual((row['records_reached'],row['sessions']), (7,7))

    def test_weekly_readout_distinguishes_first_reach_from_returning_sessions(self):
        rows = [event(str(i), f'2026-01-{day:02d}', str(i), 'v'+str(i),
                      path='/reports/'+rid+'.html',referrer_host='chatgpt.com')
                for i, (day,rid) in enumerate([(2,self.rid),(3,self.rid),(4,self.rid),(8,self.other)])]
        result = growth.build_growth_review(rows,'2026-01-01','2026-01-14',
                                             first_days={self.rid:date(2026,1,2),self.other:date(2026,1,3)})
        text = growth.markdown_summary(result)
        self.assertIn('1 / 2（50.0%）',text)
        self.assertIn('另有 1 份在第 3 至 7 天首次获得来访',text)
        self.assertIn('| chatgpt | 外部来源 | 7 |',text)
        self.assertIn('| chatgpt | 合计 | 7 |',text)
        self.assertNotIn('hidden',text)
        self.assertNotIn(self.rid,json.dumps(result['complete_intake_week']))
        for group in result['complete_intake_week'][0]['rows']:
            group.pop('first_two_days',None)
        self.assertIn('同批的头两天缺少可单列的汇总',growth.markdown_summary(result))

    def test_inline_receipts_match_only_the_landing_and_never_leak_a_record(self):
        rows = [self.make(str(n)) for n in range(5)]
        for i, sess in enumerate(rows):
            sess.events.append(event('r', '2026-01-01', str(i) if i != 4 else '', 'v',
                                     event_type='membership_request', action='submitted', status='success',
                                     placement='report_landing', measurement_version='membership-v1',
                                     path=sess.landing_path if i != 1 else '/reports/'+self.other+'.html',
                                     request_kind='membership' if i != 3 else 'access',
                                     report_id=self.other if i == 2 else ''))
        out, groups = self.get(rows, {self.rid:self.first})
        row = groups['landing','all']
        self.assertEqual((row['membership_accepted'], row['membership_same_record']), (3,1))
        self.assertNotIn(self.rid, json.dumps(out))

    def test_outside_largest_suppresses_ties_and_small_remainders(self):
        rows = [self.make(str(i),self.rid if i<3 else self.other, ready=self.other) for i in range(6)]
        def rest(n):
            _, grouped = self.get(rows[:n], {self.rid:self.first,self.other:self.first})
            return grouped['cohort','2']['excluding_largest']
        self.assertEqual(rest(4), {})
        self.assertEqual(rest(6), {})
        self.assertEqual(rest(5)['sessions'],2)
        self.assertEqual(rest(5)['ready_same_record'],2)

    def test_choice_trial_tracks_real_visits_without_reclassifying_legacy_entries(self):
        def setup(i, arm="choice", ready=None, channel="chatgpt.com", returning=False, day="2026-01-01"):
            visitor = "00000000-0000-4000-8000-" + format(i, "012x")
            row = self.make(str(i), day=day, ready=ready or self.rid, channel=channel)
            for e in row.events:
                e["visitor_id"] = visitor
            for action in [arm + "_render", "original_visible", "original_visible", "original_click"]:
                second = 1 if action.endswith("_render") else 2
                row.events.append(event(action, day, str(i), visitor, event_type="journey_interaction",
                    action=action, status="guest", path=row.landing_path, placement="report_choice",
                    measurement_version="journey-v1", is_returning=returning,
                    client_ts=f"{day}T09:00:0{second}+08:00"))
            return row
        rows = [setup(1), setup(1), setup(2,ready=self.other), setup(3,channel="www.google.com"),
                setup(4,returning=True), setup(5,day="2026-01-08"), setup(6,channel="example.invalid"),
                setup(7), setup(7,arm="current"), setup(12,"current"), setup(13,"current")]
        rows[1].events.reverse()
        rows[2].events += [dict(rows[2].events[1], visitor_id="another"),
                           dict(rows[2].events[1], report_id=self.rid, session_id="unrelated")]
        for i, action in enumerate(["submitted", "deduplicated"]):
            e = rows[i+1].events[0]
            rows[i+1].events.append(dict(e, type="membership_request", request_kind="membership",
                placement="report_landing", measurement_version="membership-v1", action=action, status="success",
                client_ts="2026-01-01T09:00:05+08:00"))
        self.assertEqual(growth.reader_entry_results(rows,set(),self.first,self.last,2), [])
        result = growth.reader_entry_results(rows,set(),self.first,self.last,2, choice=True)
        self.assertNotIn(self.rid,json.dumps(result))
        self.assertNotIn("00000000-",json.dumps(result))
        table = {(r["scope"],r["arm"]):r for r in result}
        self.assertEqual(len(table),4)
        combined = table["discovery","choice"]
        self.assertEqual((combined["rendered"],combined["detail_click"],combined["original_visible"]), (3,3,3))
        self.assertEqual(combined["ready_same_record"],2)
        chat = table["chatgpt","choice"]
        self.assertEqual((chat["rendered"],chat["ready_then_registration"],chat["registered"]),(2,1,2))
        self.assertEqual((chat["new_application"],chat["registered_or_applied"]),(0,2))
        self.assertEqual(table["chatgpt","current"]["rendered"],2)
        self.assertEqual(growth.reader_entry_results(rows,set(),self.first,self.last,4,choice=True),[])

    def test_same_record_windows_control_for_mix_and_separate_requests_from_registration(self):
        sessions = []
        for i in range(24):
            first = i < 12
            rid = self.rid if i < 6 or i in (12,13) else self.other if i < 18 else "c"*24
            row = self.make(str(i), rid, "2026-01-01" if first else "2026-01-08",
                            ready=rid if i%2 else "d"*24, reverse=(i==1))
            row.events[0].update(device_type="mobile",is_returning=False,first_seen_at=row.events[0]["client_ts"])
            if i in (0,2):
                row.events = [row.events[0],dict(row.events[0],type="membership_request", placement="report_landing",
                    request_kind="membership",measurement_version="membership-v1",action="submitted" if i==0 else "deduplicated")]
            sessions.append(row)
        # The most visited record is shared. Another edition appears only after the change.
        before,after = growth.report_decisions(sessions,set(),self.first,date(2026,1,14),{self.rid:self.first},2)
        for group in (before,after):
            self.assertNotIn(self.rid,json.dumps(group))
            self.assertNotIn("hidden",json.dumps(group))
            self.assertEqual(group["segments"]["all"]["sessions"],12)
            self.assertEqual(group["segments"]["mobile"]["sessions"],12)
            self.assertEqual(group["segments"]["first"]["sessions"],12)
            self.assertEqual(group["segments"]["all"]["ready_same_record"],6)
            self.assertEqual(group["segments"]["all"]["records"],2 if group is before else 3)
            self.assertEqual(group["segments"]["matched"]["records"],2)
            self.assertEqual(group["segments"]["matched"]["paired_rate"],0.5)
        a=before["segments"]["all"]
        self.assertEqual((a["ready_then_registration"],a["new_application"],a["registered_or_applied"]),(5,1,11))
        self.assertEqual((a["new_application_only"],a["inline_accepted"]),(1,2))
        self.assertEqual(before["segments"]["outside_peak"]["sessions"],6)
        self.assertEqual(after["segments"]["outside_peak"]["sessions"],8)
        self.assertEqual(after["segments"]["matched"]["sessions"],6)
        self.assertNotIn("matched_outside_peak",after["segments"])
        self.assertEqual(len(before["days"]),1)
        self.assertEqual(growth.report_decisions(sessions,set(),self.first,self.last,{},25)[0]["segments"],{})

    def test_visitor_comparison_counts_first_mount_and_strictly_ordered_same_record(self):
        def trial(i, arm='shortcut', after=True, other=False):
            v = '00000000-0000-4000-8000-' + format(i, '012x')
            session = self.make(str(i), ready=self.other if other else self.rid)
            for e in session.events:
                e['visitor_id'] = v
            def signal(action, second):
                return event(action, '2026-01-01', str(i), v, event_type='journey_interaction',
                             path=session.landing_path, status='guest', placement='report_entry',
                             measurement_version='journey-v1', action=action,
                             client_ts=f'2026-01-01T09:00:0{second}+08:00')
            session.events += [signal(arm+'_render', 1 if after else 5),signal(arm+'_click', 2)]
            return session
        sessions = [trial(1),trial(1),trial(2,other=True),trial(3,after=False),trial(8,'standard'),trial(9,'standard')]
        def result():
            return {row['arm']:row for row in growth.reader_entry_results(sessions,set(),self.first,self.last,2)}
        rows = result()
        self.assertEqual((rows['shortcut']['rendered'], rows['standard']['rendered']), (3,2))
        self.assertEqual((rows['shortcut']['detail_click'], rows['shortcut']['ready_same_record']), (2,1))
        self.assertEqual((rows['shortcut']['registered'], rows['shortcut']['ready_then_registration']), (2,1))
        self.assertNotIn(self.rid,json.dumps(rows))
        self.assertNotIn('00000000-0000-',json.dumps(rows))
        sessions.append(trial(9,'shortcut'))
        self.assertNotIn('standard',result())


class GrowthReviewTest(unittest.TestCase):
    def test_comparison_click_requires_matching_page_later_in_session(self):
        day, path, rid = "2026-01-01", "/sample/", "a" * 24
        def row(uid, sec, **other):
            return event(uid, day, "s", "v", page="research_comparison", landing_path=path,
                         source="reading_01_zh", client_ts=day+f"T09:00:{sec:02d}Z", **other)
        entry = row("entry", 0, path=path)
        click = row("click", 2, path=path, event_type="report_text_view", action="compare_record", report_id=rid)
        view = row("view", 3, path="/reports/" + rid + ".html")
        code, m = growth.comparison_reading([entry, view, click, click], path)
        self.assertEqual(code, "reading_01_zh")
        self.assertTrue(m["compare_record_view"])
        for wrong in [dict(view, session_id="other"), dict(view, client_ts=click["client_ts"]),
                      dict(view, path="/reports/" + "b"*24 + ".html")]:
            _, m = growth.comparison_reading([entry, click, wrong], path)
            self.assertTrue(m["compare_record"])
            self.assertFalse(m["compare_record_view"])
        self.assertIsNone(growth.comparison_reading([dict(entry, source="uncontrolled")], path))
        rows = [dict(x, session_id=f"s{i}", id=x["id"]+str(i), referrer_host="bing.example")
                for x in (entry, click, view) for i in range(2)]
        report = growth.build_growth_review(rows, day, day)
        item, = [r for r in report["discovery_outcomes"][0]["rows"] if r["dimension"] == "comparison"]
        self.assertEqual((item["sessions"], item["compare_record_view"]), (2, 2))
        self.assertNotIn(rid, json.dumps(item))
        growth.validate_aggregate_review(report)

    def test_explicit_applications_are_deduplicated_and_bound_to_the_entry_page(self):
        path = "/reports/" + "a" * 24 + ".html"
        def request(i, action, **other):
            fields = dict(event_type="membership_request", request_kind="membership", status="success",
                          placement="report_landing", path=path, measurement_version="membership-v1")
            fields.update(other)
            return event(str(i), "2026-01-01", "s", "v", action=action, **fields)
        rows = [request(1, "cta_impression", status="guest"), request(2, "cta_click", status="guest"),
                request(3, "form_start"), request(4, "submitted"), request(5, "deduplicated"),
                request(6, "submitted", request_kind="access", placement="research_result")]
        first = growth.discovery_decisions(rows, path)
        for flag in ("membership_accepted", "inline_cta_impression", "inline_cta_click", "inline_accepted",
                     "inline_without_registration", "access_accepted", "membership_without_registration"):
            self.assertTrue(first[flag], flag)
        self.assertFalse(growth.discovery_decisions(rows, path.replace("a", "b"))["inline_measured"])
        bad = [request(7, "submitted", measurement_version="unknown"), request(8, "submitted", status="error")]
        self.assertFalse(growth.discovery_decisions(bad, path)["membership_accepted"])
        rows.append(request(9, "register", event_type="account_auth"))
        result = growth.discovery_decisions(rows, path)
        self.assertTrue(result["registration_or_membership"])
        self.assertFalse(result["inline_without_registration"])
        self.assertFalse(result["membership_without_registration"])
        report = growth.build_growth_review(rows, "2026-01-01", "2026-01-01")
        actions = report["journey_diagnostics"]["client_actions"]
        self.assertTrue(any(x["placement"] == "report_landing" and x["action"] == "cta_click" for x in actions))
        self.assertTrue(any(x["placement"] == "research_result" for x in actions))
        growth.validate_aggregate_review(report)

    def test_discovery_decisions_require_increasing_client_times_and_one_session(self):
        def action(kind, name, status, second, identity="s"):
            return event(name, "2026-01-01", identity, "same-visitor", event_type=kind,
                         action=name, status=status, client_ts=f"2026-01-01T09:00:{second:02d}+08:00")
        ready = action("report_open", "detail_load_ready", "success", 1)
        start = action("account_auth", "form_start", "register", 2)
        done = action("account_auth", "register", "success", 3)
        downloaded = action("download_success", "download", "success", 4)
        forward = growth.discovery_decisions([downloaded, done, start, ready], "/")
        self.assertTrue(forward["ready_start_registration"])
        self.assertTrue(forward["registration_before_download"])
        self.assertFalse(forward["download_before_registration"])
        for altered in [dict(start, client_ts=ready["client_ts"]), dict(start, client_ts=None),
                        dict(start, session_id=""), dict(start, client_ts=downloaded["client_ts"])]:
            self.assertFalse(growth.discovery_decisions([ready, altered, done], "/")["ready_start_registration"])
        with self.assertRaises(ValueError):
            growth.discovery_decisions([ready, dict(done, session_id="other")], "/")
        self.assertFalse(growth.discovery_decisions([dict(ready, session_id="")], "/")["explicit_session"])

    def test_discovery_groups_are_independent_and_clip_cross_period_success(self):
        a, b, last = "2026-01-07", "2026-01-08", "2026-01-14"
        path = "/reports/" + "a" * 24 + ".html"
        def row(uid, session, day=a, **fields):
            return event(uid, day, session, "private-browser", path=path + "?secret=value",
                         referrer_host="chatgpt.com", **fields)
        rows = [row(str(i), f"private-{i}") for i in range(5)]
        good = dict(event_type="account_auth", action="register", status="success", placement="report_detail")
        rows += [
            row("start", "private-0", event_type="account_auth", action="form_start", status="register"),
            row("form", "private-0", event_type="account_auth", action="form_submit", status="register"),
            row("ready", "private-0", event_type="report_open", action="detail_load_ready", status="success"),
            row("ok", "private-0", **good), row("retry", "private-0", **good),
            row("err", "private-0", event_type="account_auth", action="register", status="error"),
            row("get", "private-1", event_type="download_success"),
            row("cross", "private-1", b, session_started_at=a+"T23:59:15+08:00", **good),
            row("bot", "private-bot", bot_hint="likely_bot", **good),
            row("after", "after", b, **good), row("after2", "after2", b),
        ]
        review = growth.build_growth_review(rows, "2026-01-01", last)
        early, late = review["discovery_outcomes"]
        self.assertEqual((early["end"], late["start"]), (a, b))
        doc = next(r for r in early["rows"] if r["dimension"] == "public_document")
        self.assertEqual((doc["label"], doc["sessions"], doc["registration_sessions"]), (path, 5, 1))
        for field in ("registration_from_detail", "registration_error", "ready_with_registration",
                      "start_with_registration", "submit_with_registration", "download_success"):
            self.assertEqual(doc[field], 1)
        self.assertEqual(doc["download_with_registration"], 0)
        self.assertEqual(doc["registration_or_membership"], 1)
        self.assertEqual(doc["ready_start_registration"], 0)
        self.assertEqual(next(row["sessions"] for row in early["rows"]
                              if row["dimension"] == "provider_family"), 5)
        self.assertFalse(any(r["dimension"] == "provider_family" for r in late["rows"]))
        self.assertFalse(any(r["dimension"] == "public_document" for r in late["rows"]))
        self.assertEqual(next(r["sessions"] for r in late["rows"] if r["dimension"] == "total"), 2)
        self.assertNotIn("private-", json.dumps(review["discovery_outcomes"]))
        self.assertNotIn("secret", json.dumps(review["discovery_outcomes"]))
        growth.validate_aggregate_review(review)

    def test_discovery_language_and_unknown_values_remain_controlled(self):
        day = "2026-01-01"
        rows = [event(str(i), day, str(i), str(i), path="/zh-Hant/blog/test",
                      referrer_host=host, device_type="private-text", query="private-query")
                for i, host in enumerate(["", "", "bing.example", "bing.example", "chatgpt.com"])]
        review = growth.build_growth_review(rows, day, day)
        period, = review["discovery_outcomes"]
        self.assertEqual({(r["channel"], r["sessions"]) for r in period["rows"] if r["dimension"] == "language"},
                         {("other", 2), ("organic_search", 2)})
        self.assertNotIn("private-", json.dumps(period))
        self.assertNotIn("ai_referral", json.dumps(period))
        self.assertIn("zh-Hant", growth.markdown_summary(review))
        self.assertFalse(growth.build_growth_review(rows, day, day, min_count=3)["discovery_outcomes"][0]["rows"])

    def test_reading_lists_require_specific_pages_clicks_and_ids(self):
        day = "2026-12-25"
        latest, recent = "/reports/latest/", "/reports/recent/"
        def make(session, path=latest, **fields):
            return event(str(len(rows)), day, "private-" + session, "private-visitor", path=path, **fields)
        rows = []
        for path in [latest, recent]:
            for suffix in ("one", "two"):
                rows.append(make(path + suffix, path, referrer_host="google.com"))
        for action in ("latest_report_open", "latest_report_open", "latest_archive_open"):
            rows.append(make(latest + "one", event_type="report_open", source="catalog", report_id="a"*24, action=action))
        rows.append(make(latest + "one", event_type="account_auth", action="register", status="success"))
        rows.append(make(latest + "two", "/other", event_type="report_open", source="catalog",
                         report_id="b"*24, action="latest_archive_open"))
        rows.append(make(latest + "two", event_type="report_open", source="catalog",
                         report_id="bad", action="latest_report_open"))
        rows.append(make("no-view", event_type="report_open", source="catalog",
                         report_id="c"*24, action="latest_report_open"))
        rows.append(make(recent + "one", recent, event_type="report_open", source="hot",
                         report_id="hot:"+"a"*16, action="recent_guide_open"))
        review = growth.build_growth_review(rows, day, day)
        new, manual = review["reading_list_sessions"]
        self.assertEqual((new["landing_sessions"], new["organic_search_sessions"]), (2, 2))
        self.assertEqual((new["primary_click_sessions"], new["archive_click_sessions"],
                          new["both_click_sessions"], new["registration_sessions"]), (1, 1, 1, 1))
        self.assertEqual(manual["primary_click_sessions"], 1)
        self.assertIsNone(manual["archive_click_sessions"])
        self.assertIsNone(manual["both_click_sessions"])
        self.assertNotIn("private-", json.dumps(review["reading_list_sessions"]))
        self.assertIn("研报导读入口", growth.markdown_summary(review))
        self.assertEqual(growth.build_growth_review(rows[:1], day, day)["reading_list_sessions"], [])
        self.assertIsNone(growth.build_growth_review(rows[:2], day, day)["reading_list_sessions"][0]["primary_click_sessions"])

    def post_diagnostics(self, rows: list[dict[str, object]]) -> dict[str, object]:
        return growth.build_growth_review(rows, "2026-10-25", "2026-10-25")["post_download_diagnostics"]

    def test_post_download_historical_absence_and_render_only_are_not_zero_exposure(self) -> None:
        rows = [post_event("historical-download", "historical-session", "download", 1)]
        diagnostic = self.post_diagnostics(rows)
        self.assertEqual(diagnostic["coverage"], "unavailable")
        self.assertIsNone(diagnostic["first_observed_date"])
        self.assertIsNone(diagnostic["ordered_signup_stages"][0]["sessions"])
        for stage in diagnostic["ordered_signup_stages"][1:]:
            self.assertIsNone(stage["sessions"])
            self.assertIsNone(stage["rate_from_previous_observed_stage"])
        rows.append(post_event("rendered", "historical-session", "post_download_shown", 2))
        diagnostic = self.post_diagnostics(rows)
        self.assertEqual(diagnostic["coverage"], "partial_observations")
        self.assertIsNone(diagnostic["ordered_signup_stages"][1]["sessions"])

    def test_post_download_sequence_uses_client_order_and_authoritative_registration(self) -> None:
        rows = [post_event(f"private-event-{index}", "private-explicit-session", kind, index,
                           ts=f"2026-10-25T10:00:{10-index:02d}+08:00", report_id="" if kind == "register" else "private-report")
                for index, kind in enumerate(("download", "post_download_viewed", "post_download_signup_click", "register"), 1)]
        rows += [dict(rows[1]), post_event("ui-marker", "private-explicit-session", "post_download_registered", 5)]
        rows.append(post_event("before-rollout-download", "no-invitation-measurement", "download", 0))
        review = growth.build_growth_review(reversed(rows), "2026-10-25", "2026-10-25")
        diagnostic = review["post_download_diagnostics"]
        self.assertEqual(diagnostic["coverage"], "viewport_observations")
        self.assertEqual([row["sessions"] for row in diagnostic["ordered_signup_stages"]], [1, 1, 1, 1])
        self.assertEqual(diagnostic["ordered_signup_stages"][-1]["rate_from_previous_observed_stage"], 1.0)
        self.assertEqual(diagnostic["ordered_signup_stages"][-1]["ambiguous_timestamp_sessions"], 0)
        cohorts = {row["download_access"]: row for row in diagnostic["by_download_access"]}
        self.assertEqual(cohorts["password_download"]["ordered_signup_stages"][-1]["sessions"], 1)
        self.assertIsNone(cohorts["account_download"]["ordered_signup_stages"][-1]["sessions"])
        serialized = json.dumps(review) + growth.markdown_summary(review)
        for private in ("private-event-", "private-explicit-session", "private-visitor-for-post-download", "private-report"):
            self.assertNotIn(private, serialized)

    def test_post_download_does_not_join_sessions_or_use_server_time_as_order(self) -> None:
        rows = []
        for prefix, times in (("reversed", (4, 3, 2, 1)), ("tied", (1, 2, 2, 3))):
            rows.extend(post_event(f"{prefix}-{index}", prefix, kind, second)
                        for index, (kind, second) in enumerate(zip(("download", "post_download_viewed", "post_download_signup_click", "register"), times)))
        rows.extend(post_event(f"split-{index}", "split-download" if index == 0 else "split-registration", kind, index + 1)
                    for index, kind in enumerate(("download", "post_download_viewed", "post_download_signup_click", "register")))
        diagnostic = self.post_diagnostics(rows)
        final = diagnostic["ordered_signup_stages"][-1]
        self.assertEqual(final["sessions"], 0)
        self.assertEqual(final["ambiguous_timestamp_sessions"], 1)
        self.assertEqual(final["coverage"], "observed")
        self.assertIsNone(final["rate_from_previous_observed_stage"])
        self.assertEqual(final["rate_unavailable_reason"], "ambiguous_client_timestamps")

    def test_post_download_missing_identity_and_client_time_remain_unavailable(self) -> None:
        for session, timestamps in (("", (1, 2, 3, 4)), ("has-session", (None, None, None, None))):
            with self.subTest(session=session):
                rows = [post_event(f"missing-{index}", session, kind, second)
                        for index, (kind, second) in enumerate(zip(("download", "post_download_viewed", "post_download_signup_click", "register"), timestamps))]
                diagnostic = self.post_diagnostics(rows)
                final = diagnostic["ordered_signup_stages"][-1]
                self.assertIsNone(final["sessions"])
                self.assertEqual(final["coverage"], "insufficient_client_context")
                field = "events_without_explicit_session" if not session else "events_without_valid_client_time"
                self.assertEqual(diagnostic[field], 4)

    def test_post_download_ui_marker_wrong_placement_failed_register_and_bots_are_not_conversion(self) -> None:
        rows = [post_event(f"start-{index}", "session", kind, index + 1)
                for index, kind in enumerate(("download", "post_download_viewed", "post_download_signup_click", "post_download_registered"))]
        wrong_placement = post_event("wrong-placement", "session", "register", 5)
        wrong_placement["placement"] = "navigation"
        failed = post_event("failed", "session", "register", 6)
        failed["status"] = "error"
        bot = post_event("bot", "session", "register", 7, bot_hint="verified_bot")
        diagnostic = self.post_diagnostics(rows + [wrong_placement, failed, bot])
        self.assertIsNone(diagnostic["ordered_signup_stages"][-1]["sessions"])
        self.assertNotIn("registration_success", {row["action"] for row in diagnostic["observed_actions"]})

    def test_post_download_states_and_download_access_are_explicit_controlled_cohorts(self) -> None:
        rows = []
        for session, state, access in (("guest-session", "guest", "password_download"),
                                       ("unknown-session", "private-account-state", "private-download-action")):
            rows.extend(post_event(f"{session}-{index}", session, kind, index + 1, state=state,
                                   download_action=access, path="/report.html?password=private-password")
                        for index, kind in enumerate(("download", "post_download_viewed", "post_download_signup_click", "register")))
        for session, access in (("member-session", "account_download"), ("combined-session", "account_or_password_download")):
            rows.extend(post_event(f"{session}-{index}", session, kind, index + 1, state="signed_in", download_action=access)
                        for index, kind in enumerate(("download", "post_download_viewed", "post_download_related_open")))
        review = growth.build_growth_review(rows, "2026-10-25", "2026-10-25")
        diagnostic = review["post_download_diagnostics"]
        state_paths = {(row["access_state"], row["outcome"]): row for row in diagnostic["state_paths"]}
        self.assertEqual(state_paths[("guest", "registration")]["sessions"], 1)
        self.assertEqual(state_paths[("unknown", "registration")]["sessions"], 1)
        self.assertEqual(state_paths[("signed_in", "continuation")]["sessions"], 2)
        cohorts = {row["download_access"]: row for row in diagnostic["by_download_access"]}
        self.assertEqual(cohorts["unknown"]["ordered_signup_stages"][-1]["sessions"], 1)
        self.assertEqual(cohorts["account_or_password_download"]["ordered_signup_stages"][0]["sessions"], 1)
        serialized = json.dumps(diagnostic) + growth.markdown_summary(review)
        for private in ("private-account-state", "private-download-action", "private-password"):
            self.assertNotIn(private, serialized)

    def test_post_download_actions_and_placement_survive_journey_allowlists(self) -> None:
        rows = [post_event(f"controlled-{index}", "session", action, index + 1)
                for index, action in enumerate(sorted(growth.POST_DOWNLOAD_ACTIONS))]
        review = growth.build_growth_review(rows, "2026-10-25", "2026-10-25")
        actions = review["journey_diagnostics"]["client_actions"]
        self.assertEqual({row["action"] for row in actions}, growth.POST_DOWNLOAD_ACTIONS)
        self.assertEqual({row["placement"] for row in actions}, {"post_download"})

    def test_legacy_json_rendering_does_not_invent_download_intersections(self) -> None:
        # Captured from the pre-diagnostics builder at 9e46db30, with an attempt
        # and a success in different sessions. The old JSON has totals only.
        legacy = json.loads(Path(__file__).with_name("fixtures").joinpath("portal_growth_review_legacy.json").read_text())
        self.assertNotIn("download_diagnostics", legacy)
        self.assertEqual(legacy["totals"]["download_attempt_sessions"], 1)
        self.assertEqual(legacy["totals"]["download_success_sessions"], 1)
        rendered = growth.markdown_summary(legacy)
        self.assertIn("尝试下载会话：1；同会话观测到成功：未观测（不可视作 0）；错误：未观测（不可视作 0）；准备中：未观测（不可视作 0）", rendered)
        legacy["download_diagnostics"] = None
        del legacy["totals"]["download_attempt_sessions"]
        self.assertIn("尝试下载会话：未观测（不可视作 0）", growth.markdown_summary(legacy))

        current = growth.build_growth_review([
            event("attempt", "2026-10-01", "a", "v", event_type="download_attempt"),
            event("success", "2026-10-01", "b", "w", event_type="download_success"),
        ], "2026-10-01", "2026-10-01")
        self.assertIn("尝试下载会话：1；同会话观测到成功：0；错误：0；准备中：0", growth.markdown_summary(current))

    def test_intentional_engagement_excludes_passive_exposures_and_empty_searches(self) -> None:
        rows = [
            event("auto-page", "2026-10-01", "auto", "auto-v"),
            event("auto-exposure", "2026-10-01", "auto", "auto-v", event_type="report_chat_interaction", action="entry_impression"),
            event("empty-search", "2026-10-01", "empty", "empty-v", event_type="search", query="   "),
            event("query", "2026-10-01", "query", "query-v", event_type="search", query="private research query"),
            event("click", "2026-10-01", "click", "click-v", event_type="report_chat_interaction", action="entry_click"),
            event("form-auto", "2026-10-01", "form", "form-v", event_type="membership_request", action="form_impression"),
            event("form-open", "2026-10-01", "form", "form-v", event_type="membership_request", action="form_open"),
            event("form-start", "2026-10-01", "form-start", "form-start-v", event_type="membership_request", action="form_start"),
            event("failed-login", "2026-10-01", "failed", "failed-v", event_type="account_auth", action="login", status="error"),
            event("login", "2026-10-01", "login", "login-v", event_type="account_auth", action="login", status="success"),
            event("reward-exposure", "2026-10-01", "reward-auto", "reward-auto-v", event_type="reward_checkin", action="impression"),
            event("reward-action", "2026-10-01", "reward", "reward-v", event_type="reward_checkin", action="daily", status="success"),
            event("unknown-action", "2026-10-01", "unknown", "unknown-v", event_type="report_chat_interaction", action="private-action"),
        ]
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-01")
        self.assertEqual(review["totals"]["intentional_engaged_sessions"], 5)
        self.assertEqual(review["totals"]["engaged_sessions"], 6, "the legacy definition remains separate")
        self.assertEqual(review["daily"][0]["intentional_engaged_sessions"], 5)
        self.assertEqual(review["acquisition_channels"][0]["intentional_engagement_rate"], round(5 / 11, 4))
        serialized = json.dumps(review) + growth.markdown_summary(review)
        self.assertNotIn("private research query", serialized)
        self.assertIn("AI 入口自动曝光", growth.markdown_summary(review))

    def test_daily_concentration_marks_observed_peaks_without_exclusion(self) -> None:
        rows = [event(f"{day}-{index}", day, f"{day}-s-{index}", f"{day}-v-{index}")
                for day, count in (("2026-10-01", 1), ("2026-10-02", 6), ("2026-10-03", 3))
                for index in range(count)]
        rows.append(event("excluded-bot", "2026-10-01", "bot", "bot-v", bot_hint="verified_bot"))
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-03")
        concentration = review["daily_session_concentration"]
        self.assertEqual(concentration["total_sessions"], 10)
        self.assertEqual(concentration["top_day"], {"date": "2026-10-02", "sessions": 6, "share_of_all_sessions": 0.6})
        self.assertEqual([row["date"] for row in concentration["top_two_days"]], ["2026-10-02", "2026-10-03"])
        self.assertEqual(concentration["top_two_sessions"], 9)
        self.assertEqual(concentration["top_two_share"], 0.9)
        self.assertEqual(concentration["automatically_excluded_dates"], [])
        self.assertEqual(review["totals"]["sessions"], 10)
        empty = growth.build_growth_review([], "2026-10-01", "2026-10-03")
        self.assertIsNone(empty["daily_session_concentration"]["top_day"])
        self.assertIsNone(empty["daily_session_concentration"]["top_two_share"])
        self.assertIn("未观测", growth.markdown_summary(empty))

    def test_membership_journey_preserves_controlled_placements_and_states(self) -> None:
        rows = [
            event(f"event-{index}", "2026-10-11", f"session-{index}", f"visitor-{index}",
                  event_type="membership_request", action="form_open", request_kind="membership",
                  measurement_version="membership-v1", placement=placement, status=status)
            for index, (placement, status) in enumerate((
                ("account", "guest"), ("membership", "signed_in"), ("access", "pending"),
                ("support", "abandoned"), ("privacy", "guest"), ("refund", "guest"),
                ("deep_link", "guest"), ("private-placement", "private-status"),
            ))
        ]
        review = growth.build_growth_review(rows, "2026-10-11", "2026-10-11")
        actions = review["journey_diagnostics"]["client_actions"]
        pairs = {(row["placement"], row["status"]) for row in actions}
        self.assertEqual(pairs, {
            ("account", "guest"), ("membership", "signed_in"), ("access", "pending"),
            ("support", "abandoned"), ("privacy", "guest"), ("refund", "guest"),
            ("deep_link", "guest"), ("other", "other"),
        })
        serialized = json.dumps(review) + growth.markdown_summary(review)
        self.assertNotIn("private-placement", serialized)
        self.assertNotIn("private-status", serialized)

    def test_historical_membership_measurement_is_unavailable_not_zero(self) -> None:
        rows = [
            event("page", "2026-10-01", "session", "visitor"),
            event("support", "2026-10-01", "session", "visitor", event_type="membership_request",
                  action="submitted", request_kind="support"),
            event("missing-kind", "2026-10-01", "session", "visitor", event_type="membership_request",
                  action="submitted"),
        ]
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-01")
        self.assertIsNone(review["totals"]["membership_application_sessions"])
        self.assertIsNone(review["totals"]["access_application_sessions"])
        steps = {row["step"]: row for row in review["funnel"]}
        self.assertIsNone(steps["membership_application_sessions"]["rate_from_landing"])
        diagnostic = review["membership_request_diagnostics"]
        self.assertEqual(diagnostic["coverage"], "legacy_observations_only")
        stages = {row["action"]: row for row in diagnostic["stages"]}
        self.assertIsNone(stages["form_impression"]["sessions"])
        self.assertIsNone(stages["form_impression"]["rate_from_observed_version_sessions"])
        self.assertEqual(stages["submitted"]["sessions"], 1)
        self.assertIn("未观测（不可视作 0）", growth.markdown_summary(review))

    def test_membership_versioned_stages_kind_deduplication_and_privacy(self) -> None:
        rows = []
        for session, kind, action in (
            ("member-session", "membership", "form_impression"),
            ("member-session", "membership", "form_open"),
            ("member-session", "membership", "form_start"),
            ("member-session", "membership", "form_submit"),
            ("member-session", "membership", "submitted"),
            ("member-session", "membership", "deduplicated"),
            ("member-session", "access", "submitted"),
            ("access-session", "access", "submitted"),
            ("support-session", "support", "submitted"),
            ("privacy-session", "privacy", "form_open"),
            ("bot-session", "membership", "submitted"),
        ):
            rows.append(event(f"{session}-{kind}-{action}", "2026-10-11", session, "private-visitor",
                              event_type="membership_request", action=action, request_kind=kind,
                              measurement_version="membership-v1", contact_value="private-contact",
                              requester_email="private@example.invalid", note="private-note",
                              bot_hint="verified_bot" if session == "bot-session" else "unknown"))
        rows.append(dict(rows[4]))
        rows.append(event("no-session", "2026-10-11", "", "private-fallback", event_type="membership_request",
                          action="submitted", request_kind="membership", measurement_version="membership-v1"))
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-11")
        self.assertEqual(review["totals"]["membership_application_sessions"], 1)
        self.assertEqual(review["totals"]["access_application_sessions"], 2)
        self.assertEqual(review["totals"]["membership_or_access_application_sessions"], 2)
        diagnostics = review["membership_request_diagnostics"]
        self.assertEqual(diagnostics["first_versioned_observed_date"], "2026-10-11")
        self.assertEqual(diagnostics["observed_version_sessions"], 4)
        steps = {row["step"]: row for row in review["funnel"]}
        self.assertIsNone(steps["membership_application_sessions"]["rate_from_landing"])
        kinds = {row["request_kind"]: row for row in diagnostics["by_request_kind"]}
        stages = {row["action"]: row for row in kinds["privacy"]["stages"]}
        self.assertEqual(stages["submitted"]["sessions"], 0)
        self.assertEqual(stages["submitted"]["coverage"], "instrumented_no_event")
        self.assertEqual(kinds["refund"]["coverage"], "unavailable")
        serialized = json.dumps(review) + growth.markdown_summary(review)
        for secret in ("private-contact", "private@example.invalid", "private-note", "member-session", "private-visitor", "private-fallback"):
            self.assertNotIn(secret, serialized)

    def test_download_diagnostics_keep_overlapping_outcomes_and_controlled_errors(self) -> None:
        rows = [
            event("attempt", "2026-10-01", "a", "v", event_type="download_attempt"),
            event("pending", "2026-10-01", "a", "v", event_type="download_pending"),
            event("error", "2026-10-01", "a", "v", event_type="download_error", status="403", error="private-detail"),
            event("success", "2026-10-01", "a", "v", event_type="download_success"),
            event("attempt-b", "2026-10-01", "b", "w", event_type="download_attempt"),
            event("success-c", "2026-10-01", "c", "x", event_type="download_success"),
            event("error-c", "2026-10-01", "c", "x", event_type="download_error", status="private-status"),
        ]
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-01")
        diagnostic = review["download_diagnostics"]
        self.assertEqual(diagnostic["attempt_sessions"], 2)
        self.assertEqual(diagnostic["attempt_and_success_sessions"], 1)
        self.assertEqual(diagnostic["attempt_and_error_sessions"], 1)
        self.assertEqual(diagnostic["attempt_and_pending_sessions"], 1)
        self.assertEqual(diagnostic["attempt_without_observed_success_sessions"], 1)
        self.assertEqual(diagnostic["success_without_observed_attempt_sessions"], 1)
        self.assertEqual(diagnostic["attempt_with_observed_success_rate"], 0.5)
        self.assertEqual(diagnostic["error_categories"], [{"category": "403", "sessions": 1}, {"category": "other", "sessions": 1}])
        self.assertEqual(review["totals"]["download_error_sessions"], 2)
        serialized = json.dumps(review) + growth.markdown_summary(review)
        self.assertNotIn("private-status", serialized)
        self.assertNotIn("private-detail", serialized)

    def test_401_is_not_automatically_an_expired_login_and_error_days_are_available(self) -> None:
        rows = [
            event("a", "2026-10-01", "a", "a", event_type="download_error", action="password_download", status="401", error="Password is incorrect."),
            event("b", "2026-10-01", "b", "b", event_type="download_error", action="account_download", status="401", error="Session expired"),
            event("c", "2026-10-01", "c", "c", event_type="download_error", action="private-method", status="401", error="private-detail"),
            event("d", "2026-10-01", "d", "d", event_type="account_auth", action="register", status="error", error="用户名格式不正确"),
        ]
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-01")
        self.assertEqual(review["download_diagnostics"]["error_access_and_reason"], [
            {"download_access": "account_download", "reason": "login_required_or_expired", "sessions": 1},
            {"download_access": "password_download", "reason": "report_password_mismatch", "sessions": 1},
            {"download_access": "unknown", "reason": "authentication_unspecified", "sessions": 1},
        ])
        errors = review["journey_diagnostics"]["daily_registration_error_categories"]
        self.assertEqual(errors[0]["date"], "2026-10-01")
        self.assertEqual(errors[0]["category"], "username_validation")
        self.assertNotIn("private-detail", json.dumps(review))
        self.assertNotIn("private-method", json.dumps(review))

    def test_session_segments_use_first_observation_and_preserve_unknown(self) -> None:
        rows = [
            event("first", "2026-10-01", "a", "v", returning=False, device_type="mobile",
                  first_seen_at="2026-10-01T09:00:00+08:00"),
            event("later", "2026-10-01", "a", "v", event_type="download_success", device_type="desktop",
                  ts="2026-10-01T10:00:00+08:00"),
            event("unknown", "2026-10-01", "b", "w", is_returning=None, device_type="private-device"),
            event("returning", "2026-10-01", "c", "x", device_type="tablet",
                  first_seen_at="2026-09-01T09:00:00+08:00"),
        ]
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-01", min_count=1)
        devices = {row["segment"]: row for row in review["session_segments"]["device"]}
        visitors = {row["segment"]: row for row in review["session_segments"]["visitor_status"]}
        self.assertEqual(set(devices), {"mobile", "tablet", "unknown"})
        self.assertEqual(devices["mobile"]["download_success_sessions"], 1)
        self.assertEqual(set(visitors), {"new", "returning", "unknown"})
        self.assertIsNone(visitors["new"]["membership_or_access_application_rate"])
        self.assertNotIn("private-device", json.dumps(review))
        suppressed = growth.build_growth_review(rows, "2026-10-01", "2026-10-01", min_count=2)
        self.assertEqual(suppressed["session_segments"]["device"], [])

    def test_worker_default_false_without_valid_first_seen_is_unknown(self) -> None:
        rows = [
            event("legacy", "2026-10-01", "legacy-session", "legacy-visitor", returning=False),
            event("invalid", "2026-10-01", "invalid-session", "invalid-visitor", returning=False,
                  first_seen_at="private-invalid-timestamp"),
            event("new", "2026-10-01", "new-session", "new-visitor", returning=False,
                  first_seen_at="2026-10-01T09:00:00+08:00"),
        ]
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-01", min_count=1)
        visitors = {row["segment"]: row for row in review["session_segments"]["visitor_status"]}
        self.assertEqual(visitors["unknown"]["sessions"], 2)
        self.assertEqual(visitors["new"]["sessions"], 1)
        self.assertNotIn("private-invalid-timestamp", json.dumps(review))
        self.assertIn("历史缺失回访标记", growth.markdown_summary(review))

    def test_locale_reading_guides_separate_research_entry_and_usage(self) -> None:
        day = "2026-12-25"
        rows = [
            event(str(i), day, "private-session", "private-browser", path=f"/{lang}/",
                  event_type="report_chat_interaction", action=action, context="report",
                  placement="earnings_guide_" + lang)
            for i, (lang, action) in enumerate([
                ("de", "entry_impression"), ("it", "entry_click"), ("fr", "entry_click"),
                ("fr", "entry_click"), ("private-id", "entry_click"),
            ])
        ]
        journey = growth.build_growth_review(rows, day, day)["journey_diagnostics"]
        actions = {(r["placement"], r["action"]): r for r in journey["client_actions"]}
        self.assertIn(("earnings_guide_de", "entry_impression"), actions)
        self.assertNotIn(("earnings_guide_de", "entry_click"), actions)
        self.assertEqual(actions["earnings_guide_it", "entry_click"]["events"], 1)
        self.assertEqual(actions["earnings_guide_fr", "entry_click"]["client_sessions"], 1)
        self.assertNotIn("private-id", json.dumps(journey))
        self.assertFalse(any(action in {"submit", "success"} for _, action in actions))

    def test_journey_actions_separate_server_audits_and_preserve_privacy(self) -> None:
        page = event("page", "2026-09-07", "private-session", "private-browser")
        submit = event(
            "submit", "2026-09-07", "private-session", "private-feature-hash",
            event_type="report_chat_interaction", action="submit", context="report",
            placement="research_tab", query="private question", user_agent="private ua",
        )
        rows = [
            page, submit, dict(submit),
            event("ready", "2026-09-07", "private-session", "private-feature-hash",
                  event_type="report_chat_interaction", action="export_docx_ready", context="report", chart_count=0, source_count=3),
            event("signup", "2026-09-07", "private-session", "private-browser",
                  event_type="account_auth", action="form_submit", status="register", placement="navigation"),
            event("signup-fail", "2026-09-07", "private-session", "private-browser",
                  event_type="account_auth", action="register", status="error", error="private-person 验证码错误"),
            event("audit", "2026-09-07", "", "", event_type="report_chat", action="answer",
                  status="success", ip_hash="private-server-ip", session_started_at=""),
            event("legacy", "2026-09-07", "", "private-legacy-hash",
                  event_type="report_chat_interaction", action="popular_click"),
            event("untrusted", "2026-09-07", "private-session", "private-browser",
                  event_type="reward_checkin", action="private-action", status="private-status",
                  placement="private-placement", context="private-context"),
            event("bot", "2026-09-07", "bot-session", "bot-browser",
                  event_type="report_chat_interaction", action="submit", bot_hint="verified_bot"),
            event("outside", "2026-09-06", "other-session", "other-browser",
                  event_type="reward_checkin", action="daily"),
        ]
        review = growth.build_growth_review(rows, "2026-09-07", "2026-09-07")
        journey = review["journey_diagnostics"]
        by_action = {row["action"]: row for row in journey["client_actions"]}
        self.assertEqual(by_action["submit"]["events"], 1, "primary and backup must not double count")
        self.assertEqual(by_action["submit"]["client_sessions"], 1)
        self.assertEqual(by_action["form_submit"]["status"], "register")
        self.assertEqual(by_action["form_submit"]["placement"], "navigation")
        self.assertEqual(by_action["export_docx_ready"]["numeric_metric_coverage"]["chart_count"]["zero_events"], 1)
        self.assertEqual(by_action["export_docx_ready"]["numeric_metric_coverage"]["source_count"]["positive_events"], 1)
        self.assertEqual(by_action["submit"]["numeric_metric_coverage"]["chart_count"]["missing_events"], 1)
        self.assertEqual(by_action["submit"]["numeric_metric_coverage"]["chart_count"]["zero_events"], 0)
        self.assertEqual(by_action["popular_click"]["client_sessions"], 0)
        self.assertEqual(by_action["popular_click"]["events_without_client_session"], 1)
        self.assertNotIn("entry_impression", by_action, "missing exposure must not be fabricated as zero exposure")
        self.assertEqual(journey["server_audit_actions"][0]["events"], 1)
        self.assertEqual(journey["registration_error_categories"], [{
            "category": "captcha", "events": 1, "client_sessions": 1, "events_without_client_session": 0,
        }])
        self.assertIsNone(journey["server_audit_actions"][0]["client_sessions"])
        self.assertEqual(review["data_quality"]["server_audit_events_excluded_from_sessions"], 1)
        self.assertEqual(review["totals"]["registration_sessions"], 0)
        self.assertEqual(review["totals"]["sessions"], 2, "only explicit browser session and legacy client fallback remain")
        self.assertEqual(sum(row["sessions"] for row in review["landing_page_families"]), 2)
        serialized = json.dumps(review) + growth.markdown_summary(review)
        for secret in ("private-session", "private-browser", "private-feature-hash", "private-server-ip",
                       "private question", "private ua", "private-action", "private-status",
                       "private-placement", "private-context"):
            self.assertNotIn(secret, serialized)
        self.assertNotIn("private-person", serialized)

    def test_journey_session_counts_do_not_count_feature_hashes_as_new_people(self) -> None:
        rows = [
            event("a", "2026-09-07", "same-session", "browser-id", event_type="report_chat_interaction", action="submit"),
            event("b", "2026-09-07", "same-session", "feature-hash", event_type="report_chat_interaction", action="submit"),
            event("c", "2026-09-07", "second-session", "another-hash", event_type="report_chat_interaction", action="submit"),
        ]
        journey = growth.build_growth_review(rows, "2026-09-07", "2026-09-07")["journey_diagnostics"]
        self.assertEqual(journey["client_actions"][0]["events"], 3)
        self.assertEqual(journey["client_actions"][0]["client_sessions"], 2)
        self.assertEqual(journey["daily_actions"][0]["client_sessions"], 2)
        self.assertEqual(growth.controlled_journey_value("blog_article", growth.JOURNEY_PLACEMENTS), "blog_article")

    def test_new_feature_coverage_and_errors_preserve_missing_history_and_controlled_values(self) -> None:
        rows = [
            event("course", "2026-10-25", "private-session", "private-visitor", event_type="journey_interaction",
                  measurement_version="journey-v1", placement="course_full", action="request_result", status="deduplicated",
                  result_count=0, query="private course query", directory_item_id="private-directory-id"),
            event("feedback", "2026-10-25", "private-session", "private-visitor", event_type="journey_interaction",
                  measurement_version="journey-v1", placement="feedback", action="result", status="error", error="timeout"),
            event("discussion-legacy", "2026-10-25", "private-session", "private-visitor", event_type="journey_interaction",
                  placement="report_discussion", action="load_result", status="success", result_count=0, duration_ms=0),
            event("unknown", "2026-10-25", "private-session", "private-visitor", event_type="journey_interaction",
                  measurement_version="journey-v1", placement="private-placement", action="private-action", status="error", error="private error body"),
            event("mismatched", "2026-10-25", "private-session", "private-visitor", event_type="journey_interaction",
                  measurement_version="journey-v1", placement="english_commentary", action="comment_submit", status="error", error="private email@example.net"),
        ]
        review = growth.build_growth_review(rows, "2026-10-01", "2026-10-25")
        journey = review["journey_diagnostics"]
        coverage = {row["placement"]: row for row in journey["feature_measurement_coverage"]}
        self.assertEqual(coverage["course_full"]["first_observed_date"], "2026-10-25")
        self.assertEqual(coverage["course_full"]["observed_actions"], ["request_result"])
        self.assertEqual(coverage["course_full"]["events"], 1)
        for placement in ("report_discussion", "english_commentary"):
            self.assertEqual(coverage[placement]["coverage"], "unavailable")
            self.assertIsNone(coverage[placement]["events"])
            self.assertIsNone(coverage[placement]["first_observed_date"])
        by_action = {row["action"]: row for row in journey["client_actions"]}
        self.assertEqual(by_action["request_result"]["numeric_metric_coverage"]["result_count"]["zero_events"], 1)
        self.assertEqual(by_action["load_result"]["numeric_metric_coverage"]["result_count"]["observed_events"], 0)
        self.assertIsNone(by_action["load_result"]["numeric_metric_coverage"]["duration_ms"]["mean"])
        self.assertEqual({row["category"] for row in journey["interaction_error_categories"]}, {"timeout", "other"})
        serialized = json.dumps(review) + growth.markdown_summary(review)
        for private in ("private-session", "private-visitor", "private course query", "private-directory-id", "private-placement", "private-action", "private error body", "private email@example.net"):
            self.assertNotIn(private, serialized)

    def test_form_confirmation_results_are_provider_audits_not_customer_sessions(self) -> None:
        rows = [event("page", "2026-10-25", "browser-session", "browser-visitor")]
        for index, (kind, status) in enumerate((("course", "provider_accepted"), ("course", "failed"), ("feedback", "outcome_unknown"), ("private-form", "private-status"))):
            rows.append(event(f"audit-{index}", "2026-10-25", f"server-session-{index}", f"server-visitor-{index}",
                              event_type="form_confirmation", action="provider_result", status=status,
                              measurement_version="journey-v1", request_kind=kind, recipient="private@example.net"))
        rows.append(dict(rows[1]))
        review = growth.build_growth_review(rows, "2026-10-25", "2026-10-25")
        self.assertEqual(review["totals"]["sessions"], 1)
        self.assertEqual(review["totals"]["registration_sessions"], 0)
        self.assertEqual(review["data_quality"]["server_audit_events_excluded_from_sessions"], 4)
        results = review["journey_diagnostics"]["form_confirmation_results"]
        self.assertEqual({(row["request_kind"], row["status"]) for row in results}, {
            ("course", "provider_accepted"), ("course", "failed"), ("feedback", "outcome_unknown"), ("other", "other"),
        })
        self.assertTrue(all(row["events"] == 1 and row["client_sessions"] is None for row in results))
        self.assertEqual(review["journey_diagnostics"]["client_actions"], [])
        serialized = json.dumps(review) + growth.markdown_summary(review)
        for private in ("private-form", "private-status", "private@example.net", "server-session", "server-visitor"):
            self.assertNotIn(private, serialized)
        self.assertIn("不代表已进入收件箱", serialized)

    def test_explicit_denial_errors_are_counted_without_treating_eligibility_as_a_failure(self) -> None:
        rows = [event(f"denied-{index}", "2026-10-25", "session", "visitor", event_type="journey_interaction",
                      placement=placement, action=action, status="denied", error=error)
                for index, (placement, action, error) in enumerate((
                    ("english_commentary", "read_error", "quota"),
                    ("english_commentary", "read_error", "auth"),
                    ("course_full", "access_result", ""),
                    ("course_full", "access_result", "private denial text"),
                ))]
        errors = growth.build_growth_review(rows, "2026-10-25", "2026-10-25")["journey_diagnostics"]["interaction_error_categories"]
        self.assertEqual({row["category"] for row in errors}, {"quota", "auth"})
        self.assertTrue(all(row["placement"] == "english_commentary" and row["events"] == 1 for row in errors))

    def test_loading_latency_excludes_missing_invalid_and_legacy_zero_measurements(self) -> None:
        values = [100, 300, 0, None, -1, True, "600", float("nan"), float("inf"), 1_000_001]
        rows = [event(f"load-{index}", "2026-10-25", "session", "visitor", event_type="report_open",
                      action="detail_load_ready", status="success", duration_ms=value)
                for index, value in enumerate(values)]
        rows += [event("fallback", "2026-10-25", "session", "visitor", event_type="report_open", action="detail_load_fallback", status="recovered", duration_ms=8000),
                 event("start", "2026-10-25", "session", "visitor", event_type="report_open", action="detail_load_start", status="interactive", duration_ms=0),
                 event("legacy", "2026-10-25", "session", "visitor", event_type="report_open", action="post_download_related_open", duration_ms=0)]
        journey = growth.build_growth_review(rows, "2026-10-25", "2026-10-25")["journey_diagnostics"]
        by_action = {row["action"]: row for row in journey["client_actions"]}
        latency = by_action["detail_load_ready"]["numeric_metric_coverage"]["duration_ms"]
        self.assertEqual(latency, {"observed_events": 3, "missing_events": 7, "zero_events": 1, "positive_events": 2, "mean": 133.33, "p95": 300.0, "maximum": 300.0})
        self.assertEqual(by_action["detail_load_fallback"]["status"], "recovered")
        for action in ("detail_load_start", "post_download_related_open"):
            metric = by_action[action]["numeric_metric_coverage"]["duration_ms"]
            self.assertEqual(metric["observed_events"], 0)
            self.assertEqual(metric["missing_events"], 1)
            self.assertIsNone(metric["p95"])

    def test_automatic_loading_diagnostics_do_not_inflate_report_open_or_active_engagement(self) -> None:
        rows = [event(f"loading-{index}", "2026-10-25", "loading-session", "loading-visitor", event_type="report_open", action=action)
                for index, action in enumerate(growth.REPORT_LOADING_ACTIONS)]
        rows += [event("actual-open", "2026-10-25", "open-session", "open-visitor", event_type="report_open"),
                 event("actual-read-click", "2026-10-25", "click-session", "click-visitor", event_type="journey_interaction", placement="english_commentary", action="read_click"),
                 event("automatic-list", "2026-10-25", "automatic-session", "automatic-visitor", event_type="journey_interaction", placement="course_full", action="directory_start")]
        review = growth.build_growth_review(rows, "2026-10-25", "2026-10-25")
        self.assertEqual(review["totals"]["sessions"], 4)
        self.assertEqual(review["totals"]["report_open_sessions"], 1)
        self.assertEqual(review["totals"]["intentional_engaged_sessions"], 2)
        self.assertEqual(review["totals"]["engaged_sessions"], 1)

    def test_primary_backup_and_missing_id_fallback_are_deduplicated(self) -> None:
        first = event("event-a", "2026-08-12", "session-a", "visitor-a")
        mirror = dict(first)
        fallback = event("", "2026-08-12", "session-b", "visitor-b", event_type="report_open")
        fallback_mirror = dict(fallback)
        distinct_search = dict(fallback, type="search", query="different intent")
        rows, removed = growth.deduplicate_events([first, mirror, fallback, fallback_mirror, distinct_search])
        self.assertEqual(len(rows), 3)
        self.assertEqual(removed, 2)

    def test_bjt_human_session_channels_funnel_and_privacy(self) -> None:
        page = event(
            "page",
            "2026-08-12",
            "session-secret",
            "visitor-secret",
            path="/reports/example.html",
            report_id="report-a",
            referrer_host="google.example",
            query="private query",
            user_agent="private raw user agent",
            referrer="https://google.example/private-path",
            returning=False,
        )
        page["ts"] = "2026-08-11T16:30:00Z"
        rows = [
            page,
            event("open", "2026-08-12", "session-secret", "visitor-secret", event_type="report_open", path="/reports/example.html"),
            event("attempt", "2026-08-12", "session-secret", "visitor-secret", event_type="download_attempt", path="/reports/example.html"),
            event("success", "2026-08-12", "session-secret", "visitor-secret", event_type="download_success", path="/reports/example.html"),
            event("auth", "2026-08-12", "session-secret", "visitor-secret", event_type="account_auth", path="/reports/example.html", action="register", status="success"),
            event("bot", "2026-08-12", "bot-session", "bot-visitor", bot_hint="verified_bot"),
            event("admin", "2026-08-12", "admin-session", "admin-visitor", event_type="daily_file_download"),
            event("anonymous", "2026-08-12", "", ""),
        ]
        review = growth.build_growth_review(
            rows,
            "2026-08-12",
            "2026-08-12",
            site_host="portal.example.invalid",
            min_count=2,
        )
        self.assertEqual(review["totals"]["sessions"], 1)
        self.assertEqual(review["totals"]["visitors"], 1)
        self.assertEqual(review["totals"]["organic_search_sessions"], 1)
        self.assertEqual(review["totals"]["download_success_sessions"], 1)
        self.assertEqual(review["totals"]["registration_sessions"], 1)
        self.assertEqual(review["daily"][0]["date"], "2026-08-12")
        self.assertEqual(review["data_quality"]["known_bot_events_excluded"], 1)
        self.assertEqual(review["data_quality"]["administrative_events_excluded"], 1)
        self.assertEqual(review["data_quality"]["non_bot_events_without_session_identity_excluded"], 1)
        self.assertEqual(review["top_landing_pages"], [], "small landing cohorts must be suppressed")
        serialized = json.dumps(review, ensure_ascii=False)
        for secret in (
            "session-secret",
            "visitor-secret",
            "private query",
            "private raw user agent",
            "private-path",
        ):
            self.assertNotIn(secret, serialized)

    def test_search_intents_fanout_is_deduplicated(self) -> None:
        first = event("search-a", "2026-08-12", "session-a", "visitor-a", event_type="search", query=" AI 研究 ")
        second = event("search-b", "2026-08-12", "session-a", "visitor-a", event_type="search", query="ai  研究")
        second["ts"] = "2026-08-12T09:00:42+08:00"
        third = event("search-c", "2026-08-12", "session-a", "visitor-a", event_type="search", query="ai 研究")
        third["ts"] = "2026-08-12T09:02:00+08:00"
        self.assertEqual(growth.search_intent_count([first, second, third]), 2)

    def test_controlled_search_dimensions_use_builder_aliases_and_word_boundaries(self) -> None:
        self.assertEqual(len(growth.INSTITUTION_HUBS), 12)
        self.assertEqual(len(growth.TOPIC_HUBS), 14)
        self.assertIn("Morgan Stanley · 摩根士丹利", growth.institution_demand_labels("MS AI outlook"))
        self.assertIn("Bernstein Research · 伯恩斯坦", growth.institution_demand_labels("伯恩斯坦 半导体"))
        self.assertNotIn(
            "Morgan Stanley · 摩根士丹利",
            growth.institution_demand_labels("semis outlook"),
            "the short MS code must not match inside semis",
        )
        topic_labels = growth.topic_demand_labels("Goldman Sachs real estate policy and AI")
        self.assertIn("Real Estate", topic_labels)
        self.assertIn("Policy / Geopolitics", topic_labels)
        self.assertIn("Tech / AI / Semis", topic_labels)

    def test_search_demand_is_overlapping_funnel_aggregate_without_private_text(self) -> None:
        private_query = "Goldman Sachs AI private-demand-needle"
        first = event(
            "search-source-a",
            "2026-08-12",
            "private-search-session-a",
            "private-search-visitor-a",
            event_type="search",
            query=private_query,
            source="current_catalog",
            referrer="https://search.example/private-referrer-path",
            user_agent="private-demand-user-agent",
        )
        fanout = dict(first, id="search-source-b", source="archive_catalog")
        fanout["ts"] = "2026-08-12T09:00:37+08:00"
        rows = [
            first,
            fanout,
            event("open-a", "2026-08-12", "private-search-session-a", "private-search-visitor-a", event_type="report_open"),
            event("download-a", "2026-08-12", "private-search-session-a", "private-search-visitor-a", event_type="download_success"),
            event(
                "register-a",
                "2026-08-12",
                "private-search-session-a",
                "private-search-visitor-a",
                event_type="account_auth",
                action="register",
                status="success",
            ),
            event(
                "search-second-session",
                "2026-08-12",
                "private-search-session-b",
                "private-search-visitor-b",
                event_type="search",
                query=private_query,
            ),
            event(
                "search-uncategorized",
                "2026-08-12",
                "private-search-session-c",
                "private-search-visitor-c",
                event_type="search",
                query="private-uncategorized-needle",
            ),
        ]
        review = growth.build_growth_review(rows, "2026-08-12", "2026-08-12")
        demand = review["onsite_search_demand"]
        self.assertEqual(demand["minimum_intent_count"], 2)
        self.assertEqual(demand["total_deduplicated_intents"], 3)
        self.assertEqual(demand["uncategorized_intents"], 1)
        institution = demand["institutions"][0]
        topic = demand["topics"][0]
        expected_keys = {
            "label",
            "intent_count",
            "searching_sessions",
            "report_open_sessions",
            "download_success_sessions",
            "registration_sessions",
        }
        self.assertEqual(set(institution), expected_keys)
        self.assertEqual(set(topic), expected_keys)
        self.assertEqual(institution["label"], "Goldman Sachs · 高盛")
        self.assertEqual(topic["label"], "Tech / AI / Semis")
        for row in (institution, topic):
            self.assertEqual(row["intent_count"], 2, "two fanout events in one minute are one intent")
            self.assertEqual(row["searching_sessions"], 2)
            self.assertEqual(row["report_open_sessions"], 1)
            self.assertEqual(row["download_success_sessions"], 1)
            self.assertEqual(row["registration_sessions"], 1)

        serialized = json.dumps(review, ensure_ascii=False)
        markdown = growth.markdown_summary(review)
        for private_value in (
            private_query,
            "private-uncategorized-needle",
            "private-search-session-a",
            "private-search-visitor-a",
            "private-referrer-path",
            "private-demand-user-agent",
            "current_catalog",
            "archive_catalog",
        ):
            self.assertNotIn(private_value, serialized)
            self.assertNotIn(private_value, markdown)

    def test_d1_and_d7_only_use_eligible_new_visitor_cohorts(self) -> None:
        rows = [
            event("d0", "2026-08-01", "new-d0", "new-visitor", returning=False),
            event("d1", "2026-08-02", "new-d1", "new-visitor"),
            event("d7", "2026-08-08", "new-d7", "new-visitor"),
            event("late", "2026-08-08", "late-d0", "late-visitor", returning=False),
        ]
        review = growth.build_growth_review(rows, "2026-08-01", "2026-08-08")
        retention = {row["metric"]: row for row in review["retention"]}
        self.assertEqual(retention["d1"]["eligible_new_visitors"], 1)
        self.assertEqual(retention["d1"]["retained_visitors"], 1)
        self.assertEqual(retention["d7"]["eligible_new_visitors"], 1)
        self.assertEqual(retention["d7"]["retained_visitors"], 1)

    def test_action_windows_catalog_treatment_control_washout_and_did(self) -> None:
        action = {
            "id": "action-a",
            "name": "专题动作",
            "effective_at": "2026-08-19T10:48:21+08:00",
            "pre_days": 7,
            "washout_days": 2,
            "post_days": 7,
            "institutions": ["Bernstein"],
            "landing_path_prefixes": ["/reports/institutions/bernstein/"],
            "control_page_families": ["public_report"],
            "minimum_target_sessions": 1,
        }
        rows = [
            event("pre-target", "2026-08-12", "pre-target", "v1", path="/reports/bern-a.html", report_id="bern-a", referrer_host="google.example"),
            event("washout-target", "2026-08-20", "wash-target", "v2", path="/reports/bern-a.html", report_id="bern-a", referrer_host="google.example"),
            event("direct-hub", "2026-08-22", "direct-hub", "v3", path="/reports/institutions/bernstein/", referrer_host=""),
        ]
        for index in range(2):
            rows.append(event(f"pre-control-{index}", "2026-08-13", f"pre-control-{index}", f"pc{index}", path=f"/reports/control-pre-{index}.html", report_id=f"control-pre-{index}", referrer_host="bing.example"))
            rows.append(event(f"post-control-{index}", "2026-08-23", f"post-control-{index}", f"oc{index}", path=f"/reports/control-post-{index}.html", report_id=f"control-post-{index}", referrer_host="bing.example"))
        rows.append(event(
            "later-bernstein-open",
            "2026-08-13",
            "pre-control-0",
            "pc0",
            event_type="report_open",
            path="/reports/bern-a.html",
            report_id="bern-a",
            referrer_host="bing.example",
            institution="Bernstein",
        ))
        for index in range(3):
            rows.append(event(f"post-target-{index}", "2026-08-22", f"post-target-{index}", f"pt{index}", path=f"/reports/bern-{index}.html", report_id="bern-a", referrer_host="google.example"))
        covered = [day.isoformat() for day in growth.date_range(date(2026, 8, 12), date(2026, 8, 28))]
        review = growth.build_growth_review(
            rows,
            "2026-08-12",
            "2026-08-28",
            [action],
            covered_dates=covered,
            catalog_institutions={"bern-a": {"bernstein", "伯恩斯坦"}},
        )
        impact = review["action_impacts"][0]
        self.assertEqual(impact["pre_window"], {"start": "2026-08-12", "end": "2026-08-18"})
        self.assertEqual(impact["washout_window"], {"start": "2026-08-19", "end": "2026-08-21"})
        self.assertEqual(impact["post_window"], {"start": "2026-08-22", "end": "2026-08-28"})
        self.assertEqual(impact["pre"]["target_external_landing_sessions"], 1)
        self.assertEqual(impact["post"]["target_external_landing_sessions"], 3)
        self.assertEqual(impact["pre"]["control_external_report_landing_sessions"], 2)
        self.assertEqual(impact["post"]["control_external_report_landing_sessions"], 2)
        self.assertEqual(impact["change"]["difference_in_relative_changes"], 2.0)
        self.assertEqual(impact["status"], "positive_directional_signal")
        self.assertTrue(impact["complete_window"])

        missing_coverage = [day for day in covered if day != "2026-08-28"]
        incomplete = growth.build_growth_review(
            rows,
            "2026-08-12",
            "2026-08-28",
            [action],
            covered_dates=missing_coverage,
            catalog_institutions={"bern-a": {"bernstein"}},
        )["action_impacts"][0]
        self.assertEqual(incomplete["status"], "incomplete_window")

    def test_auto_window_expands_only_for_overlapping_action(self) -> None:
        action = {
            "effective_at": "2026-08-19T10:48:21+08:00",
            "pre_days": 7,
            "washout_days": 2,
            "post_days": 7,
        }
        self.assertEqual(
            growth.resolve_review_window("", "", [action], today=date(2026, 8, 30)),
            (date(2026, 8, 12), date(2026, 8, 29)),
        )
        self.assertEqual(
            growth.resolve_review_window("", "", [action], today=date(2026, 9, 20)),
            (date(2026, 9, 6), date(2026, 9, 19)),
        )
        with self.assertRaisesRegex(ValueError, "provided together"):
            growth.resolve_review_window("2026-08-12", "", [action])
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            growth.resolve_review_window("not-a-date", "also-not-a-date", [action])

    def test_catalog_normalization_and_mirrored_read_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "catalog.json"
            path.write_text(json.dumps({"items": [{"id": "Report-A", "bank_code": "Bernstein", "bank_name": "伯恩斯坦"}]}), encoding="utf-8")
            institutions = growth.load_catalog_institutions(path)
        self.assertEqual(institutions["report-a"], {"bernstein", "伯恩斯坦"})

        class Client:
            def get_object(self, *, Bucket: str, Key: str) -> dict[str, io.BytesIO]:
                if Key == "primary":
                    raise ValueError("damaged mirror")
                return {"Body": io.BytesIO(b'{"id":"event-a","type":"page_view"}')}

        self.assertEqual(growth.read_event(Client(), "private", ["primary", "backup"])["id"], "event-a")

    def test_workflow_is_weekly_private_and_short_lived(self) -> None:
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/portal-growth-review.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", workflow)
        self.assertIn("PORTAL_SITE_URL", workflow)
        self.assertIn("--auto-days 14", workflow)
        self.assertIn("$GITHUB_STEP_SUMMARY", workflow)
        self.assertIn("retention-days: 1", workflow)
        self.assertNotIn("portal.example.invalid", workflow)


if __name__ == "__main__":
    unittest.main()
