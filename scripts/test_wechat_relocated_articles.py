"""Verify regrouped drafts using complete account catalogs and exact draft/get readback."""
import copy
import json
import unittest
from unittest.mock import patch

import wechat_relocated_articles as relocated
from test_wechat_media_contract import article as media_article


TOKENS = {"kc": "test-secret-token-kc", "tt": "test-secret-token-tt"}
SESSION = object()


def article(number):
    expected = media_article()
    expected.update(title=f"研究机构：报告数据更新第{number}期",
                    content_source_url=f"https://research.invalid/private-source-{number}",
                    thumb_media_id=f"test-secret-cover-{number}",
                    pic_crop_235_1="0_0.121693_1_0.878307", pic_crop_1_1="0.21875_0_0.78125_1")
    expected["content"] = expected["content"].replace("文章正文", f"文章正文第{number}期")
    return expected


def live(expected):
    actual = copy.deepcopy(expected)
    del actual["pic_crop_235_1"], actual["pic_crop_1_1"]
    actual["cover_info"] = {"crop_percent_list": [
        {"ratio": "2.35_1", "x1": "0", "y1": "0.121693", "x2": "1", "y2": "0.878307"},
        {"ratio": "1_1", "x1": "0.21875", "y1": "0", "x2": "0.78125", "y2": "1"}]}
    return actual


def original(account, number, *articles):
    return {"account": account, "media_id": f"test-secret-draft-{account}-{number}",
            "initially_verified": True, "articles": list(articles)}


def missing(index=1, account="kc"):
    return {"draft_index": index, "account": account, "ok": False, "errcode": 40007}


def catalog_item(number, *articles):
    return {"media_id": f"test-secret-catalog-{number}", "content": {"news_item": list(articles)}}


class RelocatedArticleTests(unittest.TestCase):
    def resolve(self, drafts, rows, catalogs, fresh=None):
        by_token = {TOKENS[account]: items for account, items in catalogs.items()}
        def catalog(session, token, timeout):
            self.assertIs(session, SESSION)
            return by_token[token]
        def readback(session, token, media_id, timeout):
            self.assertIs(session, SESSION)
            owned = {item["media_id"]: item["content"] for item in by_token[token]}
            self.assertIn(media_id, owned)
            return (fresh or {}).get(media_id, owned[media_id])
        before = copy.deepcopy(rows)
        with (patch.object(relocated, "read_complete_draft_catalog", side_effect=catalog) as scanned,
              patch.object(relocated, "get_draft", side_effect=readback) as reread):
            result = relocated.verify_relocated(drafts, rows, SESSION, TOKENS, 20)
        self.assertEqual(rows, before)
        return result, scanned, reread

    def assert_counts(self, drafts, rows, *, articles, groups, moved, direct):
        counts = relocated.delivery_counts(drafts, rows)
        for field, expected in (("verified_article_count", articles), ("verified_draft_count", groups),
                                ("relocated_article_count", moved), ("original_id_verified_article_count", direct)):
            self.assertEqual(counts[field], expected, field)

    def test_reordered_and_mixed_groups_count_current_draft_once(self):
        a, b, c, d, e = (article(n) for n in range(1, 6))
        drafts = [original("kc", 1, a, b), original("kc", 2, c), original("tt", 1, d)]
        rows = [missing(), missing(2), {"draft_index": 3, "account": "tt", "ok": True, "article_count": 1}]
        first = catalog_item(1, live(b), live(e), live(c))
        second = catalog_item(2, live(a))
        result, scanned, reread = self.resolve(drafts, rows, {"kc": [first, second]})
        self.assertTrue(all(row["ok"] for row in result))
        self.assert_counts(drafts, result, articles=4, groups=3, moved=3, direct=1)
        self.assertEqual(relocated.delivery_counts(drafts, result)["verified_draft_counts_by_alias"], {"kc": 2, "tt": 1})
        scanned.assert_called_once_with(SESSION, TOKENS["kc"], 20)
        self.assertEqual({call.args[2] for call in reread.call_args_list}, {first["media_id"], second["media_id"]})
        published = json.dumps(result, ensure_ascii=False)
        for secret in ("test-secret-", "private-source-", "报告数据更新", "文章正文", "mmbiz.qpic.cn"):
            self.assertNotIn(secret, published)

    def test_altered_body_cover_crop_image_source_or_credits_never_certify(self):
        saved = article(1)
        drafts = [original("kc", 1, saved)]
        for field in ("title_only", "prose", "cover", "crop", "inline_image", "source", "editorial"):
            with self.subTest(field=field):
                changed = live(saved)
                if field == "title_only":
                    changed = {"title": saved["title"]}
                elif field == "prose":
                    changed["content"] = changed["content"].replace("文章正文", "另一篇文章")
                elif field == "cover":
                    changed["thumb_media_id"] = "another-cover"
                elif field == "crop":
                    changed["cover_info"]["crop_percent_list"][0]["y1"] = "0"
                elif field == "inline_image":
                    changed["content"] = changed["content"].replace("body-image", "different-image")
                elif field == "source":
                    changed["content_source_url"] = "https://research.invalid/unrelated"
                else:
                    changed["content"] = changed["content"].replace("责编：KC", "删去署名")
                item = catalog_item(1, changed)
                result, _, _ = self.resolve(drafts, [missing()], {"kc": [item]})
                self.assertFalse(result[0]["ok"])
                self.assert_counts(drafts, result, articles=0, groups=0, moved=0, direct=0)

    def test_duplicate_occurrences_ambiguous_in_same_or_different_current_drafts(self):
        saved = article(1)
        drafts = [original("kc", 1, saved)]
        for entries in ([catalog_item(1, live(saved), live(saved))],
                        [catalog_item(1, live(saved)), catalog_item(2, live(saved))]):
            with self.subTest(count=len(entries)):
                result, _, _ = self.resolve(drafts, [missing()], {"kc": entries})
                self.assertFalse(result[0]["ok"])
                self.assert_counts(drafts, result, articles=0, groups=0, moved=0, direct=0)

    def test_partial_group_counts_only_the_individually_verified_article(self):
        a, b, other = (article(n) for n in (1, 2, 3))
        drafts = [original("tt", 1, a, b)]
        group = catalog_item(7, live(other), live(a))
        rows, _, _ = self.resolve(drafts, [missing()], {"tt": [group]})
        self.assertFalse(rows[0]["ok"])
        self.assertEqual(rows[0]["relocation_articles"], ["verified", "not_found"])
        self.assert_counts(drafts, rows, articles=1, groups=1, moved=1, direct=0)

    def test_other_accounts_and_unconfirmed_originals_do_not_supply_evidence(self):
        saved = article(1)
        draft = original("kc", 1, saved)
        catalog = {"kc": [], "tt": [catalog_item(1, live(saved))]}
        result, scanned, _ = self.resolve([draft], [missing()], catalog)
        self.assertFalse(result[0]["ok"])
        scanned.assert_called_once_with(SESSION, TOKENS["kc"], 20)
        draft["initially_verified"] = False
        result, scanned, _ = self.resolve([draft], [missing()], {"kc": [catalog_item(1, live(saved))]})
        self.assertFalse(result[0]["ok"])
        scanned.assert_not_called()

    def test_unknown_api_error_does_not_start_catalog_scan(self):
        drafts = [original("kc", 1, article(1))]
        for code in (None, -1, 48001):
            with self.subTest(code=code):
                result, scanned, reread = self.resolve(drafts, [dict(missing(), errcode=code)], {})
                self.assertFalse(result[0]["ok"])
                scanned.assert_not_called()
                reread.assert_not_called()

    def test_re_read_changed_since_catalog_fails_closed(self):
        saved = article(1)
        drafts = [original("kc", 1, saved)]
        target = catalog_item(1, live(saved))
        changed = live(saved)
        changed["content"] = changed["content"].replace("文章正文", "另一篇文章")
        result, _, reread = self.resolve(drafts, [missing()], {"kc": [target]},
                                         {target["media_id"]: {"news_item": [changed]}})
        reread.assert_called_once_with(SESSION, TOKENS["kc"], target["media_id"], 20)
        self.assertFalse(result[0]["ok"])
        self.assert_counts(drafts, result, articles=0, groups=0, moved=0, direct=0)


if __name__ == "__main__":
    unittest.main()
