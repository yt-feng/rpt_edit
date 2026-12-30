"""Exercise Buffer's HTTP contracts and end-to-end reconciliation without a live account."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

import buffer_dispatch as bd
from buffer_articles import Article

CONFIG = {"organizationId": "organization", "twitter": "x1", "linkedin": "l1", "youtube": "y1"}
ARTICLE = Article(
    "20261212-0123456789abcdef", "0123456789abcdef" * 4, "研究院：加拿大企业更新设备，运输行业采购增幅最大",
    ["调查覆盖六百家企业，设备采购总额增长了百分之十四。", "其中，运输企业的设备采购增长最快。"],
)
VIDEO = b"example-mp4-bytes"


def response(data, status=200, headers=None):
    return Mock(status_code=status, headers=headers or {}, json=Mock(return_value=data))


def post(identifier, service="twitter", status="scheduled", **kwargs):
    return dict({
        "id": identifier, "channelId": CONFIG[service], "text": ARTICLE.text(service),
        "status": status, "schedulingType": "automatic",
        "dueAt": bd.stamp(datetime.now(bd.SHANGHAI) + timedelta(hours=1)), "sentAt": None,
    }, **kwargs)


def connection(nodes, cursor=None):
    return {"edges": [{"node": node} for node in nodes],
            "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}}


def snapshot(queue=(), history=(), approvals=(), cursor=None):
    return {"channels": [
        {"id": CONFIG[name], "service": name, "isLocked": False, "isQueuePaused": False,
         "isDisconnected": False, "allowedActions": ["scheduleUpdates"]} for name in bd.CADENCE
    ], "queue": connection(queue), "approvals": connection(approvals),
        "history": connection(history, cursor)}


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.api = bd.Buffer("unit-test-key", CONFIG)
        self.now = datetime.now(bd.SHANGHAI).replace(second=0, microsecond=0)
        self.due = self.now + timedelta(hours=1)
        self.http = self.enterContext(patch.object(bd.requests, "post"))
        self.sleep = self.enterContext(patch.object(bd.time, "sleep"))
        self.log = self.enterContext(patch.object(bd, "log"))
        self.render = Mock(side_effect=lambda title, paragraphs, path: path.write_bytes(VIDEO))
        self.enterContext(patch.dict(sys.modules, {"buffer_short": SimpleNamespace(
            render_short=self.render, can_render_short=lambda *args: True,
        )}))

    def test_queue_approvals_separate_and_paginated_history_deduplicated(self):
        # Live Buffer silently drops scheduled posts when needs_approval shares their filter.
        filters = re.findall(r"status:\[([^\]]+)\]", re.sub(r"\s+", "", bd.SNAPSHOT))
        self.assertIn("scheduled,sending", filters)
        self.assertIn("needs_approval", filters)
        self.assertFalse(any("scheduled" in group and "needs_approval" in group for group in filters))
        pages = [
            snapshot(history=[post("one", status="sent")], cursor="second"),
            snapshot(queue=[post("two")], approvals=[post("three", status="needs_approval")],
                     history=[post("one", status="sent"), post("four", status="error")]),
        ]
        after = []

        def handle(url, *, json, **kwargs):
            self.assertEqual(url, "https://api.buffer.com")
            self.assertEqual(json["query"], bd.SNAPSHOT)
            after.append(json["variables"]["after"])
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer unit-test-key")
            return response({"data": pages.pop(0)}, headers={"x-ratelimit-remaining": "97"})

        self.http.side_effect = handle
        allowed, rows = self.api.snapshot(self.now)
        self.assertEqual(allowed, set(bd.CADENCE))
        self.assertEqual(after, [None, "second"])
        self.assertCountEqual([row["id"] for row in rows], ["one", "two", "three", "four"])
        self.assertEqual(self.api.remaining, 97)

    def test_receipt_count_requires_automatic_delivery_and_current_credit(self):
        row = post("private-record", status="sent", externalLink="private-link")
        rows = [row, dict(row, externalLink=" "), dict(row, externalLink=None),
                dict(row, schedulingType="notification"), dict(row, status="scheduled"),
                dict(row, status="error"), dict(row, text="other")]
        bd.log_label_counts("first", rows)
        self.log.assert_any_call("- first sent with current credit 3")
        self.log.assert_any_call("- first recent public receipts 1")
        self.assertNotIn("private-", str(self.log.call_args_list))
        self.log.reset_mock()
        bd.log_label_counts("first", [post("ordinary", status="sent")])
        self.assertNotIn("recent public receipts", str(self.log.call_args_list))

    def test_preview_counts_only_matching_video_titles_and_attached_video(self):
        valid = post("one", "youtube", assets=[{"mimeType": "video/mp4"}], metadata={"title": ARTICLE.video_title})
        rows = [valid, dict(valid, assets=[]), dict(valid, metadata={"title": "manual"}),
                dict(valid, text="manual copy")]
        bd.log_label_counts("youtube", rows)
        self.log.assert_any_call("- youtube title, description and video verified 1/4")
        self.assertNotIn(ARTICLE.video_title, str(self.log.call_args_list))
        self.assertEqual(bd.INSPECT_SNAPSHOT.count("assets { mimeType }"), 1)

    def test_credit_revision_requires_the_original_slot_source_and_complete_copy(self):
        slot = self.due.strftime("%Y-%m-%dT%H:%M")
        pins = {"previous": "Former", "slots": {"twitter": {slot: ARTICLE.slug}}}
        original = ARTICLE.text("twitter", label="Former")
        queued = post("held", text=original, dueAt=bd.stamp(self.due))
        for changes in ({"text": original + " manual edit"}, {"schedulingType": "notification"},
                        {"status": "sent"}, {"sentAt": bd.stamp(self.now)},
                        {"dueAt": bd.stamp(self.due + bd.DAY)}, {"channelId": "other"}):
            with self.subTest(changes=changes):
                self.http.return_value = response({"data": snapshot(queue=[{**queued, **changes}])})
                with self.assertRaises(bd.DistributionError):
                    bd.correct_queue(self.api, self.now, [ARTICLE], pins, apply=True, verify=lambda _: True)
        self.http.return_value = response({"data": snapshot(queue=[queued])})
        with self.assertRaises(bd.DistributionError):
            bd.correct_queue(self.api, self.now, [ARTICLE], pins, apply=True, verify=lambda _: False)
        with self.assertRaises(bd.DistributionError):
            bd.correct_queue(self.api, self.now, [ARTICLE],
                             dict(pins, slots={"youtube": {slot: ARTICLE.slug}}), apply=True)
        self.assertTrue(all(c.kwargs["json"]["query"] == bd.SNAPSHOT for c in self.http.call_args_list))

    def test_credit_edits_do_not_create_or_reschedule_and_recheck_cleanly(self):
        for service in ("linkedin", "twitter"):
            with self.subTest(service=service):
                pin = {self.due.strftime("%Y-%m-%dT%H:%M"): ARTICLE.slug}
                pins = {"previous": "Former", "slots": {service: pin}}
                original = ARTICLE.text(service, label="Former")
                queued = post("kept", service, text=original, dueAt=bd.stamp(self.due))
                corrected = dict(queued, text=original.replace("Former", bd.BRAND))
                state = [queued]
                writes = []

                def handle(url, *, json, **kwargs):
                    if json["query"] == bd.SNAPSHOT:
                        return response({"data": snapshot(queue=state)})
                    self.assertEqual(json["query"], bd.EDIT)
                    writes.append(json["variables"]["input"])
                    state[:] = [corrected]
                    return response({"data": {"editPost": {"__typename": "PostActionSuccess", "post": corrected}}})

                self.http.side_effect = handle
                for apply, count in [(False, 0), (True, 1), (True, 1)]:
                    self.assertTrue(bd.correct_queue(self.api, self.now, [ARTICLE], pins,
                                                     apply=apply, verify=lambda _: True))
                    self.assertEqual(len(writes), count)
                self.assertEqual(writes, [{"id": "kept", "text": corrected["text"]}])
                self.render.assert_not_called()

    def test_credit_readback_rejects_rescheduling(self):
        pin = {self.due.strftime("%Y-%m-%dT%H:%M"): ARTICLE.slug}
        pins = {"previous": "Former", "slots": {"linkedin": pin}}
        queued = post("kept", "linkedin", text=ARTICLE.text("linkedin", label="Former"), dueAt=bd.stamp(self.due))
        moved = dict(queued, text=ARTICLE.text("linkedin"), dueAt=bd.stamp(self.due + bd.DAY))
        self.http.side_effect = [
            response({"data": snapshot(queue=[queued])}),
            response({"data": {"editPost": {"__typename": "PostActionSuccess", "post": moved}}}),
            response({"data": snapshot(queue=[moved])}),
        ]
        with self.assertRaisesRegex(bd.DistributionError, "readback mismatch"):
            bd.correct_queue(self.api, self.now, [ARTICLE], pins, apply=True, verify=lambda _: True)

    def test_public_status_preserves_counts_and_excludes_providers_and_records(self):
        source = "Buffer " + " ".join(bd.CADENCE) + " 2026-01-01 12:34 Beijing " + ARTICLE.slug
        line = bd.public_status(source + " queued 5")
        for term in ["Buffer", *bd.CADENCE, "12:34", ARTICLE.slug]:
            self.assertNotIn(term, line)
        self.assertIn("Route 1 Route 2 Route 3", line)
        self.assertIn("queued 5", line)

    def test_incomplete_snapshot_stops_before_creating_any_posts(self):
        for group in ("queue", "approvals", "history"):
            with self.subTest(group=group):
                page = snapshot()
                page[group] = connection([], cursor="more")
                self.http.reset_mock()
                self.http.return_value = response({"data": page})
                with self.assertRaises(bd.DistributionError):
                    self.api.snapshot(self.now)
                self.assertLessEqual(self.http.call_count, 12)
                self.assertTrue(all(c.kwargs["json"]["query"] == bd.SNAPSHOT
                                    for c in self.http.call_args_list))

    def test_unavailable_channels_are_not_substituted(self):
        page = snapshot()
        page["channels"][0]["isQueuePaused"] = True
        page["channels"][1]["isLocked"] = True
        page["channels"][2]["isDisconnected"] = True
        self.http.return_value = response({"data": page})
        self.assertFalse(self.api.snapshot(self.now)[0])
        page = snapshot()
        page["channels"][0]["id"] = "a-different-account"
        page["channels"][1]["allowedActions"] = []
        page["channels"].pop()
        self.http.return_value = response({"data": page})
        self.assertFalse(self.api.snapshot(self.now)[0])
        with self.assertRaises(bd.DistributionError):
            bd.Buffer("example", {**CONFIG, "youtube": CONFIG["twitter"]})

    def test_reads_retry_timeout_and_503_with_bounded_backoff(self):
        self.http.side_effect = [requests.Timeout(), response({}, 503), response({"data": snapshot()})]
        self.assertEqual(self.api.snapshot(self.now)[0], set(bd.CADENCE))
        self.assertEqual([c.args for c in self.sleep.call_args_list], [(1,), (2,)])

    def test_http_rejection_graphql_error_and_budget_stop_without_leaking_response(self):
        for reply in (response({}, 401), response({}, 429), response({}, 307),
                      response({"errors": [{"message": "private body"}], "data": snapshot()})):
            with self.subTest(status=reply.status_code):
                self.http.reset_mock()
                self.http.return_value = reply
                with self.assertRaises(bd.DistributionError) as caught:
                    self.api.snapshot(self.now)
                self.assertNotIn("private body", str(caught.exception))
                self.http.assert_called_once()
        self.http.reset_mock()
        self.api.remaining = 1
        with self.assertRaises(bd.DistributionError):
            self.api.create("linkedin", ARTICLE, self.due)
        self.http.assert_not_called()

    def test_video_tus_direct_upload_and_public_automatic_short(self):
        def handle(url, *, headers, **kwargs):
            self.assertFalse(kwargs["allow_redirects"])
            if url == "https://uploads.buffer.com/uploads":
                self.assertEqual(headers["Tus-Resumable"], "1.0.0")
                self.assertEqual(headers["Content-Type"], "application/offset+octet-stream")
                self.assertEqual(int(headers["Upload-Length"]), len(VIDEO))
                self.assertEqual(kwargs["data"].read(), VIDEO)
                metadata = {k: base64.b64decode(v).decode() for k, v in
                            (x.split(" ", 1) for x in headers["Upload-Metadata"].split(","))}
                self.assertEqual(metadata, {"filename": ARTICLE.slug + ".mp4", "organizationId": "organization"})
                return response({"type": "video", "status": "ready", "id": "video-file"}, 201)
            self.assertEqual(url, "https://api.buffer.com")
            graph = kwargs["json"]
            self.assertEqual(graph["query"], bd.CREATE)
            payload = graph["variables"]["input"]
            self.assertEqual(payload["assets"], [{"video": {"id": "video-file"}}])
            self.assertEqual(payload["schedulingType"], "automatic")
            self.assertEqual(payload["mode"], "customScheduled")
            self.assertEqual(payload["channelId"], CONFIG["youtube"])
            self.assertEqual(payload["text"], ARTICLE.text("youtube"))
            self.assertEqual(payload["dueAt"], bd.stamp(self.due))
            meta = payload["metadata"]["youtube"]
            self.assertEqual((meta["title"], meta["privacy"], meta["type"]), (ARTICLE.video_title, "public", "short"))
            self.assertTrue(meta["title"].endswith("研报解读 · " + bd.BRAND))
            self.assertTrue(meta["isAiGenerated"])
            self.assertFalse(meta["madeForKids"])
            receipt = post("new", "youtube", dueAt=payload["dueAt"])
            return response({"data": {"createPost": {"__typename": "PostActionSuccess", "post": receipt}}})

        self.http.side_effect = handle
        self.assertEqual(self.api.create("youtube", ARTICLE, self.due)["id"], "new")
        self.render.assert_called_once()
        self.assertEqual(self.http.call_count, 2)

    def test_unready_upload_or_upload_timeout_never_creates_a_post(self):
        for failure in (requests.Timeout(), response({"type": "video", "status": "processing", "id": "file"})):
            self.http.reset_mock()
            self.http.side_effect = [failure]
            with self.assertRaises(bd.DistributionError):
                self.api.create("youtube", ARTICLE, self.due)
            self.http.assert_called_once()
            self.assertEqual(self.http.call_args.args[0], "https://uploads.buffer.com/uploads")

    def test_create_rejection_and_wrong_receipt_are_never_retried(self):
        cases = [{"__typename": "LimitReachedError", "message": "private body"}]
        for change in ({"channelId": "other"}, {"status": "needs_approval"},
                       {"schedulingType": "notification"}, {"dueAt": bd.stamp(self.due + bd.DAY)}):
            cases.append({"__typename": "PostActionSuccess", "post": post("bad", **change)})
        for result in cases:
            self.http.reset_mock()
            self.http.return_value = response({"data": {"createPost": result}})
            with self.assertRaises(bd.DistributionError) as caught:
                self.api.create("twitter", ARTICLE, self.due)
            self.assertNotIn("private body", str(caught.exception))
            self.http.assert_called_once()

    def test_invalid_copy_reports_only_public_reference_and_length_category(self):
        result = {"__typename": "InvalidInputError", "message": "Cannot exceed 280 characters. private body"}
        self.http.return_value = response({"data": {"createPost": result}})
        with self.assertRaises(bd.DistributionError) as caught:
            self.api.create("twitter", ARTICLE, self.due)
        self.assertEqual(str(caught.exception),
                         f"createPost rejected: InvalidInputError (character limit) for {ARTICLE.slug}")
        self.http.assert_called_once()

    def test_dry_run_performs_only_snapshot_and_verifies_once_across_services(self):
        self.http.return_value = response({"data": snapshot()})
        verify = Mock(return_value=True)
        self.assertTrue(bd.distribute(self.api, self.now, [ARTICLE], verify=verify))
        verify.assert_called_once_with(ARTICLE)
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.kwargs["json"]["query"], bd.SNAPSHOT)
        self.render.assert_not_called()

    @staticmethod
    def feed(status="Identified", title="Temporary limits on publishing YouTube Shorts"):
        return (f"<rss><channel><item><title>{title}</title><description>"
                f"&lt;b&gt;Status: {status}&lt;/b&gt; private text"
                "</description></item></channel></rss>").encode()

    @patch.object(bd.requests, "get")
    def test_incident_is_scoped_to_current_organization_and_clears_automatically(self, get):
        def limit(identifier, n):
            return {"id": identifier, "limits": {"scheduledPosts": n}}
        feed = get.return_value.__enter__.return_value
        feed.status_code = 200
        feed.iter_content.return_value = [self.feed()]
        self.http.return_value = response({"data": {"account": {"organizations": [
            limit("other", 999), limit(self.api.org, 10)]}}})
        self.assertTrue(bd.video_restriction_active(self.api))
        self.assertEqual(self.http.call_args.kwargs["json"]["query"], bd.ORGANIZATIONS)
        self.assertNotIn("headers", get.call_args.kwargs)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.http.return_value = response({"data": {"account": {"organizations": [
            limit("other", 10), limit(self.api.org, 999)]}}})
        self.assertFalse(bd.video_restriction_active(self.api))
        self.http.reset_mock()
        feed.iter_content.return_value = [self.feed("Resolved")]
        self.assertFalse(bd.video_restriction_active(self.api))
        feed.iter_content.return_value = [self.feed(title="Unrelated requests")]
        self.assertFalse(bd.video_restriction_active(self.api))
        self.http.assert_not_called()

    @patch.object(bd.requests, "get")
    def test_ambiguous_status_fails_after_one_retry_and_never_trusts_markup(self, get):
        feed = get.return_value.__enter__.return_value
        feed.status_code = 200
        feed.iter_content.side_effect = [[b"<rss/>"], [b"<!DOCTYPE rss>", self.feed()]]
        with self.assertRaisesRegex(bd.DistributionError, "delivery status unavailable"):
            bd.video_restriction_active(self.api)
        self.assertEqual(get.call_count, 2)
        self.sleep.assert_called_once()
        self.http.assert_not_called()
        self.render.assert_not_called()

    def test_restriction_leaves_other_routes_active_without_render_or_false_receipt(self):
        self.http.return_value = response({"data": snapshot()})
        gate = Mock(return_value=True)
        self.assertTrue(bd.distribute(self.api, self.now, [ARTICLE], verify=lambda a: True, video_gate=gate))
        gate.assert_called_once_with(self.api)
        messages = [call.args[0] for call in self.log.call_args_list]
        self.assertTrue(all(any("preview " + s in m for m in messages) for s in ("twitter", "linkedin")))
        self.assertTrue(any("youtube deferred" in m for m in messages))
        self.assertFalse(any("preview youtube" in m or "scheduled youtube" in m for m in messages))
        self.http.return_value = response({"data": snapshot(queue=[post("x"), post("l", "linkedin")])})
        self.assertTrue(bd.distribute(self.api, self.now, [ARTICLE], apply=True,
                                     verify=lambda a: True, video_gate=gate))
        self.assertTrue(all(c.kwargs["json"]["query"] == bd.SNAPSHOT for c in self.http.call_args_list))
        self.render.assert_not_called()

    def test_hold_does_not_hide_delivery_errors_and_unavailable_status_is_not_success(self):
        failed = post("failed", "youtube", "error", dueAt=bd.stamp(self.now - timedelta(hours=12)))
        self.http.return_value = response({"data": snapshot(
            queue=[post("x"), post("l", "linkedin")], history=[failed])})
        self.assertFalse(bd.distribute(self.api, self.now, [ARTICLE], apply=True, video_gate=lambda api: True))
        self.http.return_value = response({"data": snapshot()})
        self.assertFalse(bd.distribute(self.api, self.now, [ARTICLE], verify=lambda a: True,
                                      video_gate=Mock(side_effect=bd.DistributionError("unavailable"))))
        self.render.assert_not_called()

    def test_missing_channel_does_not_block_other_channels_but_marks_failure(self):
        page = snapshot()
        page["channels"] = [row for row in page["channels"] if row["service"] != "youtube"]
        self.http.return_value = response({"data": page})
        self.assertFalse(bd.distribute(self.api, self.now, [ARTICLE], verify=lambda a: True))
        messages = [call.args[0] for call in self.log.call_args_list]
        self.assertTrue(any("preview twitter" in m for m in messages))
        self.assertTrue(any("preview linkedin" in m for m in messages))
        self.assertFalse(any("preview youtube" in m for m in messages))

    def test_failed_short_still_fails_delivery_check_and_is_not_republished(self):
        failed = post("failed", "youtube", "error", dueAt=bd.stamp(self.now))
        self.http.return_value = response({"data": snapshot(
            queue=[post("x"), post("l", "linkedin")], history=[failed])})
        self.assertFalse(bd.distribute(self.api, self.now, [ARTICLE], apply=True, verify=lambda a: True))
        self.http.assert_called_once()
        self.render.assert_not_called()
        self.log.assert_any_call("- youtube scheduled 0, sent over 24h 0, errors 1")

    def test_one_alert_per_failed_attempt_without_suppressing_operational_errors(self):
        queue = [post("x"), post("l", "linkedin"), post("y", "youtube", dueAt=bd.stamp(self.now + bd.DAY))]
        failed = post("private-post-id", "youtube", "error", dueAt=bd.stamp(self.now))
        self.http.return_value = response({"data": snapshot(queue=queue, history=[failed])})
        with tempfile.TemporaryDirectory() as folder:
            ledger, output = Path(folder) / "ledger", Path(folder) / "output"
            self.enterContext(patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}))

            def refill():
                return bd.distribute(self.api, self.now, [ARTICLE], ledger=ledger, apply=True)

            self.assertFalse(refill())
            self.assertEqual(output.read_text(), "save_alerts=true\n")
            self.assertRegex(ledger.read_text(), r"^[a-f0-9]{64}\n$")
            self.assertTrue(refill())
            self.assertEqual(output.read_text(), "save_alerts=true\n")
            self.assertNotIn("private-post-id", str(self.log.call_args_list))
            failed["dueAt"] = bd.stamp(self.now - timedelta(hours=1))
            self.assertFalse(refill())
            page = snapshot(queue=queue, history=[failed])
            page["channels"][0]["isDisconnected"] = True
            self.http.return_value = response({"data": page})
            self.assertFalse(refill())
            self.assertTrue(all(c.kwargs["json"]["query"] == bd.SNAPSHOT for c in self.http.call_args_list))

    def test_preview_does_not_consume_alerts_and_explicit_review_targets_one_attempt(self):
        errors = [(s, post(s, s, "error", dueAt=bd.stamp(self.now))) for s in ("youtube", "twitter")]
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"GITHUB_OUTPUT": ""}):
            ledger = Path(folder) / "ledger"
            review = f"youtube@{self.now:%Y-%m-%dT%H:%M}"
            self.assertFalse(bd.delivery_alerts(errors, ledger=ledger))
            self.assertFalse(ledger.exists())
            with self.assertRaises(bd.DistributionError):
                bd.delivery_alerts(errors, ledger=ledger, acknowledge="unmatched")
            self.assertFalse(bd.delivery_alerts(errors, ledger=ledger, acknowledge=review))
            self.assertFalse(bd.delivery_alerts(errors[:1], ledger=ledger, apply=True))
            self.assertTrue(bd.delivery_alerts(errors, ledger=ledger, apply=True))
            self.assertFalse(bd.delivery_alerts(errors, ledger=ledger, apply=True))

    def test_previous_alert_cannot_mask_bad_readback(self):
        failed = post("failed", "youtube", "error", dueAt=bd.stamp(self.now))
        rows = [failed, post("l", "linkedin")]
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"GITHUB_OUTPUT": ""}):
            ledger = Path(folder) / "ledger"
            bd.delivery_alerts([("youtube", failed)], ledger=ledger, apply=True)
            with patch.object(self.api, "snapshot", return_value=(set(bd.CADENCE), rows)), \
                    patch.object(self.api, "create", return_value=post("missing")) as create:
                self.assertFalse(bd.distribute(self.api, self.now, [ARTICLE], apply=True,
                                               ledger=ledger, verify=lambda a: True))
                create.assert_called_once()

    def test_timeout_after_acceptance_does_not_repeat_mutation_even_on_rerun(self):
        # The other two channels already have this article. The X server commits
        # the write but the client times out, then sees the shortened link on readback.
        queue = [post("y", "youtube"), post("l", "linkedin")]
        writes = []

        def handle(url, *, json, **kwargs):
            if json["query"] == bd.SNAPSHOT:
                return response({"data": snapshot(queue=queue)})
            payload = json["variables"]["input"]
            writes.append(payload)
            queue.append(post("accepted", text=ARTICLE.title + "\n\n短链接", dueAt=payload["dueAt"]))
            raise requests.Timeout("must never log raw body")

        self.http.side_effect = handle
        bd.distribute(self.api, self.now, [ARTICLE], apply=True, verify=lambda a: True)
        self.assertGreaterEqual(self.http.call_count, 3)
        self.assertTrue(bd.distribute(self.api, self.now, [ARTICLE], apply=True, verify=lambda a: True))
        self.assertEqual([w["channelId"] for w in writes], [CONFIG["twitter"]])
        self.assertNotIn("must never log raw body", str(self.log.call_args_list))

    def test_readback_requires_same_article_channel_status_and_automatic_mode(self):
        already = [post("y", "youtube"), post("l", "linkedin")]
        receipt = post("new")
        for changes in (None, {"text": "wrong item"}, {"channelId": CONFIG["linkedin"]},
                        {"status": "needs_approval"}, {"schedulingType": "notification"},
                        {"status": "sent"}, {}):
            with self.subTest(changes=changes):
                rows = already + ([] if changes is None else [{**receipt, **changes}])
                with patch.object(self.api, "snapshot", side_effect=[
                    (set(bd.CADENCE), already), (set(bd.CADENCE), rows)
                ]), patch.object(self.api, "create", return_value=receipt) as create:
                    ok = bd.distribute(self.api, self.now, [ARTICLE], apply=True, verify=lambda a: True)
                    self.assertEqual(ok, changes in ({"status": "sent"}, {}))
                    create.assert_called_once()


if __name__ == "__main__":
    unittest.main()
