"""Exercise rolling limits, manual work and empty publication days."""
from datetime import datetime, timedelta
import os
import unittest

from buffer_articles import Article
from buffer_dispatch import CADENCE, DAY, SHANGHAI, choose, slots, stamp, used


NOW = datetime(2026, 12, 13, 15, 57, tzinfo=SHANGHAI)
MEDIA = os.environ.get("QUEUE_MEDIA_READY", "true") == "true"


def row(at, status="scheduled"):
    return {"dueAt": stamp(at), "status": status}


class ScheduleTest(unittest.TestCase):
    def test_empty_channels_rolling_plan_and_rerun(self):
        for service, count in (("twitter", 10), ("linkedin", 5), ("youtube", 1)):
            planned = slots(service, NOW, [])
            self.assertEqual(len(planned), count)
            self.assertLess(planned[-1], NOW + DAY)
            self.assertTrue(all(b - a >= timedelta(minutes=CADENCE[service])
                                for a, b in zip(planned, planned[1:])))
            self.assertEqual(slots(service, NOW, [row(t) for t in planned]), [])

    def test_manual_and_approval_slots_respected(self):
        queued = [row(NOW + DAY * i, "needs_approval") for i in range(1, 10)]
        self.assertEqual(len(slots("twitter", NOW, queued)), 1)
        self.assertFalse(slots("twitter", NOW, queued + [row(NOW, "sending")]))
        manual = [row(NOW - timedelta(hours=i), "sent") for i in (16, 15)]
        first = slots("youtube", NOW, manual)[0]
        self.assertEqual(first, NOW + timedelta(hours=9))

    def test_shorts_preserve_tomorrows_slot_across_midnight(self):
        tonight = datetime(2026, 12, 16, 18, 0, tzinfo=SHANGHAI)
        midnight = datetime(2026, 12, 17, 0, 6, tzinfo=SHANGHAI)
        for state in ("scheduled", "needs_approval", "sending"):
            with self.subTest(state=state):
                # Even with no prior history, never fill the short gap before midnight.
                self.assertEqual(slots("youtube", tonight, [row(midnight, state)]), [])
        history = [row(tonight.replace(hour=12, minute=1), "sent"), row(midnight)]
        self.assertEqual(slots("youtube", tonight, history), [])

    def test_shorts_use_actual_delivery_and_keep_a_full_day_between_posts(self):
        due = NOW.replace(hour=23, minute=59)
        sent = due + timedelta(minutes=3, seconds=17)
        history = [dict(row(due, "sent"), sentAt=stamp(sent))]
        planned = slots("youtube", sent + timedelta(hours=2), history)
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0], (sent + DAY + timedelta(minutes=1)).replace(second=0))

    def test_shorts_wait_for_late_overnight_delivery_before_refilling(self):
        due = NOW.replace(hour=23, minute=59)
        now = due + timedelta(minutes=2)
        for state in ("scheduled", "sending", "needs_approval"):
            with self.subTest(state=state):
                self.assertEqual(slots("youtube", now, [row(due, state)]), [])
                self.assertEqual(slots("youtube", now, [{"status": state, "dueAt": None}]), [])
        sent = now + timedelta(minutes=1)
        resolved = dict(row(due, "sent"), sentAt=stamp(sent))
        self.assertEqual(slots("youtube", sent + timedelta(hours=1), [resolved]), [sent + DAY])

    def test_shorts_refill_respects_failed_attempts(self):
        # A 00:37 failure used to prompt a second attempt at 01:36.
        now = NOW.replace(hour=1, minute=31)
        failed = now.replace(hour=0, minute=37)
        rows = [row(failed, "error")]
        self.assertEqual(slots("youtube", now, rows), [failed + DAY])
        for service in ("twitter", "linkedin"):
            self.assertEqual(slots(service, now, rows), slots(service, now, []))

    def test_shorts_rolling_window_counts_mixed_attempts(self):
        sent = NOW - timedelta(hours=16)
        failed = NOW - timedelta(hours=15)
        planned = slots("youtube", NOW, [row(sent, "sent"), row(failed, "error")])
        self.assertEqual(planned, [failed + DAY])
        self.assertEqual(slots("youtube", NOW, [row(NOW - 2 * DAY, "error")]),
                         slots("youtube", NOW, []))

    def test_continuous_30_days_with_six_hourly_refills(self):
        for service in CADENCE:
            moments = []
            for hours in range(0, 30 * 24, 6):
                now = NOW + timedelta(hours=hours)
                incoming = [row(t, "sent" if t < now else "scheduled") for t in moments if t >= now - DAY * 2]
                refill = slots(service, now, incoming)
                self.assertLessEqual(len(refill) + sum(t >= now for t in moments), 10)
                moments.extend(refill)
            for n in range(30):
                self.assertTrue(any(NOW + n * DAY <= t < NOW + (n + 1) * DAY for t in moments))
            if service == "youtube":
                # The last refill can already reserve tomorrow's slot.
                self.assertEqual(sum(t < NOW + 30 * DAY for t in moments), 30)
                self.assertEqual(len({t.date() for t in moments}), len(moments))
                self.assertTrue(all(b - a >= DAY for a, b in zip(moments, moments[1:])))
            self.assertLessEqual(len(moments), 31 * 10)

    def test_reserve_material_for_the_next_day(self):
        self.assertEqual(len(slots("twitter", NOW, [], stock=4)), 2)
        self.assertEqual(len(slots("linkedin", NOW, [], stock=2)), 1)
        self.assertEqual(len(slots("youtube", NOW, [], stock=3)), 1)

    def test_rewritten_source_and_shortened_url(self):
        a = Article("20261213-fresh", "hash", "这是改写后的文章标题", ["中文导语。"],
                    related_slugs=("20261212-old",), related_titles=("旧标题",))
        self.assertTrue(used(a, [{"text": "旧标题\n\n短链接"}]))
        self.assertTrue(used(a, [{"text": "旧标题\n\n/blog/20261212-old.html"}]))
        self.assertTrue(used(a, [{"text": a.title + "\n\n短链接"}]))

    def test_branded_and_legacy_posts_survive_short_links(self):
        lead = "加拿大企业去年采购设备的预算有所增加，" * 5 + "同比增长14%。"
        item = Article("ref", "id", "伯恩斯坦：加拿大运输企业为何在今年增加设备采购预算", [lead],
                       related_titles=("伯恩斯坦：运输企业的设备更新计划",))
        for channel in ("linkedin", "twitter", "youtube"):
            body = item.text(channel).partition(item.url)[0] + "https://short.invalid/abc"
            self.assertTrue(used(item, [{"text": body}]))
        self.assertTrue(used(item, [{"text": item.title + "\n\n短链接"}]))
        self.assertTrue(used(item, [{"text": "伯恩斯坦研报解读｜运输企业的设备更新计划\n短链接"}]))
        self.assertFalse(used(item, [{"text": "伯恩斯坦研报解读｜其他主题\n短链接"}]))
        conflict = Article("other", "id2", item.title, [lead], issuer_conflict=True)
        self.assertEqual(choose([conflict, item], 1, {}, lambda a: True, service="twitter"), [item])

    def test_ineligible_video_cannot_starve_following_stories(self):
        invalid = Article("20261212-first", "1", "文章标题", ["AT&T、Verizon、"])
        angle = Article("20261212-second", "2", "测算结果>预期", ["中文导语。"])
        good = Article("20261212-third", "3", "行业观察", ["中文导语。"])
        pool = [invalid, angle, good]
        with self.subTest(service="youtube"):
            if not MEDIA:
                self.skipTest("requires caption layout")
            self.assertEqual(choose(pool, 1, {}, lambda a: True, service="youtube"), [good])
        self.assertEqual(choose(pool, 1, {}, lambda a: True, service="linkedin"), [invalid])

    def test_unattributed_openers_and_flagged_revision_are_not_amplified(self):
        title = "高盛：全球资本开支如何变化"
        first = "展望下一年，我们预计企业资本开支会随设备更新而增加。"
        named = "高盛预计下一年企业资本开支会随设备更新而增加。"
        pool = [Article("one", "1", title, [first]), Article("two", "2", "高盛：我们预计开支增长", [named]),
                Article("20261216-9308eeaa4d0f0809", "3", title, [named]),
                Article("corrected", "4", title, [named])]
        for service in CADENCE:
            with self.subTest(service=service):
                if service == "youtube" and not MEDIA:
                    self.skipTest("requires caption layout")
                self.assertEqual(choose(pool, 1, {}, lambda a: True, service=service), pool[-1:])

    def test_late_publication_uses_recent_live_archive_and_caches_probes(self):
        pool = [Article(f"20261213-{i}", str(i), "文章标题", ["中文原文。"]) for i in range(50)]
        older = Article("20261212-1", "01", "较早的文章", ["文章正文。"])
        checks = {}
        for _ in range(2):
            selected = choose(pool + [older], 1, checks, lambda a: a == older)
            self.assertEqual(selected, [older])
        self.assertEqual(len(checks), 5)


if __name__ == "__main__":
    unittest.main()
