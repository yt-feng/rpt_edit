"""Exercise balanced groups and interrupted replacement without losing source drafts."""
import copy
from datetime import date
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

import regroup_wechat_drafts as regroup
from push_portal_translated_to_wechat_drafts import WeChatError
from wechat_draft_grouping import account_group_sizes, draft_group_sizes, exact_three_group_sizes


def article(number, *, note=""):
    return {"title": f"Report {number}", "content": f"<p>Current text {number}{note}</p>",
            "thumb_media_id": f"cover-{number}", "author": "Editor", "need_open_comment": 1}


class Checkpoint:
    def __init__(self):
        self.saved = None

    def load(self):
        return copy.deepcopy(self.saved)

    def save(self, state):
        self.saved = copy.deepcopy(state)


class FakeWeChat:
    def __init__(self):
        self.drafts = {}
        self.adds, self.deletes = [], []
        self.lose_add_ack = False
        self.lose_delete_ack = False
        self.bad_readback = False

    def catalog(self, _session, token, _timeout, *, request_attempts=1):
        return [{"media_id": media, "content": {"news_item": copy.deepcopy(rows)}}
                for (account, media), rows in self.drafts.items() if account == token]

    def get(self, _session, token, media, _timeout):
        if (token, media) not in self.drafts:
            raise WeChatError("missing", errcode=40007)
        rows = copy.deepcopy(self.drafts[token, media])
        if self.bad_readback and media.startswith("new-"):
            rows[0]["content"] += "changed"
        return {"news_item": rows}

    def add(self, _session, token, rows, _timeout):
        media = f"new-{len(self.adds)}"
        self.adds.append((token, media))
        self.drafts[token, media] = copy.deepcopy(rows)
        if self.lose_add_ack:
            self.lose_add_ack = False
            raise WeChatError("lost acknowledgement")
        return media

    def delete(self, _session, token, media, _timeout):
        self.deletes.append((token, media))
        del self.drafts[token, media]
        if self.lose_delete_ack:
            self.lose_delete_ack = False
            raise WeChatError("lost acknowledgement")
        return {"errcode": 0}


class GroupingTests(unittest.TestCase):
    def test_current_cover_crops_roundtrip_between_wechat_get_and_add(self):
        crop = {"ratio": "2.35_1", "x1": 0, "y1": 0.25, "x2": 1, "y2": 0.75}
        row = {**article(1), "cover_info": {"crop_percent_list": [crop]}}
        writable = regroup.writable_articles({"news_item": [row]})[0]
        self.assertEqual(writable["pic_crop_235_1"], "0_0.25_1_0.75")
        self.assertEqual(writable["thumb_media_id"], row["thumb_media_id"])

    def test_wechat_image_tag_serialization_preserves_body_layout_and_exact_images(self):
        expected = article(1)
        expected["content"] = '<p>Editor text</p><img style="width:100%" src="https://mmbiz.qpic.cn/image/0?wx_fmt=jpeg">'
        actual = {**expected, "content": expected["content"].replace('jpeg">', 'jpeg"  />')}
        self.assertTrue(regroup.group_matches([actual], [expected]))
        repeated = {**expected, "content": expected["content"].replace('jpeg">', 'jpeg" /  />')}
        self.assertTrue(regroup.group_matches([repeated], [expected]))
        for old, new in [('Editor text', 'Edited text'), ('width:100%', 'width:50%'), ('/image/', '/another-image/')]:
            changed = {**actual, "content": actual["content"].replace(old, new)}
            self.assertFalse(regroup.group_matches([changed], [expected]))

    def test_balanced_sizes_cover_three_groups_and_no_more_than_three_articles(self):
        self.assertEqual([3, 3, 2], draft_group_sizes(8))
        self.assertEqual([3, 3, 2, 2], draft_group_sizes(10))
        self.assertEqual([3, 3, 3], draft_group_sizes(9))
        self.assertEqual([1, 1], draft_group_sizes(2))
        for count in range(100):
            sizes = draft_group_sizes(count)
            self.assertEqual(count, sum(sizes))
            if count:
                self.assertLessEqual(max(sizes), 3)
                self.assertLessEqual(max(sizes) - min(sizes), 1)
                self.assertGreaterEqual(len(sizes), min(count, 3))

    def test_december_cutover_changes_the_default_for_a_full_account(self):
        from wechat_account_routing import wechat_publication_date
        selected = [Path(f"report/{i}") for i in range(10)]
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            routes = dict.fromkeys(selected, "kc")
            def sizes(day):
                return account_group_sizes(selected, routes, output, 3, day)["kc"]
            self.assertEqual(sizes(wechat_publication_date("261201", "institutions")), [3, 3, 2, 2])
            self.assertEqual(sizes(wechat_publication_date("261201", "dropbox")), [3, 3, 4])
            (output / "wechat_draft_summary.json").write_text(json.dumps({"drafts": [
                {"account": "kc", "media_id": "accepted", "article_count": 3, "report_dirs": [str(p) for p in selected[:3]]}]}))
            self.assertEqual(sizes(date(2026, 12, 2)), [3, 3, 4])
        for n in range(100):
            layout = exact_three_group_sizes(n)
            self.assertEqual(sum(layout), n)
            self.assertEqual(len(layout), max(min(n, 3), (n + 7) // 8))
            if n:
                self.assertLessEqual(max(layout) - min(layout), 1)

    def test_existing_accepted_group_boundaries_survive_the_new_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            selected = [Path(f"source/{index:02d}") for index in range(10)]
            routes = dict.fromkeys(selected, "kc")
            (output / "wechat_draft_summary.json").write_text(json.dumps({
                "dry_run": False, "drafts": [{"account": "kc", "media_id": "old-eight", "article_count": 8,
                                             "report_dirs": [str(path) for path in selected[:8]]}],
            }))
            self.assertEqual({"kc": [8, 1, 1]}, account_group_sizes(selected, routes, output, 3))
            routes[selected[-1]] = "tt"
            self.assertEqual({"kc": [8, 1], "tt": [1]}, account_group_sizes(selected, routes, output, 3))


class RegroupTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeWeChat()
        for name in ("get", "add", "delete"):
            self.enterContext(patch.object(regroup, name + "_draft", getattr(self.api, name)))
        self.enterContext(patch.object(regroup, "read_complete_draft_catalog", self.api.catalog))
        self.enterContext(patch.dict(os.environ, {
            "WECHAT_MP_APPID": "kc-app", "WECHAT_MP_APPSECRET": "secret",
            "WECHAT_MP_APPID_TT": "tt-app", "WECHAT_MP_APPSECRET_TT": "secret",
            "WECHAT_MP_APPID_PANKOU": "pankou-app", "WECHAT_MP_APPSECRET_PANKOU": "secret",
        }))
        self.checkpoint = Checkpoint()

    def test_excluded_article_in_replacement_preserves_all_original_drafts(self):
        state = self.fixture({"kc": 8})
        state["accounts"]["kc"]["groups"][-1]["articles"][0]["content"] = "Jefferies"
        with self.assertRaisesRegex(regroup.EditionHeld, "jefferies_report"):
            regroup.apply_account(state, "kc", "kc", None, 60, self.checkpoint, daily_edition=True)
        self.assertEqual(self.api.adds, [])
        self.assertEqual(self.api.deletes, [])

    def fixture(self, counts):
        drafts = []
        for account, count in counts.items():
            for index, start in enumerate(range(0, count, 8)):
                rows = [article(f"{account}-{number}", note=" manually edited") for number in range(start, min(count, start + 8))]
                media = f"{account}-original-{index}"
                self.api.drafts[account, media] = rows
                drafts.append({"account": account, "media_id": media,
                               "articles": [{**row, "content": "archived text"} for row in rows]})
        tokens = dict.fromkeys(counts)
        tokens.update({account: account for account in counts})
        state = {"accounts": regroup.snapshot(drafts, tokens, None, 1)}
        self.checkpoint.save(state)
        return state

    def apply(self, state):
        for account in state["accounts"]:
            regroup.apply_account(state, account, account, None, 1, self.checkpoint)

    def test_current_merged_groups_are_split_and_existing_groups_are_retained(self):
        receipts = []
        live = {}
        for account, sizes in {"kc": [7], "tt": [4, 2], "pankou": [5]}.items():
            rows = [article(f"{account}-{i}") for i in range(sum(sizes))]
            for index, group in enumerate(draft_group_sizes(len(rows))):
                start = sum(draft_group_sizes(len(rows))[:index])
                receipts.append({"account": account, "media_id": f"receipt-{index}", "articles": rows[start:start+group]})
            start = 0
            for index, group in enumerate(sizes):
                media = f"current-{index}"
                live[account, media] = [{**row, "author": "Updated editor"} for row in rows[start:start+group]]
                start += group
        self.api.drafts.update(copy.deepcopy(live))
        self.api.drafts["kc", "unrelated"] = [article("yesterday")]
        tokens = {acct: acct for acct in ("kc", "tt", "pankou")}
        state = {"accounts": regroup.snapshot(receipts, tokens, None, 1, match_current=True)}
        self.assertEqual((self.api.adds, self.api.deletes), ([], []))
        self.assertEqual([[3, 2, 2], [2, 2, 2], [2, 2, 1]],
                         [[len(group["articles"]) for group in target["groups"]] for target in state["accounts"].values()])
        self.checkpoint.save(state)
        self.apply(state)
        operations = list(self.api.adds), list(self.api.deletes)
        self.apply(copy.deepcopy(self.checkpoint.saved))
        self.assertEqual(operations, (self.api.adds, self.api.deletes))
        self.assertIn(("tt", "current-1"), self.api.drafts)
        self.assertEqual(self.api.drafts["kc", "unrelated"], [article("yesterday")])
        for account, target in state["accounts"].items():
            before = [row for (owner, _), articles in live.items() if owner == account for row in articles]
            after = [row for group in target["groups"] for row in self.api.drafts[account, group["media_id"]]]
            self.assertEqual(before, after)

    def test_current_matching_rejects_missing_changed_mixed_and_duplicate_members(self):
        image = '<img src="https://mmbiz.qpic.cn/asset-A/0">'
        original = {**article(1), "content": article(1)["content"] + image}
        receipts = [{"account": "kc", "media_id": "old", "articles": [original]}]
        for candidate in ([], [original, original], [original, article(9)],
                          [{**original, "content": "<p>Edited body</p>" + image}],
                          [{**original, "thumb_media_id": "edited-cover"}],
                          [{**original, "content": original["content"].replace("asset-A", "asset-B")}]):
            with self.subTest(candidate=candidate):
                self.api.drafts = {("kc", "new"): candidate} if candidate else {}
                with self.assertRaises(regroup.CohortMismatch):
                    regroup.snapshot(receipts, {"kc": "kc"}, None, 1, match_current=True)
                self.assertEqual((self.api.adds, self.api.deletes), ([], []))

    def test_current_compliant_layout_keeps_existing_ids_and_private_link(self):
        rows = [article(i) for i in range(5)]
        rows[0]["content_source_url"] = "https://portal.example.invalid/source"
        receipts = [{"account": "kc", "media_id": "old", "articles": rows}]
        with patch.dict(os.environ, {"PORTAL_SITE_URL": "https://private.example.org"}):
            rendered = regroup.materialize_private_article_payload(rows, os.environ["PORTAL_SITE_URL"])
            self.api.drafts = {("kc", f"new-{i}"): group for i, group in enumerate([rendered[:1], rendered[1:3], rendered[3:]])}
            state = {"accounts": regroup.snapshot(receipts, {"kc": "kc"}, None, 1, match_current=True)}
            self.checkpoint.save(state)
            self.apply(state)
        self.assertEqual((self.api.adds, self.api.deletes), ([], []))

    def test_cover_edit_requires_unique_unchanged_title_prose_source_and_multiple_body_images(self):
        images = ''.join(f'<img src="https://mmbiz.qpic.cn/{label}/0" alt="chart">' for label in ("first", "second"))
        source = {**article(1), "content": article(1)["content"] + images, "content_source_url": "https://source.example/page"}
        edited = {**source, "thumb_media_id": "editor-cover", "pic_crop_1_1": "0_0.1_1_0.9"}
        receipts = [{"account": "tt", "media_id": "old", "articles": [source]}]
        tokens = {"tt": "tt"}
        self.api.drafts = {("tt", "merged"): [edited]}
        target = regroup.snapshot(receipts, tokens, None, 1, match_current=True)["tt"]
        self.assertEqual(target["originals"][0]["edited_receipt_covers"], 1)
        self.assertEqual(target["groups"][0]["articles"], [edited])
        for field, replacement in (("title", "Similar title"), ("content", edited["content"] + "new text"),
                                   ("content_source_url", "https://source.example/different"),
                                   ("content", edited["content"].replace("/first/", "/third/"))):
            with self.subTest(field=field):
                self.api.drafts = {("tt", "merged"): [{**edited, field: replacement}]}
                with self.assertRaises(regroup.CohortMismatch):
                    regroup.snapshot(receipts, tokens, None, 1, match_current=True)
        self.api.drafts = {("tt", "merged"): [edited], ("tt", "copied"): [source]}
        with self.assertRaises(regroup.CohortMismatch):
            regroup.snapshot(receipts, tokens, None, 1, match_current=True)
        receipts[0]["articles"].append({**source, "thumb_media_id": "another-cover"})
        with self.assertRaisesRegex(ValueError, "ambiguous_archive"):
            regroup.snapshot(receipts, tokens, None, 1, match_current=True)
        self.assertEqual((self.api.adds, self.api.deletes), ([], []))

    def test_cover_id_missing_from_catalog_uses_fresh_direct_readback(self):
        images = ''.join(f'<img src="https://mmbiz.qpic.cn/{label}/0">' for label in ("first", "second"))
        source = {**article(1), "content": article(1)["content"] + images}
        receipts = [{"account": "tt", "media_id": "old", "articles": [source]}]
        edited = {**source, "thumb_media_id": "live-editor-cover"}
        self.api.drafts["tt", "current"] = [edited]
        no_id = {**edited, "thumb_media_id": "", "thumb_url": "https://mmbiz.qpic.cn/current/0"}
        catalog = [{"media_id": "current", "content": {"news_item": [no_id]}}]
        with patch.object(regroup, "read_complete_draft_catalog", return_value=catalog):
            target = regroup.snapshot(receipts, {"tt": "tt"}, None, 1, match_current=True)["tt"]
            self.assertEqual(target["groups"][0]["articles"], [edited])
            self.api.drafts["tt", "current"] = [{**no_id, "thumb_url": ""}]
            with self.assertRaises(regroup.CohortMismatch) as caught:
                regroup.snapshot(receipts, {"tt": "tt"}, None, 1, match_current=True)
        self.assertEqual(caught.exception.evidence["unresolved_accounts"]["TT与老葛"]["missing_live_covers"], [
            {"group_size": 1, "position": 1, "catalog_cover_url": True, "get_cover_url": False, "get_cover_crops": False}])
        self.assertEqual((self.api.adds, self.api.deletes), ([], []))

    def test_exact_live_cover_upload_resumes_lost_ack_and_preserves_crops(self):
        def png(color):
            buf = io.BytesIO()
            Image.new("RGB", (32, 32), color).save(buf, "PNG")
            return buf.getvalue()
        live = png("red")
        different = regroup.cover_media.image_proof(png("green"))
        expected = regroup.cover_media.image_proof(live)
        images = ''.join(f'<img src="https://mmbiz.qpic.cn/{label}/0">' for label in ("first", "second"))
        source = {**article(1), "content": article(1)["content"] + images}
        receipts = [{"account": "tt", "media_id": "old", "articles": [source, article(2), article(3), article(4)]}]
        actual = {**source, "thumb_media_id": "", "thumb_url": "https://mmbiz.qpic.cn/new-cover/0",
                  "cover_info": {"crop_percent_list": [{"ratio":"1_1", "x1":0.1, "x2":0.9, "y1":0, "y2":1}]}}
        self.api.drafts["tt", "merged"] = [actual, article(2), article(3), article(4)]
        self.enterContext(patch.object(regroup.cover_media, "live_bytes", return_value=live))
        self.enterContext(patch.object(regroup.cover_media, "material_proof",
                                       side_effect=lambda _s, _t, media, _n: expected if media == "new-cover" else different))
        filename = "wechat-live-cover-" + expected["sha256"] + ".png"
        materials = self.enterContext(patch.object(regroup.cover_media, "recent_materials", return_value=[]))
        session = MagicMock()
        target = regroup.snapshot(receipts, {"tt": "tt"}, session, 1, match_current=True)["tt"]
        state = {"accounts": {"tt": target}}
        self.assertEqual(target["live_covers"][actual["thumb_url"]]["status"], "not_started")
        self.assertEqual(session.post.call_count, 0)
        self.checkpoint.save(state)
        session.post.side_effect = ConnectionError("lost upload ACK")
        with self.assertRaises(ConnectionError):
            regroup.apply_account(state, "tt", "tt", session, 1, self.checkpoint)
        self.assertEqual((self.api.adds, self.api.deletes), ([], []))
        self.assertEqual(session.post.call_count, 1)
        with self.assertRaisesRegex(ValueError, "cover_upload_ack_unresolved"):
            regroup.apply_account(copy.deepcopy(self.checkpoint.saved), "tt", "tt", session, 1, self.checkpoint)
        materials.return_value = [{"name": filename, "media_id": "new-cover"}]
        regroup.apply_account(copy.deepcopy(self.checkpoint.saved), "tt", "tt", session, 1, self.checkpoint)
        self.assertEqual(session.post.call_count, 1)
        new = next(row for rows in self.api.drafts.values() for row in rows if row["title"] == source["title"])
        self.assertEqual(new["thumb_media_id"], "new-cover")
        self.assertEqual(new["pic_crop_1_1"], "0.1_0_0.9_1")
        self.assertNotIn(("tt", "merged"), self.api.drafts)

    def test_existing_material_is_admitted_only_after_exact_live_pixel_verification(self):
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), "red").save(buf, "PNG")
        proof = regroup.cover_media.image_proof(buf.getvalue())
        with patch.object(regroup.cover_media, "live_bytes", return_value=buf.getvalue()), \
             patch.object(regroup.cover_media, "material_proof", return_value=proof), \
             patch.object(regroup.cover_media, "recent_materials") as listing:
            current = regroup.cover_media.prepare(None, "tt", {"thumb_url": "https://mmbiz.qpic.cn/a/0"}, "original", 1)
        self.assertEqual((current["status"], current["media_id"]), ("verified", "original"))
        listing.assert_not_called()
        with patch.object(regroup.cover_media, "material_proof", return_value={**proof, "pixels": "different"}):
            with self.assertRaisesRegex(ValueError, "cover_material_changed"):
                regroup.cover_media.ensure_material(current, None, "tt", 1, lambda: self.fail("unexpected write"))

    def test_remaining_three_accounts_are_balanced_and_manual_edits_survive(self):
        state = self.fixture({"kc": 10, "tt": 9, "pankou": 9})
        original = [copy.deepcopy(row) for rows in self.api.drafts.values() for row in rows]
        self.apply(state)
        sizes = {account: sorted(len(rows) for (name, _), rows in self.api.drafts.items() if name == account)
                 for account in state["accounts"]}
        self.assertEqual({"kc": [2, 2, 3, 3], "tt": [3, 3, 3], "pankou": [3, 3, 3]}, sizes)
        self.assertCountEqual(original, [row for rows in self.api.drafts.values() for row in rows])
        operations = len(self.api.adds), len(self.api.deletes)
        self.apply(copy.deepcopy(self.checkpoint.saved))
        self.assertEqual(operations, (len(self.api.adds), len(self.api.deletes)))

    def test_absent_original_is_excluded_from_the_snapshot(self):
        rows = [article(1), article(2)]
        drafts = [{"account": "kc", "media_id": "absent", "articles": rows},
                  {"account": "kc", "media_id": "present", "articles": rows}]
        self.api.drafts["kc", "present"] = rows
        state = {"accounts": regroup.snapshot(drafts, {"kc": "kc"}, None, 1)}
        self.assertEqual(1, len(state["accounts"]["kc"]["unavailable"]))
        self.apply(state)
        self.assertEqual(2, sum(len(rows) for rows in self.api.drafts.values()))

    def edition_setup(self, live):
        self.receipts = []
        self.checkpoints = {}
        self.day = date(2026, 12, 2)
        for (account, media), rows in live.items():
            self.api.drafts[account, media] = copy.deepcopy(rows)
            self.receipts.append(dict(account=account, media_id=media, articles=rows))

    def edition(self, apply=True):
        tokens = {row["account"]: row["account"] for row in self.receipts}
        return regroup.reconcile_daily_edition(self.receipts, tokens, None, self.day, apply, 1,
            lambda key: self.checkpoints.setdefault(key, Checkpoint()))

    def test_edition_keeps_ready_groups_and_balances_accounts_below_minimum(self):
        items = [article(i) for i in range(10)]
        self.edition_setup({("kc","a"):items[:1], ("kc","b"):items[1:3], ("kc","c"):items[3:],
                            ("tt","d"):[article(f"tt-{i}") for i in range(5)],
                            ("pankou","e"):[article(f"p-{i}") for i in range(3)]})
        self.api.drafts["kc","yesterday"] = [article("prior")]
        preview = self.edition(False)
        expected = [[1,2,7], [1,2,2], [1,1,1]]
        self.assertEqual([row["group_sizes"] for row in preview["accounts"]], expected)
        self.assertEqual(self.api.adds, [])
        self.assertEqual(self.api.deletes, [])
        first = self.edition()
        self.assertTrue(first["complete"])
        self.assertEqual([row["group_sizes"] for row in first["accounts"]], expected)
        writes = list(self.api.adds), list(self.api.deletes)
        self.assertTrue(self.edition()["complete"])
        self.assertEqual((self.api.adds, self.api.deletes), writes)
        # A later edit combines the five TT articles under a previously unseen ID.
        groups = [key for key in self.api.drafts if key[0] == "tt"]
        self.api.drafts["tt","manual"] = [a for key in groups for a in self.api.drafts.pop(key)]
        held = self.edition()
        self.assertFalse(held["complete"])
        self.assertEqual(held["accounts"][1]["status"], "held_for_editor")
        self.assertNotIn("error_type", held)
        self.assertIn(("tt","manual"), self.api.drafts)
        self.assertEqual((self.api.adds, self.api.deletes), writes)
        self.assertEqual(self.api.drafts["kc","yesterday"], [article("prior")])
        self.api.drafts["kc","institution"] = [article("late")]
        self.receipts.append(dict(account="kc", media_id="institution", articles=[article("late")]))
        final = self.edition()
        self.assertFalse(final["complete"])
        self.assertEqual(final["accounts"][0]["group_sizes"], [1,2,7,1])
        self.assertEqual(final["accounts"][1]["status"], "held_for_editor")
        self.assertEqual((self.api.adds, self.api.deletes), writes)
        self.assertEqual(sum(row.get("remaining_articles", 0) for row in final["accounts"]), 19)

    def test_edition_does_not_claim_an_unacknowledged_add_even_with_expanded_receipts(self):
        self.edition_setup({("kc","a"):[article(i) for i in range(7)]})
        self.api.lose_add_ack = True
        self.assertFalse(self.edition()["complete"])
        self.assertEqual(len(self.api.adds), 1)
        self.assertEqual(self.api.deletes, [])
        self.api.drafts["kc","b"] = [article("late")]
        self.receipts.append(dict(account="kc", media_id="b", articles=[article("late")]))
        report = self.edition()
        self.assertFalse(report["complete"])
        self.assertEqual(report["accounts"][0]["reason"], "previous_add_owner_unconfirmed")
        self.assertEqual(len(self.api.adds), 1)
        self.assertEqual(self.api.deletes, [])
        self.assertEqual(self.edition()["accounts"], report["accounts"])

    def test_editor_edits_keep_verified_posts_or_hold_without_writes(self):
        rows = [article(i) for i in range(5)]
        for change in ("merged", "new_id", "digest", "author", "cover", "prose"):
            with self.subTest(change=change):
                self.api.drafts.clear()
                self.edition_setup({("kc","a"):rows[:1], ("kc","b"):rows[1:3], ("kc","c"):rows[3:]})
                if change == "merged":
                    self.api.drafts.clear()
                    self.api.drafts["kc","editor"] = copy.deepcopy(rows)
                elif change == "new_id":
                    self.api.drafts["kc","editor"] = self.api.drafts.pop(("kc","a"))
                else:
                    field = {"digest":"digest","author":"author","cover":"thumb_media_id","prose":"content"}[change]
                    self.api.drafts["kc","a"][0][field] = "editorial change"
                live = copy.deepcopy(self.api.drafts)
                for _ in range(2):
                    report = self.edition()
                    row = report["accounts"][0]
                    self.assertEqual(row["status"], "held_for_editor" if change == "merged" else "complete")
                    self.assertEqual(len(row["group_sizes"]), 1 if change == "merged" else 3)
                    self.assertNotIn("error_type", report)
                    self.assertEqual(self.api.drafts, live)
                    self.assertEqual((self.api.adds, self.api.deletes), ([], []))

    def test_partial_draft_presence_preserves_current_layout_and_reports_live_count(self):
        rows = [article(i) for i in range(6)]
        self.edition_setup({("tt","a"):rows[:2], ("tt","b"):rows[2:4], ("tt","c"):rows[4:]})
        self.api.drafts.pop(("tt", "c"))
        self.api.drafts["tt", "copy"] = copy.deepcopy(rows[:2])
        self.api.drafts["tt", "old"] = [article("yesterday")]
        catalog = self.api.catalog(None, "tt", 1)
        self.assertEqual(regroup.edition_draft_sizes(catalog, dict(a=rows[:2], b=rows[2:4], c=rows[4:])), [2, 2])
        self.api.drafts.pop(("tt", "copy"))
        report = self.edition()
        self.assertFalse(report["complete"])
        self.assertNotIn("error_type", report)
        row = report["accounts"][0]
        self.assertEqual(row["reason"], "current_edition_articles_missing_from_drafts")
        self.assertEqual(row["group_sizes"], [2, 2])
        self.assertEqual((self.api.adds, self.api.deletes), ([], []))

    def test_recent_catalog_change_retries_the_read_once(self):
        failure = regroup.DraftCatalogError("catalog_changed_during_scan")
        with patch.object(regroup, "read_complete_draft_catalog", side_effect=[failure, []]) as read, \
                patch.object(regroup.time, "sleep") as sleep:
            self.assertEqual(regroup.read_edition_catalog(None, "kc", 1), [])
        self.assertEqual(read.call_count, 2)
        self.assertTrue(all(call.kwargs == {"request_attempts": 2} for call in read.call_args_list))
        sleep.assert_called_once_with(2)

    def test_scheduled_original_rolls_back_only_own_acknowledged_copies_and_stays_held(self):
        rows = [article(i) for i in range(6)]
        self.edition_setup({("kc","a"):rows[:2], ("kc","b"):rows[2:]})
        live = copy.deepcopy(self.api.drafts)
        denied = []
        def delete(session, token, media, timeout):
            if media == "b":
                denied.append(media)
                raise WeChatError("scheduled", errcode=53407, errmsg="定时发布中，无法删除或修改 rid: hidden")
            return self.api.delete(session, token, media, timeout)
        with patch.object(regroup, "delete_draft", side_effect=delete):
            for _ in range(2):
                row = self.edition()["accounts"][0]
                self.assertEqual((row["status"], row["reason"]), ("held_for_editor","scheduled_original_preserved"))
        self.assertEqual(self.api.drafts, live)
        self.assertEqual(denied, ["b"])
        self.assertEqual(self.api.adds, self.api.deletes)
        self.assertEqual(len(self.api.adds), 2)

    def test_partial_original_deletion_or_editor_change_prevents_copy_cleanup(self):
        for condition in ("partly_deleted", "changed_original", "changed_copy"):
            with self.subTest(condition=condition):
                self.api.drafts.clear()
                self.api.adds.clear()
                self.api.deletes.clear()
                rows = [article(i) for i in range(6)]
                self.edition_setup({("kc","a"):rows[:1], ("kc","b"):rows[1:]})
                def delete(session, token, media, timeout):
                    if media == ("b" if condition == "partly_deleted" else "a"):
                        if condition == "changed_original":
                            self.api.drafts["kc","b"][0]["digest"] = "editor"
                        if condition == "changed_copy":
                            self.api.drafts[self.api.adds[-1]][0]["digest"] = "editor"
                        raise WeChatError("scheduled", errcode=53407, errmsg="定时发布中，无法删除或修改")
                    return self.api.delete(session, token, media, timeout)
                with patch.object(regroup, "delete_draft", side_effect=delete):
                    self.assertEqual(self.edition()["accounts"][0]["reason"], "scheduled_original_cleanup_unverified")
                self.assertTrue(set(self.api.adds).issubset(self.api.drafts))
                self.assertEqual(self.api.deletes, [("kc","a")] if condition == "partly_deleted" else [])
                self.assertEqual(self.edition()["accounts"][0]["status"], "held_for_editor")

    def test_lost_rollback_delete_ack_is_resumed_without_duplicate_deletes(self):
        rows = [article(i) for i in range(5)]
        self.edition_setup({("kc","a"):rows})
        def delete(session, token, media, timeout):
            if media == "a":
                raise WeChatError("scheduled", errcode=53407, errmsg="定时发布中，无法删除或修改")
            return self.api.delete(session, token, media, timeout)
        self.api.lose_delete_ack = True
        with patch.object(regroup, "delete_draft", side_effect=delete):
            self.assertFalse(self.edition()["complete"])
            self.assertEqual(self.edition()["accounts"][0]["reason"], "scheduled_original_preserved")
        self.assertEqual(self.api.drafts, {("kc","a"):rows})
        self.assertEqual(self.api.adds, self.api.deletes)

    def test_only_the_exact_scheduled_delete_error_enables_rollback(self):
        msg = "定时发布中，无法删除或修改"
        for code, text, expected in ((53407,msg,True), (53407,msg + " rid: test",True),
                                     (53407,"other",False), (48001,msg,False), (None,msg,False)):
            self.assertEqual(regroup.scheduled_publication_lock(WeChatError("fixture", errcode=code, errmsg=text)),expected)

    def test_unknown_or_published_content_cannot_be_recreated_or_block_other_accounts(self):
        self.edition_setup({("tt","a"):[article(i) for i in range(4)],
                            ("kc","b"):[article(f"kc-{i}") for i in range(5)]})
        del self.api.drafts["tt","a"]
        report = self.edition()
        self.assertFalse(report["complete"])
        self.assertEqual([r["status"] for r in report["accounts"]], ["held_for_editor", "complete"])
        self.assertNotIn("error_type", report)
        self.assertFalse(any(acct == "tt" for acct, media in self.api.adds))
        self.assertEqual(sorted(len(v) for v in self.api.drafts.values()), [1,2,2])

    def test_lost_add_ack_resumes_from_exact_content_without_resubmitting(self):
        state = self.fixture({"kc": 8})
        self.api.lose_add_ack = True
        with self.assertRaises(WeChatError):
            self.apply(state)
        self.assertEqual(1, len(self.api.adds))
        self.assertEqual([], self.api.deletes)
        self.apply(copy.deepcopy(self.checkpoint.saved))
        self.assertEqual(3, len(self.api.adds))
        self.assertEqual(3, len(self.api.drafts))

    def test_unknown_add_without_any_match_never_submits_again(self):
        state = self.fixture({"kc": 8})
        self.api.lose_add_ack = True
        with self.assertRaises(WeChatError):
            self.apply(state)
        del self.api.drafts[self.api.adds[0]]
        with self.assertRaisesRegex(ValueError, "previous_draft_add_outcome_unresolved"):
            self.apply(copy.deepcopy(self.checkpoint.saved))
        self.assertEqual(1, len(self.api.adds))
        self.assertEqual([], self.api.deletes)

    def test_failed_readback_keeps_every_original(self):
        state = self.fixture({"kc": 8})
        self.api.bad_readback = True
        with self.assertRaisesRegex(ValueError, "replacement_content_changed"):
            self.apply(state)
        self.assertIn(("kc", "kc-original-0"), self.api.drafts)
        self.assertEqual([], self.api.deletes)

    def test_source_edit_before_cleanup_blocks_deletion(self):
        state = self.fixture({"kc": 8})
        self.api.drafts["kc", "kc-original-0"][0]["content"] = "Later editor change"
        with self.assertRaisesRegex(ValueError, "original_content_changed"):
            self.apply(state)
        self.assertEqual([], self.api.deletes)

    def test_lost_delete_ack_is_resolved_by_absence_without_creating_duplicates(self):
        state = self.fixture({"kc": 8})
        self.api.lose_delete_ack = True
        with self.assertRaises(WeChatError):
            self.apply(state)
        self.apply(copy.deepcopy(self.checkpoint.saved))
        self.assertEqual(3, len(self.api.adds))
        self.assertEqual(1, len(self.api.deletes))
        self.assertEqual("complete", self.checkpoint.saved["accounts"]["kc"]["status"])


if __name__ == "__main__":
    unittest.main()
