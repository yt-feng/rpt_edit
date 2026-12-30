"""Daily coverage checks with a synthetic remote queue, no real posts or rendering."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta
import io
import json
import os
from unittest import TestCase
from unittest.mock import patch

import buffer_dispatch as q
from buffer_articles import Article, BRAND, _twitter_copy_weight
import queue_daily as daily

NOW = datetime(2026, 6, 7, 11, 0, tzinfo=q.SHANGHAI)
PRIORITY = {"topics": ["芯片"], "publishers": ["高盛"], "display": "Example"}


def item(i, day=NOW, title="高盛：芯片设备出货变化"):
    return Article(f"{day:%Y%m%d}-{i:016x}", str(i), f"{title}第{i}期",
                   [f"第{i}期行业调查显示，样本公司的毛利率为26%，与上一季度存在差异。", "具体数据可以在研究附表中查阅。"],
                   report_key=f"source{i}")


class Queue:
    capacity = 10
    remaining = 1000

    def __init__(self, channels):
        self.channels = channels
        self.allowed = set(channels)
        self.weekly = {}
        self.posts = []
        self.writes = 0

    def snapshot(self, now):
        return self.allowed, list(self.posts)

    def submit(self, payload, at):
        self.writes += 1
        post = dict(payload, id=str(self.writes), status="scheduled", sentAt=None)
        self.posts.append(post)
        return post

    def create(self, service, article, at, *, copy):
        return self.submit(dict(channelId=self.channels[service], text=copy, schedulingType="automatic",
                                dueAt=q.stamp(at)), at)


class DailyTests(TestCase):
    def setUp(self):
        self.api = Queue({"twitter": "one", "linkedin": "two", "youtube": "three"})
        self.pool = [item(i) for i in range(4)]
        self.routes = {"other": dict(id="four", format="summary", times=["10:30","20:30"], lead=5, dailyLimit=4),
                       "more": dict(id="five", format="note", times=["11:30","21:30"], lead=5, dailyLimit=4)}
        self.other = Queue({k: r["id"] for k,r in self.routes.items()})
        self.log = patch.object(q, "log")
        self.log.start()
        self.addCleanup(self.log.stop)

    def reconcile(self, api=None, now=NOW, pool=None, apply=True):
        api = api or self.api
        return daily.reconcile(api, now, self.pool if pool is None else pool, apply=apply,
                               routes=self.routes if api is self.other else None, verify=lambda _: True,
                               video_gate=lambda _: True, config=PRIORITY)

    def test_known_video_limit_falls_through_without_render_and_preview_never_writes(self):
        with patch("buffer_short.render_short", side_effect=AssertionError):
            self.assertTrue(self.reconcile(apply=False))
            self.assertFalse(self.api.posts)
            self.assertTrue(self.reconcile())
            self.assertTrue(self.api.posts)
            self.assertFalse(any(p["channelId"] == "three" for p in self.api.posts))
            self.assertNotIn("sensitive", str(self.log))

    def test_every_profile_stops_after_one_opening_per_day_despite_repeated_triggers(self):
        for api in (self.api, self.other):
            for n in range(4):
                self.assertTrue(self.reconcile(api=api, now=NOW+timedelta(minutes=n)))
            days = [q.instant(p).date() for p in api.posts]
            self.assertEqual(days.count(NOW.date()), 1)
            self.assertEqual(len(set(days)), len(days))
            self.assertTrue(all("utm_medium=social" in p["text"] for p in api.posts))

    def test_preserve_legacy_pending_entries_and_do_not_count_them_as_sent(self):
        for n in range(3):
            self.api.posts.append({"channelId":"one", "id":str(100+n), "status":"scheduled",
                                   "schedulingType":"automatic", "dueAt":q.stamp(NOW+timedelta(hours=n+1))})
        old = [dict(p) for p in self.api.posts]
        self.assertTrue(self.reconcile())
        self.assertEqual(old, self.api.posts[:3])
        self.assertEqual(daily.activity(self.api.posts, NOW.date(), NOW), (0, 0, 3))

    def test_actual_send_time_public_link_and_failed_delivery(self):
        self.api.posts = [dict(id="old", channelId="one", dueAt=q.stamp(NOW-q.DAY), status="sent",
                               sentAt=q.stamp(NOW-timedelta(minutes=2)), externalLink="public")]
        self.assertEqual(daily.activity(self.api.posts, NOW.date(), NOW), (1, 1, 0))
        self.api.posts[0].update(status="error")
        self.assertTrue(self.reconcile())
        self.assertEqual(self.api.posts[1]["channelId"], "two")

    def test_no_double_write_after_timeout_and_no_false_coverage(self):
        save = self.api.create
        def write(*args, **kwargs):
            save(*args, **kwargs)
            raise TimeoutError
        with patch.object(self.api, "create", side_effect=write), self.assertRaises(TimeoutError):
            self.reconcile()
        self.assertEqual(self.api.writes, 1)
        self.assertTrue(self.reconcile())
        self.assertEqual(daily.activity(self.api.posts, NOW.date(), NOW), (0, 0, 1))
        self.other.allowed.clear()
        self.assertFalse(self.reconcile(api=self.other))

    def test_recheck_copy_after_write_and_exhausted_weekly_allowance(self):
        self.other.weekly["four"] = {"sent": 3, "scheduled": 1, "limit": 4}
        self.assertTrue(self.reconcile(api=self.other))
        self.assertTrue(all(p["channelId"] == "five" for p in self.other.posts))
        save = self.api.create
        def write(*args, **kwargs):
            row = save(*args, **kwargs)
            row["text"] = "different"
            return row
        with patch.object(self.api, "create", side_effect=write), self.assertRaises(q.DistributionError):
            self.reconcile()

    def test_rolling_month_replays_and_one_missed_cycle(self):
        start = NOW.replace(hour=0)
        for api in (self.api, self.other):
            for h in range(0, 24 * 30, 6):
                if h == 48:
                    continue
                t = start + timedelta(hours=h, minutes=h%43)
                for row in api.posts:
                    if row["status"] == "scheduled" and q.instant(row) <= t:
                        row.update(status="sent", sentAt=row["dueAt"], externalLink="public")
                self.assertTrue(self.reconcile(api, t, [item(100*h+i, t) for i in range(3)]))
                self.assertLessEqual(sum(p["status"] == "scheduled" for p in api.posts), 2)
            days = [q.instant(p).date() for p in api.posts]
            for i in range(30):
                self.assertEqual(days.count((start + i*q.DAY).date()), 1)

    def test_readable_source_evidence_and_weighted_budget(self):
        a = item(2)
        self.assertEqual(daily.audience_order([item(1, title="机构：观察"), a], PRIORITY)[0], a)
        text = daily.reader_copy(a, a.text("linkedin"), "linkedin", PRIORITY)
        self.assertIn("毛利率是多少", text)
        self.assertIn(a.paragraphs[0], text)
        self.assertIn(BRAND+" · Example", text)
        self.assertIn(a.url, text)
        short = daily.reader_copy(a, a.text("twitter"), "twitter", PRIORITY)
        self.assertLessEqual(_twitter_copy_weight(short.rpartition("https://")[0])+23, 280)
        self.assertEqual(daily.reader_copy(a, short, "portrait", PRIORITY), short)

    def test_queue_settings_are_private(self):
        with patch.dict(os.environ, QUEUE_AUDIENCE=json.dumps(PRIORITY)), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(daily.preferences(), PRIORITY)
            self.assertNotIn("QUEUE_AUDIENCE", os.environ)
            self.assertEqual(out.getvalue(), "")
        with patch.dict(os.environ, QUEUE_AUDIENCE='{"display":"bad@site"}'), self.assertRaises(ValueError):
            daily.preferences()

    def test_short_post_uses_the_supported_number_instead_of_only_a_dateline(self):
        fact = "高盛在调研中记录到，样本公司的芯片出货量同比提高了12%。"
        lead = "本月中旬召开了面向所有供应商和客户的年度生产会议。"
        article = Article("record", "one", "高盛：芯片出货量变化", [lead + fact, "其他情况。"])
        text = daily.reader_copy(article, article.text("twitter"), "twitter", PRIORITY)
        self.assertIn(fact, text)
        self.assertNotIn(lead, text)
        self.assertTrue(q.used(article, [{"text": text.replace(article.url, "https://example.invalid")}]))
        self.assertFalse(daily.question("本期未披露销售佣金的分档标准。"))
