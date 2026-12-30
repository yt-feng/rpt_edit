"""Exercise both production uploaders using the bound one-pass reading."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

import push_portal_translated_to_wechat_drafts as portal
import push_xhs_notes_to_wechat_drafts as xhs
import wechat_flash_draft as layout
from wechat_flash_receipt import FORMAT, MODEL, RECEIPT


TITLE = "高盛研报｜三张订单表，为什么只有一家厂商先拿到钱？"
MID = "https://mmbiz.qpic.cn/mmbiz_jpg/middle/0"
FOOT = "https://mmbiz.qpic.cn/mmbiz_jpg/footer/0"
REPORT = "Goldman Sachs Quarterly Orders"


class FlashDraftTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.args = SimpleNamespace(
            brand=portal.BRAND, author=portal.AUTHOR, disclaimer=portal.BOTTOM_DISCLAIMER,
            max_body_chars=1200, max_content_chars=19500, max_content_bytes=18000,
            content_source_url="", timeout=4, dry_run=True, image_upload_delay_seconds=0,
            trailing_image=portal.DEFAULT_TRAILING_IMAGE,
        )

    def fixture(self, count, title=TITLE, sections=4):
        report = self.root / f"report-{count}"
        (report / "assets").mkdir(parents=True)
        rows = []
        for n in range(1, count + 1):
            buf = BytesIO()
            Image.new("RGB", (320, 150), (n * 50, 100, 150)).save(buf, "PNG")
            b = buf.getvalue()
            digest = sha256(b).hexdigest()
            name = f"assets/flash_{digest}.png"
            (report / name).write_bytes(b)
            rows.append(dict(path=name, source_sha256=digest, token=f"[[FIG{n}]]"))
        lines = ["# " + title, "订单的交付节奏让高盛重新估算了三家公司。"]
        for n in range(1, sections + 1):
            lines.extend([f"## 第{n}份订单", "订单结算日期比预期提前了两个月。" * 30 + f"段尾{n}。"])
            if n <= count:
                lines.append(f"[[FIG{count + 1 - n}]]")
        article = "\n\n".join(lines) + "\n"
        (report / RECEIPT).write_text(json.dumps({
            "format": FORMAT, "model": MODEL, "source_text_sha256": "a" * 64, "source_id": "b" * 64,
            "title": title, "markdown": article, "markdown_sha256": sha256(article.encode()).hexdigest(), "figures": rows,
        }))
        binding = {}
        for name in ("wechat_article.md", "source_clean.md", "translated.md"):
            data = article if name == "wechat_article.md" else "旧版机构译文应独立保留。"
            (report / name).write_text(data)
            binding[name] = sha256(data.encode()).hexdigest()
        status = dict(source_pdf=REPORT + ".pdf", wechat_edition_files=binding)
        for name in ("status.json", "translation_status.json"):
            (report / name).write_text(json.dumps(status))
        return report, article, rows

    def test_renderable_model_text_survives_markdown_variations(self):
        from wechat_flash_format import from_markdown
        from wechat_flash_draft import article_blocks
        for first in ("**机构研报：经营时间**", "机构研报：经营时间", "### 机构研报：经营时间"):
            result = from_markdown(first + "\n\n正文有 [[一般文字]]。\n### 正在变化的数字\n段落正文。\n## 空的小节", [])
            self.assertTrue(result.startswith("# 机构研报：经营时间"))
            self.assertIn(("p", "正文有 [[一般文字]]。"), article_blocks(result, 0))
        ready = from_markdown("这是一整段正文。", [], fallback_title="本期研报")
        self.assertEqual([s for k,s in article_blocks(ready, 0) if k=="p"], ["这是一整段正文。"])

    def test_long_reading_fits_by_removing_decoration_without_changing_editorial_content(self):
        directory, markdown, rows = self.fixture(3, sections=8)
        args = (directory, 1, self.args, None, None, self.root / "output", FOOT, MID)
        full = xhs.build_article(*args)["article"]
        minimal = layout.minimal_layout(full["content"])
        self.assertLess(len(minimal.encode()), len(full["content"].encode()) - 500)
        self.assertIn('style="margin:0 0 16px"', full["content"])
        self.args.max_content_bytes = len(minimal.encode())
        self.args.max_content_chars = len(minimal)
        for producer in (xhs, portal):
            result = producer.build_article(*args)
            small = result["article"]
            self.assertEqual(small["content"], minimal)
            self.assertEqual(portal.visible_wechat_content_text(minimal),
                             portal.visible_wechat_content_text(full["content"]))
            self.assertEqual(result["source_image_sha256"], [r["source_sha256"] for r in rows])
            self.assertEqual(portal.wechat_content_images(minimal), portal.wechat_content_images(full["content"]))
            self.assertEqual(minimal.count("<h2>"), 8)
            self.assertEqual(minimal.count("max-width:100%"), 5)
            self.assertEqual(minimal, layout.minimal_layout(minimal))
            self.assertIn(markdown.strip().splitlines()[-1], minimal)
            self.assertIn(REPORT, minimal)
            self.assertTrue(portal.summarize_draft_get_response(
                portal.dry_run_draft_response([small]), 1, [full])["ok"])
        self.args.max_content_bytes -= 1
        with self.assertRaisesRegex(layout.CompleteLayoutTooLarge, "exceeds"):
            xhs.build_article(*args)
        self.args.max_content_bytes += 100
        self.args.max_content_chars -= 1
        with self.assertRaisesRegex(layout.CompleteLayoutTooLarge, "exceeds"):
            portal.build_article(*args)

    def test_style_lookalikes_in_text_and_escaped_attributes_are_unchanged(self):
        text = 'Literal style="margin:6px" &lt;p style="test"&gt; &amp; **exact**'
        tag = '<img src="https://example.invalid/a?x=&amp;y=1" alt="style=&quot;test&quot;" style="margin:1px">'
        html = layout.minimal_layout('<p style="margin:1px">' + text + '</p>' + tag)
        self.assertIn('<p>' + text + '</p>', html)
        self.assertIn('alt="style=&quot;test&quot;"', html)
        self.assertIn('src="https://example.invalid/a?x=&amp;y=1"', html)

    def test_normal_entrypoints_preserve_all_text_bound_figures_and_both_cards(self):
        for count in (0, 1, 2, 3):
            directory, markdown, rows = self.fixture(count)
            for module in (portal, xhs):
                with self.subTest(count=count, uploader=module.__name__):
                    result = module.build_article(directory, 1, self.args, None, None, self.root / "output", FOOT, MID)
                    article = result["article"]
                    self.assertEqual(article["title"], TITLE)
                    self.assertEqual(result["source_image_sha256"], [r["source_sha256"] for r in rows])
                    html = article["content"]
                    for para in markdown.splitlines():
                        if para and not para.startswith(("#", "[[")):
                            self.assertIn(para, html)
                    self.assertNotIn("[[", html)
                    self.assertNotIn("Original report:", html)
                    self.assertIn("本期研报　" + REPORT, html)
                    self.assertIn("撰稿：", html)
                    expected = [r["url"] for r in reversed(result["inline_images"])]
                    actual = portal.wechat_content_images(html)
                    self.assertEqual([src for src, _ in actual if src not in (MID, FOOT)], expected)
                    self.assertEqual([alt for src, alt in actual if src in (MID, FOOT)], [layout.MID_ALT, "KC桌面"])
                    self.assertLess(html.index("段尾2。"), html.index(MID))
                    self.assertLess(html.index(MID), html.index("段尾4。"))
                    self.assertLess(html.index("段尾4。"), html.index(FOOT))
                    readback = portal.dry_run_draft_response([article])
                    returned = readback["news_item"][0]
                    returned["content"] = html.replace('data-kc-flash="1"', "")
                    with patch.object(portal, "get_draft", return_value=readback):
                        verified = portal.verify_draft_get(object(), "token", "media", 10, 1, [article])
                    self.assertTrue(verified["ok"], verified)
                    media = verified["media_contract"][0]
                    self.assertEqual(media["expected_body_image_count"], count)
                    self.assertEqual(media["expected_mid_image_count"], 1)
                    self.assertEqual(media["expected_trailing_image_count"], 1)
                    returned["content"] = html.replace(MID, FOOT)
                    self.assertFalse(portal.summarize_draft_get_response(readback, 1, [article])["ok"])
                    mid_tag = portal.image_html(MID, layout.MID_ALT)
                    returned["content"] = html.replace(mid_tag, "").replace("段尾1。", "段尾1。" + mid_tag)
                    shifted = portal.summarize_draft_get_response(readback, 1, [article])
                    self.assertTrue(shifted["matches_editorial_contract"])
                    self.assertFalse(shifted["media_contract"][0]["matches_image_positions"])
                    returned["content"] = html.replace("段尾4。", "")
                    self.assertFalse(portal.summarize_draft_get_response(readback, 1, [article])["ok"])

    def test_api_title_uses_a_complete_finding_and_readback_uses_the_sent_title(self):
        title = "摩根士丹利：阿拉斯加航空2027年每股收益预期比市场低17%，它却在此时给出增持"
        expected = "摩根士丹利：阿拉斯加航空2027年每股收益预期比市场低17%"
        directory, _, _ = self.fixture(1, title=title)
        for module in (portal, xhs):
            item = module.build_article(directory, 1, self.args, None, None, self.root / "output", FOOT, MID)
            self.assertEqual(item["article"]["title"], expected)
            self.assertEqual(item["wechat_title"], expected)
            self.assertEqual(item["raw_title"], title)
            self.assertIn(title, item["article"]["content"])
            articles = [item["article"]]
            response = portal.dry_run_draft_response(articles)
            self.assertTrue(portal.summarize_draft_get_response(response, 1, articles)["ok"])
            response["news_item"][0]["title"] = title
            self.assertFalse(portal.summarize_draft_get_response(response, 1, articles)["ok"])

    def test_shortening_preserves_conditions_date_ranges_and_number_groups(self):
        examples = [
            ("高盛：限制中国出口的草案若落地，ASML明年少赚的那笔钱可能只有它自己估的几分之一",
             "高盛：出口草案可能怎样影响ASML"),
            ("摩根士丹利：猎鹰9号退役前，美国2027至2028年将缺55次发射",
             "摩根士丹利：猎鹰9号退役前，美国2027–28年将缺55次发射"),
            ("摩根士丹利：双环传动人形机器人减速器月订单达4,000万元，2027年收入目标却只敢看到5亿元",
             "摩根士丹利：双环传动人形机器人减速器月订单达4,000万元"),
        ]
        for title, expected in examples:
            with self.subTest(title=title):
                result = layout.draft_title("# " + title + "\n\n## 出口草案可能怎样影响ASML")
                self.assertEqual(result, expected)
                self.assertLessEqual(len(result), 32)

    def test_two_section_report_keeps_both_cards_without_exhibits(self):
        directory, markdown, _ = self.fixture(0, sections=2)
        for module in (portal, xhs):
            result = module.build_article(directory, 1, self.args, None, None, self.root / "output", FOOT, MID)
            html = result["article"]["content"]
            self.assertLess(html.index("段尾1。"), html.index(MID))
            self.assertLess(html.index(MID), html.index("第2份订单"))
            self.assertLess(html.index("段尾2。"), html.index(FOOT))
            self.assertTrue(portal.summarize_draft_get_response(
                portal.dry_run_draft_response([result["article"]]), 1, [result["article"]])["ok"])

    def test_batch_commands_save_verified_dry_run_with_both_cards(self):
        fixture, _, rows = self.fixture(2)
        batch = self.root / "batch" / "261210"
        batch.mkdir(parents=True)
        report = fixture.rename(batch / fixture.name)
        def materialized(path):
            return report / rows[0 if "mid" in path else 1]["path"]
        for module, source_arg in ((xhs, "--dropbox-output-root"), (portal, "--translated-root")):
            output = self.root / module.__name__
            argv = ["test", source_arg, str(batch.parent), "--output-root", str(output), "--dry-run"]
            with patch.object(module, "resolve_repo_asset_path", side_effect=materialized), patch.object(sys, "argv", argv):
                self.assertEqual(module.main(), 0)
            summary = json.loads((output / batch.name / "wechat_draft_summary.json").read_bytes())
            verified = summary["drafts"][0]["draft_get"]
            self.assertTrue(verified["dry_run"] and verified["ok"], verified)
            self.assertEqual(verified["media_contract"][0]["expected_mid_image_count"], 1)
            self.assertEqual(summary["articles"][0]["source_image_count"], 2)

    def test_selected_originals_are_bound_to_bytes_and_markdown(self):
        directory, markdown, rows = self.fixture(2)
        selected = [r["source_sha256"] for r in rows]
        self.assertTrue(layout.source_selection_matches(directory, selected, ["unused"] + selected))
        self.assertFalse(layout.source_selection_matches(directory, selected[::-1], selected))
        self.assertFalse(layout.source_selection_matches(directory, selected, selected[:1]))
        with self.assertRaises(ValueError):
            layout.bound_reading(directory, markdown.rstrip())
        (directory / rows[1]["path"]).write_bytes(b"replacement")
        with self.assertRaises(ValueError):
            layout.bound_reading(directory, markdown)
        with self.assertRaises(ValueError):
            layout.article_blocks(markdown.replace("[[FIG2]]", "[[FIG1]]"), 2)

    def test_guard_blocks_individual_article_in_both_uploaders(self):
        directory, article, _ = self.fixture(0)
        statefile = directory / "status.json"
        status = json.loads(statefile.read_bytes())
        for state, declared_hash, expected in (
            ("blocked", sha256(article.encode()).hexdigest(), "wechat_flash_guard_blocked"),
            ("unavailable", sha256(article.encode()).hexdigest(), "wechat_flash_guard_unavailable"),
            ("passed", "bad", "wechat_flash_guard_unbound"),
            ("passed", sha256(article.encode()).hexdigest(), ""),
        ):
            status["wechat_flash_guard"] = dict(state=state, markdown_sha256=declared_hash)
            statefile.write_text(json.dumps(status))
            for get_meta, get_blocked in (
                (xhs.xhs_article_title_metadata, xhs.hard_blocked_xhs_title_record),
                (portal.translated_article_title_metadata, portal.hard_blocked_portal_title_record),
            ):
                record = get_blocked(get_meta(directory))
                self.assertEqual((record or {}).get("skip_reason", ""), expected)

    def test_target_account_uploads_each_banner_once(self):
        dirs = [self.fixture(c)[0] for c in (0, 1, 2)]
        routes = dict(zip(dirs, ("first", "first", "second")))
        credentials = {key: (key, "secret") for key in routes.values()}
        calls = []
        def upload(_session, account, path, _timeout):
            calls.append((account, path))
            return f"https://mmbiz.qpic.cn/{account}/{path.name}"
        with patch.object(portal, "plan_destinations", return_value=(routes, credentials)):
            _routes, dest, footer = portal.prepare_draft_destinations(
                self.args, self.root, dirs, object(), fetch_token=lambda _s, appid, *_: appid,
                resolve_asset=Path, upload_image=upload)
        self.assertEqual(footer.name, "zsxq_img.jpg")
        for account in credentials:
            self.assertEqual([path.name for acc, path in calls if acc == account], ["zsxq_img.jpg", "zsxq_mid.jpg"])
            self.assertEqual(dest[account].image_args(), tuple(
                f"https://mmbiz.qpic.cn/{account}/{name}" for name in ["zsxq_img.jpg", "zsxq_mid.jpg"]))


if __name__ == "__main__":
    unittest.main()
