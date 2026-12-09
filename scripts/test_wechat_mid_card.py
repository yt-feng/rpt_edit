"""The account-bound mid-article card is separate from report art and the footer."""
from datetime import date
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from build_portal_suite_site import load_blog_draft_articles, sanitize_blog_html, blog_article_fingerprint
import push_portal_translated_to_wechat_drafts as portal
import push_xhs_notes_to_wechat_drafts as xhs
from repair_wechat_draft_images import article_body_images, replace_image
from wechat_image_quality import article_image_rejection

MID = "https://mmbiz.qpic.cn/mmbiz_jpg/middle/0"
TAIL = "https://mmbiz.qpic.cn/mmbiz_jpg/tail/0"
CHART = "https://mmbiz.qpic.cn/mmbiz_jpg/chart/0"
TITLE = "高盛：企业订单与交付周期更新"
FIRST = "样本企业本季度的订单量有所增加。"
LAST = "交付时间仍然没有明显缩短。"


def render(text, *, mid=MID, max_chars=19500):
    return portal.markdown_to_wechat_html(
        text, TITLE, portal.BRAND, {"[[PORTAL_IMAGE_001]]": CHART},
        [{"url": CHART, "alt": "[[PORTAL_IMAGE_001]]"}] if "[[PORTAL_IMAGE_001]]" in text else [],
        "", portal.BOTTOM_DISCLAIMER, TAIL, "Order survey", 1200, max_chars,
        complete_comments=True, mid_image_url=mid,
    )[0]


class MidCardTests(unittest.TestCase):
    def test_card_keeps_comment_with_evidence_and_heading_with_following_paragraph(self):
        markdown = f"**KC解读**　{FIRST}\n\n> **KC评论：** 订单增加可能与一次性补库有关。\n\n## 交付情况\n\n{LAST}"
        content = render(markdown)
        order = [FIRST, "一次性补库", MID, "交付情况", LAST, TAIL]
        self.assertEqual(sorted(content.index(v) for v in order), [content.index(v) for v in order])
        self.assertEqual(portal.wechat_content_images(content), [(MID, portal.MID_IMAGE_ALT), (TAIL, "KC桌面")])
        self.assertEqual(portal.visible_wechat_content_text(content), portal.visible_wechat_content_text(render(markdown, mid="")))

    def test_card_avoids_chart_and_does_not_count_as_body_art_or_cover(self):
        markdown = f"{FIRST}\n\n[[PORTAL_IMAGE_001]]\n\n图中分别给出了去年与今年的交货天数。\n\n{LAST}"
        content = render(markdown)
        self.assertLess(content.index(CHART), content.index("图中分别"))
        self.assertLess(content.index("图中分别"), content.index(MID))
        self.assertLess(content.index(MID), content.index(LAST))
        self.assertEqual([url for url, _ in article_body_images(content)], [CHART])
        with self.assertRaisesRegex(ValueError, "Expected image element was not found"):
            replace_image(content, MID, "https://example.invalid/other", "")
        self.assertEqual(article_image_rejection(Path(portal.MID_IMAGE)), "contact_card")
        expected = {"content": content}
        resized = content.replace(MID, MID[:-1] + "640?wx_fmt=jpeg")
        check = portal.wechat_media_contract_check({"content": resized}, expected)
        self.assertTrue(check["matches"])
        self.assertEqual((check["expected_body_image_count"], check["expected_mid_image_count"],
                          check["expected_trailing_image_count"]), (1, 1, 1))
        self.assertFalse(portal.wechat_media_contract_check({"content": render(markdown, mid="")}, expected)["matches"])

    def test_short_translation_splits_at_sentence_boundary_only(self):
        translated = "**高盛原文译摘**　" + FIRST + LAST
        content = render(translated)
        self.assertLess(content.index(FIRST), content.index(MID))
        self.assertLess(content.index(MID), content.index(LAST))
        self.assertNotIn(MID, render(FIRST))
        self.assertNotIn(MID, render(translated, mid=""))
        self.assertIn(TAIL, render(FIRST))

    def test_placement_uses_only_the_paragraphs_retained_after_compression(self):
        text = "\n\n".join(f"第{i}段运输情况较上周有所变化。" for i in range(20))
        content = render(text, max_chars=2000)
        left, card, right = content.partition(MID)
        self.assertEqual(card, MID)
        self.assertGreater(left.count("运输情况"), 0)
        self.assertGreater(right.count("运输情况"), 0)
        self.assertLess(content.count("运输情况"), 20)
        self.assertLessEqual(len(content), 2000)
        self.assertIn(TAIL, right)

    def test_blog_drops_the_entire_card_before_fingerprinting(self):
        markdown = FIRST + "\n\n" + LAST
        content = render(markdown)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "consulting/261208/draft_payload_01.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"articles": [{"title": TITLE, "content": content}]}))
            article, = load_blog_draft_articles(root, date(2026, 12, 8))
        self.assertNotIn(MID, article["content"])
        self.assertNotIn(portal.MID_IMAGE_ALT, article["content"])
        self.assertIn(TAIL, article["content"])
        self.assertEqual(article["fingerprint"], blog_article_fingerprint(TITLE, sanitize_blog_html(render(markdown, mid=""))))
        self.assertNotIn(MID, sanitize_blog_html(content.replace('data-wechat-only="mid-card"', "")))

    def test_real_builders_preserve_one_source_chart_and_both_cards(self):
        for uploader, filename, status in ((portal, "translated.md", "translation_status.json"),
                                           (xhs, "wechat_article.md", "status.json")):
            with self.subTest(uploader=uploader.__name__), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                report = root / "report"
                assets = report / "assets"
                assets.mkdir(parents=True)
                chart = assets / "source_image_01.png"
                Image.new("RGB", (600, 400), "steelblue").save(chart)
                (report / filename).write_text(f"# {TITLE}\n\n{FIRST}\n\n{LAST}")
                (report / status).write_text(json.dumps({"source_pdf": "GS-orders.pdf", "title": TITLE}))
                (report / "figure_manifest.json").write_text(json.dumps([
                    {"token": "[[PORTAL_IMAGE_001]]", "relative_path": "assets/source_image_01.png"}]))
                args = SimpleNamespace(author=portal.AUTHOR, brand=portal.BRAND, body_hook="", content_source_url="",
                                       disclaimer=portal.BOTTOM_DISCLAIMER, dry_run=True, image_upload_delay_seconds=0,
                                       max_body_chars=1200, max_content_bytes=18000, max_content_chars=19500,
                                       max_inline_images=6, min_inline_images=3, timeout=30)
                built = uploader.build_article(report, 1, args, None, None, root / "out", TAIL, MID)
                content = built["article"]["content"]
                self.assertEqual([a["path"] for a in built["inline_images"]], [str(chart)])
                self.assertEqual(built["body_image_count"], 1)
                self.assertEqual(content.count(MID), 1)
                self.assertEqual(content.count(TAIL), 1)
                self.assertLess(content.index(FIRST), content.index(MID))
                self.assertLess(content.index(MID), content.index(LAST))

    def test_upload_once_per_account_and_optional_asset(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            routes = {root / "one": "kc", root / "two": "tt", root / "three": "kc"}
            args = SimpleNamespace(trailing_image=portal.DEFAULT_TRAILING_IMAGE, dry_run=False,
                                   image_upload_delay_seconds=0, timeout=10)
            mid = root / portal.MID_IMAGE
            mid.parent.mkdir(parents=True)
            (root / portal.DEFAULT_TRAILING_IMAGE).touch()
            credentials = {"kc": ("main", "test"), "tt": ("second", "test")}
            for enabled in (False, True):
                if enabled:
                    mid.touch()
                upload = Mock(side_effect=lambda _, token, path, timeout: f"https://example.invalid/{token}/{path.name}")
                with patch.object(portal, "plan_destinations", return_value=(routes, credentials)):
                    _, targets, _ = portal.prepare_draft_destinations(
                        args, root, list(routes), object(), fetch_token=lambda _, appid, *rest: appid,
                        resolve_asset=lambda path: root / path, upload_image=upload)
                self.assertEqual(upload.call_count, 4 if enabled else 2)
                for account, (token, _) in credentials.items():
                    self.assertIn(f"/{token}/zsxq_img.jpg", targets[account].trailing_image_url)
                    self.assertEqual(targets[account].mid_image_url,
                                     f"https://example.invalid/{token}/zsxq_mid.jpg" if enabled else "")


if __name__ == "__main__":
    unittest.main()
