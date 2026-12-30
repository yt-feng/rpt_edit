"""Small synthetic contracts for the independent discovery job."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import portal_recent_guides as g


NOW = datetime(2026, 3, 20, tzinfo=timezone.utc)
HOT = "hot:" + "f" * 16
UID = "upload-" + "0" * 32
RID = "1" * 24
OTHER = "2" * 24
TITLE = "研究机构年度中国股市展望与盈利假设"
PRIVATE = "secret-variable-do-not-emit"


def receipt(repair=False, days=1):
    return {
        "version": 1, "upload_id": UID, "completed_at": g.iso(NOW - timedelta(days=days)),
        "kind": "catalog-report" if repair else "hot-report",
        "status": "completed", "target_source": "catalog" if repair else "hot",
        "target_id": RID if repair else HOT, "uploaded_by": PRIVATE,
        "result": {"item": {"id": RID if repair else HOT, "filename": PRIVATE},
                   "repair_kind": "text_only", "hot_report": {"id": HOT, "title": PRIVATE}},
    }


def catalog(*extra):
    return {"items": [{"id": RID, "title_zh": TITLE, "bank_code": "GS",
                       "date_folder": "2026-03-18", "filename": PRIVATE, "description": PRIVATE},
                      *extra]}


def manual():
    return {"id": HOT, "title_cn": TITLE, "source": "hot", "institution": "高盛", "date": "2026-01-01",
            "filename": PRIVATE, "description": PRIVATE, "upload_id": UID, "uploaded_by": PRIVATE,
            "origin_source": "manual", "origin_report_id": HOT, "size_bytes": 123, "retention_state": "active",
            "archive_reasons": ["manual_upload"]}


def pdf(_):
    return {"ContentLength": 123, "Metadata": {"upload_id": UID, "report_id": HOT}}


def one(repair=False, **change):
    inputs = dict(events=[g.completed(receipt(repair), UID, NOW)], catalog=catalog() if repair else {"items": []},
                  public_hot={HOT: manual()}, read=lambda _: None if repair else manual(), head=pdf,
                  live=lambda _: True, floor=set())
    return g.generate(**{**inputs, **change})


class Eligibility(unittest.TestCase):
    def test_only_bound_completed_records_in_window(self):
        for field, val in (("status", "uploading"), ("target_id", "missing"), ("kind", "contact-report"),
                           ("target_source", "contact"), ("upload_id", "wrong"),
                           ("completed_at", "broken"), ("completed_at", "2026-03-19T11:00:00")):
            self.assertIsNone(g.completed({**receipt(), field: val}, UID, NOW))
        for days in (-1, 28, 29):
            self.assertIsNone(g.completed(receipt(days=days), UID, NOW))
        self.assertEqual(g.completed(receipt(days=27), UID, NOW).hot, HOT)
        row = receipt(True)
        row["result"]["repair_kind"] = "replacement"
        self.assertIsNone(g.completed(row, UID, NOW))

    def test_manual_metadata_and_object_must_agree(self):
        for field, val in (("retention_state", "removed"), ("origin_report_id", "missing"),
                           ("archive_reasons", ["successful_download"]), ("source", "catalog"),
                           ("upload_id", "not-mine"), ("size_bytes", 10), ("title_cn", "changed")):
            self.assertEqual(one(read=lambda _: {**manual(), field: val}), [])
        self.assertEqual(one(head=lambda _: None), [])
        self.assertEqual(one(public_hot={}), [])
        self.assertEqual(one(read=lambda _: None), [])
        self.assertEqual(one(public_hot={HOT: {**manual(), "institution": "JEF"}}), [])

    def test_only_public_fields_and_gated_link_for_manual_only(self):
        row, = one()
        self.assertEqual(row["path"], "/doc.html?id=hot%3A" + "f" * 16)
        self.assertEqual((row["report_id"], row["published_date"]), ("", ""))
        self.assertEqual((row["institution_slug"], row["topic_slug"]), ("goldman-sachs", "equity-strategy"))
        self.assertNotIn(PRIVATE, json.dumps(row))
        self.assertNotIn(UID, json.dumps(row))

    def test_repairs_cannot_resurrect_retired_or_noncanonical_pages(self):
        self.assertEqual(one(True, floor={RID}), [])
        self.assertEqual(one(True, catalog={"items": []}), [])
        self.assertEqual(one(True, live=lambda _: False), [])
        self.assertEqual(one(True, catalog={**catalog(), "retired_report_ids": [RID]}), [])
        self.assertEqual(one(True, read=lambda _: manual()), [])
        row, = one(True, public_hot={})
        self.assertEqual(row["path"], f"/reports/{RID}.html")
        self.assertEqual(row["published_date"], "")
        self.assertEqual(row["added_at"], receipt()["completed_at"])
        self.assertNotIn(PRIVATE, json.dumps(row))

    def test_autodownload_alone_is_never_sufficient(self):
        metadata = {**manual(), "origin_report_id": RID, "origin_source": "catalog",
                    "archive_reasons": ["successful_download"]}
        self.assertEqual(one(True, read=lambda _: metadata), [])
        metadata["archive_reasons"].append("text_only_upload")
        self.assertEqual(one(True, read=lambda _: metadata)[0]["report_id"], RID)
        self.assertEqual(one(True, events=[]), [])

    def test_dedupe_and_related_canonical_links(self):
        events = [g.completed(receipt(), UID, NOW), g.Event(NOW, UID, "hot:" + "a" * 16, "")]
        second = {**manual(), "id": events[1].hot, "origin_report_id": events[1].hot}
        hot = {HOT: manual(), events[1].hot: second}
        alternative = {"id": OTHER, "title": "中国股市展望与指数估值比较", "published_at": "2026-01-01"}
        result = one(events=events, catalog=catalog(alternative), public_hot=hot,
                     read=lambda key: second if events[1].hot[4:] in key else manual(),
                     head=lambda key: {**pdf(key), "Metadata": {"report_id": events[1].hot if events[1].hot[4:] in key else HOT,
                                                               "upload_id": UID}})
        row, = result
        self.assertEqual(row["report_id"], RID)
        self.assertEqual(row["id"], events[1].hot)
        self.assertEqual(row["related"], [{"title": alternative["title"], "path": f"/reports/{OTHER}.html"}])
        self.assertEqual(one(True, catalog=catalog(alternative), live=lambda rid: rid == RID)[0]["related"], [])
        self.assertEqual(one(catalog=catalog({**alternative, "title": TITLE})), [])

    def test_china_research_keeps_its_market_across_review_and_outlook(self):
        other = [
            {"id": f"{i:024x}", "title": title, "published_at": "2026-01-01"}
            for i, title in enumerate(("美国股市展望与盈利假设", "日本股票市场回顾",
                                       "亚洲股市展望与指数估值比较", "中国策略年度手机市场回顾",
                                       "中国银行业在美国的股票市场展望",
                                       "中国股市年度回顾和行业轮动"), start=1)
        ]
        row, = one(True, catalog=catalog(*other))
        self.assertEqual([link["title"] for link in row["related"]], [other[-1]["title"]])
        g.add_comparisons([row])
        self.assertIn("盈利预测", row["comparison"]["note"])
        row, = one(True, catalog=catalog(*other[:-1]))
        self.assertEqual(row["related"], [])

    def test_unsuitable_or_unrecognised_title_has_no_generic_filler(self):
        for title in ("tmp-1234567.pdf", "AI 短剧", "年度经济报告汇编第一辑", "内存与长周期的供需变化<bad>",
                      "半导体封装研究报告 user@example.org", "https://example.org/通胀长期观察"):
            item = {**manual(), "title_cn": title}
            self.assertEqual(one(public_hot={HOT: item}, read=lambda _: item), [])

    def test_live_unknown_topic_gets_a_plain_reference_only(self):
        title = "区域机场客运与航线结构年度观察"
        data = {"items": [{"id": RID, "title": title, "published_at": "2025-12-18"}]}
        row, = one(True, catalog=data)
        self.assertEqual((row["title"], row["published_date"]), (title, "2025-12-18"))
        self.assertEqual((row["question"], row["guide"], row["topic_slug"], row["related"]), ("", "", "", []))
        self.assertEqual(one(True, catalog=data, live=lambda _: False), [])
        self.assertEqual(one(True, catalog={"items": [{"id": RID, "title": "tmp_2025.pdf"}]}), [])

    def test_expired_copy_never_links_to_deleted_file(self):
        metadata = {**manual(), "origin_report_id": RID, "origin_source": "catalog", "retention_state": "deleted",
                    "archive_reasons": ["text_only_upload"]}
        row, = one(True, read=lambda _: metadata)
        self.assertEqual(row["path"], f"/reports/{RID}.html")
        self.assertEqual(one(True, read=lambda _: metadata, live=lambda _: False), [])
        self.assertEqual(one(read=lambda _: {**manual(), "retention_state": "deleted"}), [])

    def test_question_uses_only_scope_and_dates_in_the_title(self):
        for title, included in (
            ("功率半导体研究报告 CPU 需求观察", "CPU"),
            ("云端资本支出与 AI 收入到 2031 年展望", "2031"),
            ("中国股市 2030 年盈利展望", "2030"),
            ("全球股票市场 2024 年经验复盘", "2024"),
            ("新兴市场美元债 10s30s 期限观察", "美元"),
            ("先进封装 CoWoS 与 WoW 和 CPO 比较", "WoW"),
        ):
            row, = one(True, catalog={"items": [{"id": RID, "title_zh": title}]})
            self.assertIn(included, row["question"])
            self.assertFalse(row["published_date"])

    def test_distinct_reading_questions(self):
        questions = set()
        for title in ("功率半导体市场的上下游研究", "全球股票投资者的年度经验与教训", "先进封装新思路与创新项目",
                      "美元债券 10s30s 期限利差观察", "云服务商 AI 资本支出和投资周期分析", TITLE):
            row, = one(True, catalog={"items": [{"id": RID, "title_zh": title}]})
            self.assertTrue(row["question"].endswith("？"))
            self.assertGreater(len(row["guide"]), 40)
            self.assertIn(row["topic_slug"], g.TOPICS)
            questions.add(row["question"])
        self.assertEqual(len(questions), 6)


class Publication(unittest.TestCase):
    def test_live_report_validation(self):
        url = "https://example.org/reports/sample.html"
        page = g.ReportPage()
        page.feed(f'<link rel="canonical" href="{url}"><body data-page="seo-report" data-report-id="{RID}" data-source="catalog">')
        self.assertTrue(page.valid(RID, url, ""))
        self.assertFalse(page.valid(OTHER, url, ""))
        self.assertFalse(page.valid(RID, url + "/", ""))
        self.assertFalse(page.valid(RID, url, "noindex"))
        page.feed('<meta name="robots" content="noindex,follow">')
        self.assertFalse(page.valid(RID, url, ""))

    def test_no_rewrite_before_heartbeat_expiration_or_changes(self):
        store, site = Mock(), Mock()
        store.document.return_value = (None, None)
        store.events.return_value = [g.completed(receipt(True, days=3), UID, NOW)]
        store.read.return_value = None
        site.catalog.return_value = catalog()
        site.live.return_value = True
        g.refresh(store, site, NOW, check_only=True)
        store.put.assert_not_called()
        status = g.refresh(store, site, NOW)
        self.assertEqual((status["active_count"], status["recent_count"]), (1, 0))
        value, etag = store.put.call_args[0]
        self.assertIsNone(etag)
        store.document.return_value = (value, "previous")
        store.put.reset_mock()
        g.refresh(store, site, NOW + timedelta(minutes=30))
        store.put.assert_not_called()
        g.refresh(store, site, NOW + g.HEARTBEAT)
        self.assertEqual(store.put.call_args[0][1], "previous")
        store.put.reset_mock()
        site.catalog.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            g.refresh(store, site, NOW)
        store.put.assert_not_called()
        store.events.return_value = []
        g.refresh(store, site, NOW)
        self.assertEqual(store.put.call_args[0][0]["items"], [])

    def test_stale_index_is_not_republished_and_public_limit_is_observed(self):
        store = object.__new__(g.Storage)
        items = [{"id": f"hot:{i:016x}"} for i in range(501)]
        store.read = Mock(return_value={"items": items, "version": 2, "stale_marker": ""})
        store.head = Mock(return_value=None)
        visible = store.public_hot()
        self.assertEqual(len(visible), 500)
        self.assertNotIn(items[-1]["id"], visible)
        store.head.return_value = {"Metadata": {"generation": "a" * 16}}
        with self.assertRaises(ValueError):
            store.public_hot()

    @patch.object(g.time, "sleep")
    def test_wait_for_matching_storage_generation_before_publication(self, pause):
        store = object.__new__(g.Storage)
        store.head = Mock(return_value={"Metadata": {"generation": "next"}})
        old = {"items": [], "version": 2, "stale_marker": "generation:old"}
        new = {"items": [manual()], "version": 2, "stale_marker": "generation:next"}
        store.read = Mock(side_effect=[old, old, new])
        site = Mock()
        site.get.return_value.status_code = 200
        self.assertEqual(g.current_hot(store, site, False), {HOT: manual()})
        self.assertEqual(store.head.call_count, 3)
        self.assertEqual(pause.call_count, 2)
        site.get.assert_called_once_with("/api/hot-reports?limit=1")
        site.get.return_value.json.assert_not_called()

    @patch.object(g.time, "sleep")
    def test_persistent_generation_drift_keeps_last_good_copy_without_renewal(self, pause):
        store, site = Mock(), Mock()
        store.document.return_value = ({"items": [{"id": HOT}]}, "previous")
        store.events.return_value = [g.completed(receipt(), UID, NOW)]
        store.public_hot.side_effect = g.IndexRepairPending("pending")
        site.get.return_value.status_code = 503
        with self.assertRaises(g.IndexRepairPending):
            g.refresh(store, site, NOW)
        self.assertEqual(sum(call.args[0] for call in pause.call_args_list), 60)
        self.assertEqual(store.public_hot.call_count, 6)
        site.get.assert_called_once()
        store.put.assert_not_called()
        site.catalog.assert_not_called()
        site.add_readings.assert_not_called()

    @patch.object(g.time, "sleep")
    def test_checks_never_request_repairs_and_other_errors_still_fail_fast(self, pause):
        store, site = Mock(), Mock()
        for error, check in ((g.IndexRepairPending(), True), (ValueError(), False), (TimeoutError(), False)):
            store.public_hot.side_effect = error
            with self.assertRaises(type(error)):
                g.current_hot(store, site, check)
        site.get.assert_not_called()
        site.get.return_value.status_code = 403
        store.public_hot.side_effect = g.IndexRepairPending()
        with self.assertRaisesRegex(ValueError, "list unavailable"):
            g.current_hot(store, site, False)
        pause.assert_not_called()
        store.put.assert_not_called()

    def test_storage_write_scope_and_conflict_guards(self):
        store = object.__new__(g.Storage)
        store.client, store.bucket = Mock(), "placeholder"
        store.read = Mock(return_value={"items": []})
        for etag, expected in ((None, {"IfNoneMatch": "*"}), ("old", {"IfMatch": "old"})):
            store.put({"items": []}, etag)
            opts = store.client.put_object.call_args[1]
            self.assertEqual(opts["Key"], "_discovery/recent-guides/v1.json")
            self.assertTrue(expected.items() <= opts.items())
        with self.assertRaises(ValueError):
            store.document("_hot-reports/pdfs/never.pdf")


if __name__ == "__main__":
    unittest.main()
