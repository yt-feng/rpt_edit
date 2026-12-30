"""Offline coverage for separately scoped, calendar-based queues."""
from datetime import datetime, timedelta
import json
import os
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from buffer_articles import Article
import buffer_profile as bp
from buffer_dispatch import EDIT, Buffer, DistributionError, SHANGHAI, DAY, stamp, instant, used

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=SHANGHAI)
ROUTE = dict(id="one", format="summary", times=["08:30", "20:30"], lead=5,
             dailyLimit=5, metadata={"type": "post"}, card=True)
CLIP = dict(ROUTE, id="two", times=["11:30"], format="portrait", metadata={"isAiGenerated": True})
NOTE = dict(ROUTE, id="three", format="note", metadata={})
ROUTES = {"alpha": ROUTE, "beta": CLIP, "gamma": NOTE}
needs_media = skipUnless(os.environ.get("QUEUE_MEDIA_READY", "true") == "true",
                         "media disabled for text-only checks")


def item(i):
    return Article(f"20260110-example{i}", f"fingerprint-{i}", f"分析第{i}项调查中的变化",
                   [f"第{i}项调查显示，本次受访者对下半年的预期和去年同期相比有所不同。", "第二段文字。"])


POOL = [item(i) for i in range(8)]


def row(at, status="scheduled", **kw):
    return dict(status=status, dueAt=stamp(at) if at else None, **kw)


def slots(at=NOW, rows=(), route=ROUTE, capacity=10, weekly=None):
    return bp.calendar(at, rows, route, capacity, weekly)


class CalendarTests(TestCase):
    def setUp(self):
        log = patch("buffer_profile.log")
        log.start()
        self.addCleanup(log.stop)

    def test_first_opening_recovery_and_rerun(self):
        due = slots()
        self.assertEqual(due, [NOW.replace(minute=5), NOW.replace(hour=20, minute=30),
                               (NOW + DAY).replace(hour=8, minute=30)])
        self.assertEqual(slots(rows=[row(t) for t in due]), [])
        self.assertEqual(slots(NOW.replace(hour=18)), due[1:])
        self.assertEqual(slots(NOW.replace(hour=22))[0].hour, 22)
        self.assertTrue(all(t.date() > NOW.date() for t in slots(NOW.replace(hour=23, minute=59))))

    def test_limited_and_occupied(self):
        self.assertEqual(len(slots(capacity=1)), 1)
        self.assertFalse(slots(rows=[row(NOW + DAY * i) for i in range(1, 11)]))
        for status in bp.ACTIVE:
            self.assertFalse(slots(rows=[row(None, status)]))
            self.assertFalse(slots(rows=[row(NOW - bp.MINUTE, status)]))
            self.assertEqual(slots(rows=[row(NOW + bp.MINUTE, status)])[0].hour, 20)
        self.assertEqual(len(slots(weekly=dict(limit=7, scheduled=2, sent=4))), 1)
        self.assertFalse(slots(weekly=dict(limit=7, scheduled=2, sent=5)))
        self.assertEqual(slots(rows=[row(NOW - bp.MINUTE, "error")])[0].hour, 20)
        self.assertEqual(slots(rows=[row(NOW - DAY / 2, "sent")],
                               route=dict(ROUTE, dailyLimit=1))[0].date(), (NOW + DAY).date())

    def test_rolling_cap_protects_manual_future_post(self):
        future = row(NOW + DAY + bp.MINUTE)
        self.assertFalse(slots(rows=[future], route=dict(ROUTE, dailyLimit=1)))

    def test_repeated_six_hour_checks_and_one_delayed_cycle(self):
        for rule in (ROUTE, CLIP):
            plan = []
            begin = NOW.replace(hour=0)
            for k in range(0, 24 * 31, 6):
                if k == 120:
                    continue
                clock = begin + timedelta(hours=k, minutes=k % 53)
                history = [row(t, "sent" if t <= clock else "scheduled") for t in plan if t >= clock - DAY]
                new = slots(clock, history, rule)
                self.assertFalse(set(new).intersection(plan))
                plan.extend(new)
                self.assertLessEqual(sum(t > clock for t in plan), 10)
            for n in range(30):
                count = sum(t.date() == (begin + n * DAY).date() for t in plan)
                self.assertEqual(count, len(rule["times"]))

    def test_private_settings_and_duplicate_pins(self):
        config = {"routes": ROUTES}
        self.assertEqual(bp.settings(json.dumps(config)), config)
        for changes in ({"format": "auto"}, {"times": ["12:00", "12:00"]}, {"lead": 1}):
            with self.assertRaises(ValueError):
                bp.settings(json.dumps({"routes": {"alpha": dict(ROUTE, **changes)}}))
        with self.assertRaises(DistributionError):
            Buffer("test", dict(alpha="abc", beta="abc"), services=["alpha", "beta"])

    @patch.object(Buffer, "graphql")
    def test_only_one_eligible_organization_and_queue_ceiling(self, query):
        org = dict(id="one", limits=dict(scheduledPosts=99))
        query.return_value = dict(account=dict(organizations=[org, dict(org, id="another")]))
        with self.assertRaises(DistributionError):
            Buffer("test", dict(alpha="pin"), services=["alpha"])
        self.assertEqual(Buffer("test", dict(alpha="pin", organizationId="one"),
                                services=["alpha"]).capacity, 10)
        query.return_value = dict(account=dict(organizations=[dict(org, limits=dict(scheduledPosts=3))]))
        self.assertEqual(Buffer("test", dict(alpha="pin"), services=["alpha"]).capacity, 3)

    def test_automatic_payload_shortened_links_and_blocked_sources(self):
        for name, route in ROUTES.items():
            article = POOL[0]
            data = bp.compose(article, name, route, NOW)
            self.assertEqual(data["schedulingType"], "automatic")
            self.assertEqual(data["channelId"], route["id"])
            self.assertTrue(used(article, [{"text": data["text"].replace(article.url, "short.invalid")}]))
            if route["format"] != "portrait":
                link = data["metadata"][name]["linkAttachment"]["url"]
                self.assertIn(f"utm_source={name}&", link)
                self.assertIn(link, data["text"])
            else:
                self.assertNotIn("linkAttachment", data["metadata"][name])
            with self.assertRaises(ValueError):
                bp.compose(article, name, dict(route, exclude=["调查"]), NOW)

    def test_no_publishing_during_preview_or_missing_pages(self):
        api = Fake()
        routes = ROUTES if os.environ.get("QUEUE_MEDIA_READY", "true") == "true" else {"alpha": ROUTE, "gamma": NOTE}
        self.assertTrue(bp.refill(api, routes, NOW, POOL, verify=lambda a: True))
        self.assertFalse(bp.refill(api, routes, NOW, POOL, verify=lambda a: False, apply=True))
        self.assertEqual(api.posts, [])

    @needs_media
    @patch("buffer_short.render_short")
    def test_write_readback_deduplication_and_video(self, render):
        api = Fake()
        self.assertTrue(bp.refill(api, ROUTES, NOW, POOL, apply=True, verify=lambda a: True))
        self.assertEqual(len(api.posts), 8)
        self.assertEqual(render.call_count, 2)
        self.assertTrue(all(p["assets"] == [{"video": {"id": "asset"}}]
                            for p in api.posts if p["channelId"] == "two"))
        self.assertTrue(bp.refill(api, ROUTES, NOW, POOL, apply=True, verify=lambda a: True))
        self.assertEqual(len(api.posts), 8)
        self.assertEqual(render.call_count, 2)

    def test_paused_or_uncertain_routes_do_not_block_other_routes(self):
        api = Fake()
        api.allowed.remove("beta")
        api.fail = True
        self.assertFalse(bp.refill(api, ROUTES, NOW, POOL, apply=True, verify=lambda a: True))
        self.assertEqual(len(api.posts), 4)
        self.assertEqual(sum(p["channelId"] == "one" for p in api.posts), 1)
        self.assertFalse(any(p["channelId"] == "two" for p in api.posts))
        self.assertEqual(sum(p["channelId"] == "three" for p in api.posts), 3)

    def test_readback_checks_slot_and_automatic_delivery(self):
        for change in (dict(schedulingType="notification"), dict(dueAt=stamp(NOW + 5 * DAY))):
            api = Fake()
            api.change = change
            self.assertFalse(bp.refill(api, {"alpha": ROUTE}, NOW, POOL, apply=True, verify=lambda a: True))

    def test_thin_stock_prioritizes_distinct_dates(self):
        api = Fake()
        self.assertTrue(bp.refill(api, {"alpha": ROUTE}, NOW, POOL[:2], apply=True, verify=lambda a: True))
        self.assertEqual(len({instant(p).date() for p in api.posts}), 2)


class Fake:
    def __init__(self):
        self.channels = {s: r["id"] for s, r in ROUTES.items()}
        self.allowed = set(self.channels)
        self.posts = []
        self.capacity = 10
        self.weekly = {}
        self.remaining = 900
        self.change = {}
        self.fail = False
        self.upload = Mock(return_value="asset")

    def snapshot(self, now):
        return self.allowed, [dict(p, **self.change) for p in self.posts]

    def submit(self, payload, at):
        post = dict(payload, id=str(len(self.posts)), status="scheduled")
        self.posts.append(post)
        if self.fail and payload["channelId"] == "one":
            raise TimeoutError
        return post


class LabelTest(TestCase):
    def setUp(self):
        self.at = datetime.now(SHANGHAI).replace(second=0, microsecond=0) + DAY
        self.old = {"label": "Previous", "footer": "#Previous",
                    "slots": [self.at.strftime("%Y-%m-%dT%H:%M")]}
        self.route = dict(ROUTE, label="example", relabel=self.old)
        self.original = bp.compose(POOL[0], "alpha", {**self.route, **self.old}, self.at)
        self.queued = row(self.at, id="kept", channelId="one", schedulingType="automatic",
                          text=self.original["text"])

    @needs_media
    @patch("buffer_profile.log")
    def test_preview_checks_attached_media_live_sources_and_public_receipts(self, log):
        api = Fake()
        api.query = bp.INSPECT_SNAPSHOT
        active = dict(CLIP, label="example", footer="#example")
        copy = bp.compose(POOL[0], "beta", active, self.at)
        scheduled = dict(copy, status="scheduled", assets=[{"mimeType": "video/mp4"}])
        delivered = dict(copy, status="sent", sentAt=stamp(self.at - DAY), externalLink="private-link")
        api.posts = [scheduled, delivered]
        for change, count in [({}, 1), (dict(assets=[]), 0), (dict(text=copy["text"] + " edited"), 0)]:
            api.posts[0] = dict(scheduled, **change)
            bp.refill(api, {"beta": active}, self.at - DAY, POOL, verify=lambda _: True)
            log.assert_any_call(f"Route 2: verified copy and source {count}, recent public receipts 1")
            self.assertNotIn("private-link", str(log.call_args_list))
            log.reset_mock()
        api.upload.assert_not_called()

    def revisions(self, p):
        return list(bp.revisions([p], POOL, self.route, "alpha", self.at - DAY, {}, lambda a: True))

    def test_explicit_slot_preserves_manual_content_and_prior_deliveries(self):
        self.assertEqual(len(self.revisions(self.queued)), 1)
        for change in (dict(status="sent"), dict(status="needs_approval"), dict(status="error"),
                       dict(schedulingType="notification"), dict(dueAt=stamp(self.at + DAY)),
                       dict(text=self.queued["text"] + " edited"), dict(sentAt=stamp(self.at))):
            self.assertEqual(self.revisions(dict(self.queued, **change)), [])

    def test_only_update_text_and_retain_identity_and_time(self):
        api = Mock()
        row, article, payload, at = self.revisions(self.queued)[0]
        self.assertEqual(self.queued["text"].replace("Previous", "example"), payload["text"])
        reply = dict(row, text=payload["text"])
        api.graphql.return_value = {"editPost": {"__typename": "PostActionSuccess", "post": reply}}
        self.assertEqual(bp.enqueue(api, article, payload, at, self.route, existing=row), reply)
        api.graphql.assert_called_once_with(EDIT, {"input": {"id": "kept", "text": payload["text"]}})
        api.submit.assert_not_called()
        self.assertFalse(self.revisions(reply))

    @needs_media
    @patch("buffer_short.render_short")
    def test_portrait_relabel_uploads_replacement_without_creating_a_second_post(self, render):
        api = Mock()
        api.upload.return_value = "new"
        route = dict(CLIP, label="example", footer="#example", relabel=self.old)
        original = bp.compose(POOL[0], "beta", {**route, **self.old}, self.at)
        queued = dict(self.queued, channelId="two", text=original["text"])
        row, article, payload, at = next(bp.revisions([queued], POOL, route, "beta", self.at - DAY, {},
                                                       lambda a: True))
        api.graphql.return_value = {"editPost": {"__typename": "PostActionSuccess",
                                                 "post": dict(row, text=payload["text"])}}
        bp.enqueue(api, article, payload, at, route, existing=row)
        self.assertEqual(render.call_args.kwargs, {"label": "example"})
        update = api.graphql.call_args.args[1]["input"]
        self.assertEqual(update["assets"], [{"video": {"id": "new"}}])
        self.assertIn("#example", update["text"])
        self.assertEqual(set(update), {"text", "id", "assets"})
        api.submit.assert_not_called()

    def test_notes_keep_attribution_and_short_links_require_unchanged_copy(self):
        data = bp.compose(POOL[0], "gamma", dict(NOTE, label="example"), self.at)
        text = data["text"]
        self.assertIn("\n\nexample · ", text)
        short = text.rpartition("https://")[0] + "https://buff.ly/abc"
        self.assertTrue(bp.same_copy(text, short))
        self.assertFalse(bp.same_copy(text, "changed " + short))
        self.assertFalse(bp.same_copy(text, short.replace("buff.ly", "other.invalid")))
