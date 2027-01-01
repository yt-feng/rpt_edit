"""Offline fixtures for public chronology, discovery links and snapshot isolation."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import portal_latest_reports as latest


NOW = datetime(2026, 3, 20, 1, tzinfo=timezone.utc)
TODAY = NOW.date()
PRIVATE = "DO-NOT-EMIT"


def make(i=1, title="全国汽车消费渠道季度观察", suffix="260319", seen="2026-03-20", **more):
    return {
        "id": f"{i:024x}", "title": title + ("-" + suffix if suffix else ""),
        "first_seen_at_bjt": seen + " 07:08:09 +0800" if seen else "",
        "bank_code": "GS", "date_folder": "260319", "filename": PRIVATE,
        "password_group": PRIVATE, "description": PRIVATE, **more,
    }


def index(*rows, live=lambda _: True, blocked=()):
    return latest.generate({"items": list(rows)}, TODAY, set(blocked), live)


class Chronology(unittest.TestCase):
    def test_verified_original_precedes_a_later_index_copy_without_dropping_a_unique_index(self):
        issue = make(1, title="BofA-Micron (MU.US) DRAM outlook", seen="2026-12-31", suffix="261231",
                     bank_code="BofA", available=True, pdf_archived=False)
        issue["filename"] = issue["title"] + ".pdf"
        archive = dict(issue, id="2"*24, first_seen_at_bjt="2027-01-02 09:00:00 +0800",
                       available=False, pdf_archived=True)
        for key in ("title", "filename"):
            archive[key] = archive[key].replace("BofA-", "BofA Securities-")
        for valid, expected in [(True, issue), (False, archive)]:
            rows = latest.generate({"items": [archive, issue]}, date(2027, 1, 2), set(),
                                   lambda rid: valid or rid != issue["id"])
            self.assertEqual([r["id"] for r in rows], [expected["id"]])
            self.assertEqual(rows[0]["catalog_date"], expected["first_seen_at_bjt"][:10])
            self.assertNotIn("filename", rows[0])

    def test_authoritative_date_then_title_ignores_mtime(self):
        older = make(1, suffix="260315", server_modified="2026-03-21", last_seen_at_bjt="2026-03-20")
        explicit = make(2, suffix="260314", published_at="2026-03-20T10:00:00+08:00")
        title_only = make(3, suffix="260320", server_modified="2025-01-01")
        results = index(older, title_only, explicit)
        self.assertEqual([r["id"] for r in results], [explicit["id"], title_only["id"], older["id"]])
        self.assertEqual(results[0]["title_date"], "2026-03-14")
        self.assertEqual(results[0]["published_date"], "2026-03-20")
        self.assertEqual(results[1]["published_date"], "")
        self.assertEqual(results[1]["catalog_date"], "2026-03-20")
        self.assertEqual(results[1]["institution_slug"], "goldman-sachs")
        self.assertNotIn(PRIVATE, json.dumps(results))

    def test_missing_or_invalid_dates_cannot_be_replaced_by_upload_time(self):
        for suffix in ("", "20260230", "260229", "260321", "250301", "260319-修订稿"):
            self.assertEqual(index(make(suffix=suffix, server_modified="2026-03-20", available=True)), [])
        self.assertEqual(index(make(published_at="2026-03-28")), [])
        self.assertEqual(index(make(published_at="2024-01-02")), [])
        self.assertEqual(index(make(published_at="2026-02-30")), [])
        self.assertEqual(index(make(seen="2026-01-08", available=True)), [])
        self.assertEqual(index(make(seen="2026-03-21")), [])
        self.assertEqual(index(make(title_zh="全国汽车行业年度展望-260310")), [])

    def test_valid_variants_and_two_week_window(self):
        for suffix in ("260307", "20260307", "2026-03-07", "260307.pdf"):
            row, = index(make(suffix=suffix))
            self.assertEqual(row["title_date"], "2026-03-07")
        self.assertEqual(index(make(suffix="260306")), [])
        row, = index(make(suffix="", published_at="2026-03-18"))
        self.assertEqual(row["title_date"], "")
        self.assertEqual(latest.catalog_day(make(seen="", date_folders=["260318", "260312"])), "2026-03-12")
        self.assertEqual(index(make(seen="", date_folders=["260318", "250312"])), [])

    def test_titles_must_be_public_and_meaningful(self):
        for title in ("临时文件名称测试用例", "tmp-document-2026", "AI", "file@sample.invalid", "内部专用行业研究纪要", ""):
            self.assertEqual(index(make(title=title)), [])
        self.assertEqual(index(make(bank_code="JEF")), [])
        self.assertEqual(index(make(id="invalid_id")), [])
        self.assertEqual(index(make(), blocked=[make()["id"]]), [])
        self.assertEqual(index(make(), live=lambda _: False), [])

    def test_duplicate_editions_and_conflicting_ids(self):
        self.assertEqual(len(index(make(1), make(2))), 1)
        self.assertEqual(len(index(make(1), make(2, suffix="260318"))), 2)
        self.assertEqual(len(index(make(1, suffix="", published_at="2026-03-17"),
                                   make(2, suffix="", published_at="2026-03-18"))), 2)
        with self.assertRaises(ValueError):
            index(make(1), make(1, suffix="260317"))


class Links(unittest.TestCase):
    def test_narrow_edition_and_ticker_checks_for_followups(self):
        from portal_reading_pairs import add_comparisons
        for current, older, excluded, focus in (
            ("Aspeed (5274.TWO) BMC 需求", "芯片公司(5274.TWO) AST2700 芯片升级", "芯片公司(5274.TW) 新品预览", "换代"),
            ("深南电路 002916.SZ 资本支出说明", "深南电路 002916.SZ 新投资项目公布", "002917.SZ 投资项目", "扩产"),
            ("内地与香港物业数据监测", "Mainland and Hong Kong property monitor", "香港物业数据监测", "地产"),
            ("电子元件出货统计", "电子零部件出货数据统计", "电子设备年度出货统计", "工作日"),
            ("中国新能源车周报订单", "China NEV weekly orders", "欧洲新能源车周报订单", "交付"),
        ):
            with self.subTest(current=current):
                head = make(1, current)
                old = make(2, older, "250905", "2025-09-06")
                other = make(3, excluded, "250910", "2025-09-11")
                row, = index(head, old, other)
                self.assertEqual(row["related"][0]["title"], old["title"])
                add_comparisons([row])
                self.assertIn(focus, row["comparison"]["question"])
                unrelated = dict(title=current, related=[dict(title=excluded)])
                add_comparisons([unrelated])
                self.assertNotIn("comparison", unrelated)

    def test_specific_old_links_only(self):
        latest_row = make(1, "云服务商 AI 资本开支与投资周期")
        broader = make(2, "行业投资者如何看待人工智能", "251215", "2025-12-17")
        matched = make(3, "北美互联网行业人工智能资本支出展望", "250811", "2025-08-13")
        unrelated = make(4, "全球经济回顾与资本支出预测", "251112", "2025-11-16")
        row, = index(latest_row, broader, matched, unrelated)
        self.assertEqual(row["topic_slug"], "tech-ai-semis")
        self.assertEqual(row["related"], [{"title": matched["title"], "path": f'/reports/{matched["id"]}.html',
                                           "catalog_date": "2025-08-13"}])
        self.assertEqual(index(latest_row, broader, unrelated)[0]["related"], [])
        self.assertEqual(index(latest_row, matched, blocked=[matched["id"]])[0]["related"], [])
        self.assertEqual(index(latest_row, matched, live=lambda rid: rid != matched["id"])[0]["related"], [])

    def test_optional_signal_breaks_only_a_second_link_tie(self):
        head = make(1, "半导体 MATCH 法案设备出口研究")
        first = make(2, "美国芯片 MATCH 法案版本比较", "260110", "2026-01-11")
        second = make(3, "半导体 MATCH 法案供应链影响", "251001", "2025-10-02")
        prior = make(4, "US chip industry analysis of MATCH Act", "250801", "2025-08-02")
        off = make(5, "芯片年度产能与需求展望", "260203", "2026-02-04")
        def generate(ids, live=lambda _:True):
            rows = latest.generate(dict(items=[head,first,second,prior,off]), TODAY, set(), live, set(ids))
            self.assertEqual([r["id"] for r in rows],[head["id"]])
            self.assertNotIn("prior", json.dumps(rows))
            return [r["title"] for r in rows[0]["related"]]
        self.assertEqual(generate([]), [first["title"],second["title"]])
        self.assertEqual(generate([prior["id"],off["id"]]),[first["title"],prior["title"]])
        def outage(rid):
            if rid == prior["id"]:
                raise TimeoutError()
            return True
        self.assertEqual(generate([prior["id"]],outage),[first["title"]])

    def test_recent_evidence_requires_private_schema_day_and_page_proof(self):
        store = Mock()
        def sample(i, view=1, early=1):
            return dict(id=f"{i:024x}",n=1,view=dict(confirmed=view),since_catalog={"0-14":early})
        raw = dict(schema="portal-formal-members-v1",through="2026-03-19",
            privacy=dict(raw_events=False,private_paths=False,account_identifiers=False),
            report_entries_63d=dict(items=[sample(1),sample(2,0),sample(3,1,0)]))
        store.read.return_value = raw
        self.assertEqual(latest.earlier_entries(store,TODAY), {sample(1)["id"]})
        for key, value in (("through","2026-03-01"),("privacy",{}),("schema","old")):
            store.read.return_value = {**raw,key:value}
            self.assertEqual(latest.earlier_entries(store,TODAY),set())
        store.read.side_effect = TimeoutError()
        self.assertEqual(latest.earlier_entries(store,TODAY),set())

    def test_specificity_precedes_question_shape(self):
        for left,right in (("What happened and what next?", "Markets review, what next?"),
                           ("中国股市 2027 年展望和策略更新","China 2027 Outlook - macro conditions"),
                           ("外资年度仓位报告与风险偏好", "股票仓位跟踪与回顾报告")):
            self.assertFalse(latest.signals(make(1,left)) & latest.signals(make(2,right)))
        for left,right in (("中国2027年展望，内需和贸易", "China 2026 Outlook and key drivers"),
                           ("全球大型云厂商融资研究", "Hyperscaler capex and credit"),
                           ("GOAL Positioning update", "跨资产仓位周度调查")):
            self.assertTrue(latest.signals(make(1,left)) & latest.signals(make(2,right)))

    def test_vague_title_requires_verified_edition_and_specific_followup(self):
        from portal_reading_pairs import add_comparisons
        for subject, title in (("china_equity_drawdown","中国股票市场调整后的行业观察"),
                               ("asia_industrial_capex","亚洲制造业资本支出与工业订单追踪")):
            new = make(1, title)
            old = make(2, "A closer look at the cycle", "250801", "2025-08-02")
            catalog = dict(items=[new,old])
            store = Mock()
            store.read.return_value = dict(version=1,items={old["id"]:dict(subject=subject,original=old["title"])})
            item, = index(new,old)
            self.assertFalse(item["related"])
            tags = latest.edition_subjects(store)
            verified = latest.apply_subjects(catalog, tags)
            self.assertTrue(verified)
            item, = index(new,old)
            self.assertTrue(item["related"])
            add_comparisons([item],{},verified)
            self.assertIn("comparison",item)
            self.assertNotIn(subject, json.dumps(item))
            old["title"] += " updated"
            self.assertFalse(latest.apply_subjects(catalog, tags))
            self.assertFalse(index(new,old)[0]["related"])

    def test_subject_company_or_ticker_can_connect_old_research(self):
        for left, right in (
            ("中国互联网企业的人工智能投资研究", "中国互联网行业与 AI 商业模式"),
            ("中国宏观经济房地产市场研究", "中国房地产市场底部与政策回顾"),
            ("英伟达新品发布会要点汇总", "NVIDIA 产品结构和渠道回顾"),
            ("动力电池年度经营观察 6789.HK", "汽车业务深度跟踪 6789.HK"),
            ("美国稀土产业链企业调研纪要", "全球稀土行业进出口年度分析"),
        ):
            new = make(1, left)
            old = make(2, right, "250901", "2025-09-03")
            self.assertEqual(len(index(new, old)[0]["related"]), 1)
            self.assertEqual(index(new, {**old, "bank_code": "JEF"})[0]["related"], [])

    def test_same_old_link_only_once_and_never_future(self):
        first = make(1, "稀土价格与上游供应链月报")
        second = make(2, "美国下游稀土需求行业季报")
        old = make(3, "传统工业稀土长周期回顾", "251201", "2025-12-12")
        rows = index(first, second, old)
        self.assertEqual(sum(len(row["related"]) for row in rows), 1)
        future = make(4, "稀土行业上市企业回顾分析", "280601", "2025-02-05")
        self.assertEqual(index(first, future)[0]["related"], [])

    def test_concurrency_has_a_total_request_budget(self):
        calls = []

        def live(rid):
            calls.append(rid)
            return int(rid, 16) <= 44

        new = [make(i, f"港股公司年度经营渠道观察 {i:04d}.HK") for i in range(1, 51)]
        old = [make(i + 100, f"业务结构历史对照与前景 {i:04d}.HK", "250201", "2025-02-03") for i in range(1, 51)]
        results = index(*new, *old, live=live)
        self.assertEqual(len(results), latest.LIMIT)
        self.assertEqual(len(calls), latest.MAIN_CHECKS + latest.RELATED_CHECKS)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertFalse(any(row["related"] for row in results))


class Refresh(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.previous.return_value = ({}, None, "")
        self.site = Mock()
        self.site.revision.return_value = "revision-a"
        self.site.catalog.return_value = {"items": [make()]}
        self.site.live.return_value = True

    def seed(self):
        latest.refresh(self.store, self.site, NOW)
        value, etag, revision = self.store.save.call_args.args
        self.assertIsNone(etag)
        self.assertEqual(set(value), {"version", "generated_at", "items"})
        self.store.previous.return_value = (value, "old", revision)
        self.store.save.reset_mock()
        self.site.catalog.reset_mock()
        self.site.live.reset_mock()
        return value

    def test_unchanged_source_no_full_fetch_until_heartbeat(self):
        value = self.seed()
        status = latest.refresh(self.store, self.site, NOW + timedelta(hours=1))
        self.assertEqual(status["reused"], "true")
        self.store.save.assert_not_called()
        self.site.catalog.assert_not_called()
        self.site.live.assert_not_called()
        heartbeat = NOW + timedelta(hours=12)
        status = latest.refresh(self.store, self.site, heartbeat)
        self.assertEqual(status["changed"], "false")
        self.assertEqual(self.store.save.call_args.args[0], {**value, "generated_at": latest.iso(heartbeat)})
        self.site.live.assert_called_once()

    def test_revision_without_visible_change_preserves_generation_time(self):
        value = self.seed()
        self.site.revision.return_value = "revision-b"
        latest.refresh(self.store, self.site, NOW + timedelta(hours=1))
        self.assertEqual(self.store.save.call_args.args[:2], (value, "old"))

    def test_no_write_on_failure_or_dry_run(self):
        latest.refresh(self.store, self.site, NOW, check_only=True)
        self.store.save.assert_not_called()
        self.site.revision.side_effect = ["a", "b"]
        with self.assertRaises(RuntimeError):
            latest.refresh(self.store, self.site, NOW)
        self.store.save.assert_not_called()
        self.site.revision.side_effect = None
        self.site.live.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            latest.refresh(self.store, self.site, NOW)
        self.store.save.assert_not_called()

    def test_clock_uses_beijing_date(self):
        self.site.catalog.return_value = {"items": [make(suffix="260321", seen="2026-03-21")]}
        status = latest.refresh(self.store, self.site, NOW.replace(hour=16))
        self.assertEqual(status["active_count"], 1)

    def test_conditional_write_only_targets_latest(self):
        store = object.__new__(latest.LatestStore)
        store.client = Mock()
        store.bucket = "example"
        store.read = Mock(return_value={"items": []})
        for prior, condition in ((None, {"IfNoneMatch": "*"}), ("v1", {"IfMatch": "v1"})):
            store.save({"items": []}, prior, "revision")
            args = store.client.put_object.call_args.kwargs
            self.assertEqual(args["Key"], "_discovery/latest-reports/v1.json")
            self.assertTrue(condition.items() <= args.items())


if __name__ == "__main__":
    unittest.main()
