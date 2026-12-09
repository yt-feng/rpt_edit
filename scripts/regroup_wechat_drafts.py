#!/usr/bin/env python3
"""Regroup receipt-bound drafts using their current content and durable private checkpoints."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from difflib import SequenceMatcher
import hashlib
import html
import io
import json
import os
import re
import time
from pathlib import Path

import requests

import wechat_regroup_cover as cover_media
from delete_wechat_drafts import delete_draft
from private_workflow_handoff import build_r2_client, r2_bucket
from push_portal_translated_to_wechat_drafts import (
    WeChatError, add_draft, draft_news_items, get_draft, get_stable_access_token,
    COVER_CROP_FIELDS, expected_cover_crops, materialize_private_article_payload,
    visible_wechat_content_text, wechat_content_images, wechat_image_url_identity,
)
from repair_wechat_draft_images import (
    DraftCatalogError, MANAGED_IMG_RE, WECHAT_DRAFT_WRITABLE_FIELDS, read_complete_draft_catalog,
)
from verify_existing_wechat_drafts import load_drafts
from wechat_account_routing import parse_source_date
from wechat_jefferies import SKIP_REASON, draft_article_reason, jefferies_wechat_report_reason
from wechat_accounts import ACCOUNT_NAMES, account_credentials, draft_account, draft_tokens
from wechat_draft_grouping import (
    balanced_draft_groups, DEFAULT_ARTICLES_PER_DRAFT, MIN_DRAFTS_PER_ACCOUNT,
    exact_three_enabled, exact_three_group_sizes,
)

FIELDS = (*WECHAT_DRAFT_WRITABLE_FIELDS, "article_type", "show_cover_pic", "pic_crop_235_1", "pic_crop_1_1")
MAX_STATE_BYTES = 16 * 1024 * 1024
EDITOR_HOLD_REASONS = {
    SKIP_REASON,
    "current_edition_has_editor_created_draft",
    "current_edition_has_edited_or_ambiguous_articles",
    "editor_changed_current_draft",
    "current_edition_articles_missing_from_drafts",
    "scheduled_original_preserved",
}


def markup_difference(actual, expected):
    safe = {"amp;", "&amp;", "<p><br></p>", "<p><br/></p>", "<div>", "</div>", "\n", " ", "<br/>", "<br>", "  /"}
    changes = []
    for operation, a, b, c, d in SequenceMatcher(None, expected, actual, autojunk=False).get_opcodes():
        if operation == "equal":
            continue
        before, after = expected[a:b], actual[c:d]
        changes.append({"operation": operation, "before_length": len(before), "after_length": len(after),
                        **({"before": before} if before in safe else {}),
                        **({"after": after} if after in safe else {})})
    return {"equal_after_html_unescape": html.unescape(actual) == html.unescape(expected), "markup_changes": changes[:20]}


class ContentMismatch(ValueError):
    def __init__(self, actual, expected):
        super().__init__("replacement_content_changed")
        self.differences = [
            {"article": index, "field": field,
             "actual_type": type(row.get(field)).__name__, "expected_type": type(reference.get(field)).__name__,
             "actual_length": len(str(row.get(field, ""))), "expected_length": len(str(reference.get(field, ""))),
             "actual_sha256": fingerprint(row.get(field)), "expected_sha256": fingerprint(reference.get(field)),
             **(markup_difference(row[field], reference[field]) if field == "content" else {}),
             **({"actual": row.get(field), "expected": reference.get(field)}
                if field in {"need_open_comment", "only_fans_can_comment", "show_cover_pic"} else {})}
            for index, (row, reference) in enumerate(zip(actual, expected))
            for field in FIELDS if row.get(field) != reference.get(field)
        ]


def require(condition, category):
    if not condition:
        raise ValueError(category)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def fingerprint(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def writable_articles(data, covers=None, session=None, timeout=60):
    articles = draft_news_items(data)
    require(bool(articles) and len(articles) <= 9, "invalid_live_article_count")
    result = []
    for article in articles:
        require(article.get("article_type", "news") == "news", "unsupported_article_type")
        if not article.get("thumb_media_id") and covers and article.get("thumb_url") in covers:
            proof = covers[article["thumb_url"]]
            image = cover_media.live_bytes(session, article["thumb_url"], timeout)
            require(hashlib.sha256(image).hexdigest() == proof["sha256"], "live_cover_changed_since_snapshot")
            material = proof["media_id"] if proof["status"] == "verified" else "regroup-live-cover-" + proof["sha256"]
            article = {**article, "thumb_media_id": material}
        require(all(isinstance(article.get(key), str) and article[key].strip()
                    for key in ("title", "content", "thumb_media_id")), "incomplete_live_article")
        writable = {key: article[key] for key in FIELDS if key in article}
        # GET exposes editable crop rectangles in cover_info, while ADD takes
        # separate coordinate strings. Preserve the live crop of each article.
        info = article.get("cover_info") or {}
        for field, ratio in COVER_CROP_FIELDS:
            rectangles = [row for row in info.get("crop_percent_list", []) if row.get("ratio") == ratio]
            require(len(rectangles) <= 1, "ambiguous_live_cover_crop")
            if rectangles:
                writable[field] = "_".join(str(rectangles[0].get(key)) for key in ("x1", "y1", "x2", "y2"))
        expected_cover_crops(writable)
        result.append(writable)
    return result


def canonical_image_content(content):
    """WeChat may serialize the same void image tag as <img ...  />."""
    return MANAGED_IMG_RE.sub(lambda match: re.sub(r"[\s/]*>$", ">", match.group(0)), content)


def group_matches(actual, expected):
    if len(actual) != len(expected):
        return False
    for row, reference in zip(actual, expected):
        for field in FIELDS:
            # WeChat may supply defaults for flags that were absent in a request.
            default = 0 if field in {"need_open_comment", "only_fans_can_comment", "show_cover_pic"} else ""
            if field == "article_type":
                default = "news"
            if field == "content":
                if canonical_image_content(row.get(field, "")) != canonical_image_content(reference.get(field, "")):
                    return False
                continue
            if row.get(field, default) != reference.get(field, default):
                return False
    return True


class PrivateCheckpoint:
    def __init__(self, client, bucket, key):
        self.client, self.bucket, self.key = client, bucket, key
        self.version = None

    def load(self):
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self.key)
        except Exception as error:
            code = str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        with response["Body"] as body:
            raw = body.read(MAX_STATE_BYTES + 1)
        require(0 < len(raw) <= MAX_STATE_BYTES and response.get("ETag"), "invalid_private_checkpoint")
        require(hashlib.sha256(raw).hexdigest() == response.get("Metadata", {}).get("sha256"),
                "private_checkpoint_digest_mismatch")
        self.version = response["ETag"]
        return json.loads(raw)

    def save(self, state):
        raw = encoded(state)
        require(len(raw) <= MAX_STATE_BYTES, "private_checkpoint_too_large")
        condition = {"IfMatch": self.version} if self.version else {"IfNoneMatch": "*"}
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=self.key, Body=raw, ContentType="application/json",
                CacheControl="private, no-store", Metadata={"sha256": hashlib.sha256(raw).hexdigest()}, **condition,
            )
        except Exception as error:
            status = getattr(error, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
            require(status not in {409, 412}, "regroup_checkpoint_changed")
            # A lost write acknowledgement is resolved by durable readback.
            require(self.load() == state, "regroup_checkpoint_write_unresolved")
            return
        require(self.load() == state, "regroup_checkpoint_readback_mismatch")


def source_drafts(root, publication_date, *, require_full_readback=False, day_offset=None):
    summaries = list(root.rglob("wechat_draft_summary.json"))
    require(bool(summaries), "source_summary_missing")
    for path in summaries:
        summary = json.loads(path.read_text())
        published_on = parse_source_date(summary.get("date_folder", ""))
        offset = int(summary.get("source") == "xhs_notes/dropbox") if day_offset is None else day_offset
        require(type(offset) is int and offset in (0, 1), "invalid_regroup_publication_offset")
        published_on += timedelta(days=offset)
        require(published_on == publication_date, "source_publication_date_mismatch")
        require(summary.get("status") == "verified" and summary.get("dry_run") is False
                and summary.get("publish") is False, "source_is_not_a_verified_draft_upload")
        require(all(row.get("status") == "verified" and not row.get("publish_id")
                    for row in summary.get("drafts", [])), "source_draft_is_not_verified")
    if require_full_readback:
        require(len(summaries) == 1, "receipt_bundle_requires_one_summary_per_artifact")
        rows = load_drafts(root, with_acceptance=True)
        require(all(row["initially_verified"] for row in rows), "source_draft_initial_readback_not_verified")
        return rows
    return load_drafts(root)


def bundled_source_drafts(root, receipts, publication_date, primary, *, daily_edition=False):
    require(isinstance(receipts, list) and (bool(receipts) if daily_edition else 2 <= len(receipts) <= 4)
            and receipts[0].get("run_id") == str(primary), "invalid_regroup_receipt_bundle")
    seen_runs = set()
    seen_drafts = {}
    drafts = []
    for row in sorted(receipts, key=lambda receipt: receipt["run_id"]):
        run_id = row.get("run_id")
        require(isinstance(run_id, str) and re.fullmatch(r"[1-9][0-9]{0,19}", run_id) and run_id not in seen_runs,
                "invalid_regroup_bundle_run_id")
        seen_runs.add(run_id)
        for draft in source_drafts(root / run_id, publication_date, require_full_readback=True,
                                   day_offset=row.get("day_offset") if daily_edition else None):
            identity = (draft_account(draft), draft["media_id"])
            proof = fingerprint(draft["articles"])
            if daily_edition and seen_drafts.get(identity) == proof:
                continue
            require(identity not in seen_drafts, "overlapping_regroup_source_drafts")
            seen_drafts[identity] = proof
            drafts.append(draft)
    return drafts


class CohortMismatch(ValueError):
    def __init__(self, account, reason, evidence):
        super().__init__(reason)
        self.account = account
        self.evidence = evidence


def article_identity(article):
    content = article.get("content", "")
    return {
        "prose": visible_wechat_content_text(content),
        "cover": article.get("thumb_media_id", ""),
        "images": [wechat_image_url_identity(url) or url for url, _ in wechat_content_images(content)],
        "source": html.unescape(str(article.get("content_source_url") or "")).strip(),
    }


def cover_independent_key(article, identity):
    return article.get("title"), identity["prose"], tuple(identity["images"]), identity["source"]


def matched_current_drafts(account, receipts, catalog, session, token, timeout, covers):
    expected = {}
    titles = {}
    cover_edit_keys = {}
    for draft in receipts:
        articles = materialize_private_article_payload(draft["articles"], os.environ.get("PORTAL_SITE_URL", ""))
        for article in articles:
            identity = article_identity(article)
            require(identity["prose"] and identity["cover"] and all(identity["images"]), "incomplete_source_identity")
            key = fingerprint(identity)
            require(key not in expected, "duplicate_archived_article_identity")
            expected[key] = identity
            titles.setdefault(article["title"], []).append(identity)
            body_images = {wechat_image_url_identity(url) for url, alt in wechat_content_images(article["content"])
                           if alt != "KC桌面"}
            if len(body_images - {""}) >= 2:
                canonical = cover_independent_key(article, identity)
                require(canonical not in cover_edit_keys, "ambiguous_archive_with_edited_cover")
                cover_edit_keys[canonical] = key
    found = Counter()
    originals = []
    differences = Counter()
    mixed = False
    missing_covers = []
    for row in catalog:
        current = draft_news_items(row)
        coverless = [index for index, article in enumerate(current)
                     if not article.get("thumb_media_id")
                     and cover_independent_key(article, article_identity(article)) in cover_edit_keys]
        detail = None
        if coverless:
            detail = get_draft(session, token, row["media_id"], timeout)
            observed = draft_news_items(detail)
            require(len(observed) == len(current) and all(
                cover_independent_key(a, article_identity(a)) == cover_independent_key(b, article_identity(b))
                and (not a.get("thumb_media_id") or a.get("thumb_media_id") == b.get("thumb_media_id"))
                for a, b in zip(current, observed)), "current_draft_changed_during_snapshot")
            for index in coverless:
                item = observed[index]
                if not item.get("thumb_media_id") and item.get("thumb_url"):
                    url = item["thumb_url"]
                    canonical = cover_independent_key(item, article_identity(item))
                    proof = covers.get(url)
                    if proof is None:
                        proof = cover_media.prepare(session, token, item, expected[cover_edit_keys[canonical]]["cover"], timeout)
                        covers[url] = proof
                    observed[index] = {**item, "thumb_media_id": proof["media_id"] or "regroup-live-cover-" + proof["sha256"]}
                elif not item.get("thumb_media_id"):
                    missing_covers.append({"group_size": len(observed), "position": index + 1,
                                           "catalog_cover_url": bool(current[index].get("thumb_url")),
                                           "get_cover_url": bool(observed[index].get("thumb_url")),
                                           "get_cover_crops": bool(observed[index].get("cover_info"))})
            current = observed
        keys = []
        matches = []
        cover_edits = 0
        for article in current:
            identity = article_identity(article)
            key = fingerprint(identity)
            keys.append(key)
            if key in expected:
                matches.append(key)
            else:
                canonical = cover_independent_key(article, identity)
                if identity["cover"] and canonical in cover_edit_keys:
                    matches.append(cover_edit_keys[canonical])
                    cover_edits += 1
                    continue
                for candidate in titles.get(article.get("title"), []):
                    fields = ",".join(field for field in identity if candidate[field] != identity[field])
                    differences[fields] += 1
        found.update(matches)
        if not matches:
            continue
        if len(keys) != len(matches):
            mixed = True
            continue
        articles = writable_articles(detail if detail is not None else get_draft(session, token, row["media_id"], timeout),
                                     covers, session, timeout)
        require([fingerprint(article_identity(article)) for article in articles] == keys
                and [a["title"] for a in articles] == [a["title"] for a in current],
                "current_draft_changed_during_snapshot")
        originals.append({"media_id": row["media_id"], "articles": articles, "status": "present",
                          "edited_receipt_covers": cover_edits})
    if mixed or set(found) != set(expected) or any(count != 1 for count in found.values()):
        raise CohortMismatch(account, "current_articles_not_uniquely_bound", {
            "expected": len(expected), "matched": len(found), "duplicate": sum(count > 1 for count in found.values()),
            "mixed_group": mixed, "same_title_different_fields": dict(differences),
            "missing_live_covers": missing_covers,
        })
    return originals


class EditionHeld(ValueError):
    """The editor owns the current layout or a scheduled original must be preserved."""

    def __init__(self, reason, group_sizes=None):
        super().__init__(reason)
        self.group_sizes = group_sizes


def snapshot(drafts, tokens, session, timeout, *, match_current=False, daily_edition=False,
             trusted_groups=None, catalogs=None):
    accounts = {}
    mismatches = {}
    for account in dict.fromkeys(draft_account(row) for row in drafts):
        token = tokens[account]
        catalog = catalogs[account] if catalogs is not None else read_complete_draft_catalog(session, token, timeout)
        live_ids = {row["media_id"] for row in catalog}
        originals = []
        covers = {}
        receipts = [row for row in drafts if draft_account(row) == account]
        if any(jefferies_wechat_report_reason(Path(path).name) for row in receipts for path in row.get("report_dirs", [])):
            raise EditionHeld(SKIP_REASON)
        missing = [{"media_id": row["media_id"], "article_count": len(row["articles"])}
                   for row in receipts if row["media_id"] not in live_ids]
        if match_current:
            try:
                originals = matched_current_drafts(account, receipts, catalog, session, token, timeout, covers)
            except CohortMismatch as error:
                if trusted_groups is not None:
                    evidence = error.evidence
                    if evidence["mixed_group"] or evidence["duplicate"] or evidence["same_title_different_fields"]:
                        raise EditionHeld("current_edition_has_edited_or_ambiguous_articles") from None
                    for media in live_ids.intersection(trusted_groups):
                        current = writable_articles(get_draft(session, token, media, timeout), covers, session, timeout)
                        if not group_matches(current, trusted_groups[media]):
                            raise EditionHeld("editor_changed_current_draft") from None
                mismatches[account] = error.evidence
                continue
        else:
            for draft in receipts:
                if draft["media_id"] in live_ids:
                    articles = writable_articles(get_draft(session, token, draft["media_id"], timeout))
                    originals.append({"media_id": draft["media_id"], "articles": articles, "status": "present"})
        if trusted_groups is not None:
            for original in originals:
                expected_group = trusted_groups.get(original["media_id"])
                if expected_group is None:
                    raise EditionHeld("current_edition_has_editor_created_draft")
                if not group_matches(original["articles"], expected_group):
                    raise EditionHeld("editor_changed_current_draft")
        all_articles = [article for original in originals for article in original["articles"]]
        require(len({fingerprint(article) for article in all_articles}) == len(all_articles), "duplicate_source_articles")
        groups = []
        sizes = [len(row["articles"]) for row in originals]
        compliant = (len(sizes) >= min(len(all_articles), MIN_DRAFTS_PER_ACCOUNT)
                     and all(size <= DEFAULT_ARTICLES_PER_DRAFT for size in sizes))
        if daily_edition:
            expected_sizes = exact_three_group_sizes(len(all_articles))
            if sorted(sizes) == expected_sizes:
                layout = [row["articles"] for row in originals]
            else:
                layout, offset = [], 0
                for size in expected_sizes:
                    layout.append(all_articles[offset:offset + size])
                    offset += size
        else:
            layout = [row["articles"] for row in originals] if match_current and compliant else balanced_draft_groups(all_articles)
        for articles in layout:
            existing = [row["media_id"] for row in originals if group_matches(row["articles"], articles)]
            require(len(existing) <= 1, "ambiguous_original_group")
            groups.append({"articles": articles, "status": "accepted" if existing else "not_started",
                           "media_id": existing[0] if existing else ""})
        accounts[account] = {
            "account_fingerprint": hashlib.sha256(account_credentials(account)[0].encode()).hexdigest(),
            "originals": originals, "unavailable": missing, "groups": groups,
            "baseline_ids": sorted(live_ids), "status": "planned", "live_covers": covers,
        }
    if mismatches:
        account = next(iter(mismatches))
        raise CohortMismatch(account, "current_articles_not_uniquely_bound", {
            "unresolved_accounts": {ACCOUNT_NAMES[key]: evidence for key, evidence in mismatches.items()},
            "matched_accounts": {ACCOUNT_NAMES[key]: [len(row["articles"]) for row in target["originals"]]
                                 for key, target in accounts.items()},
        })
    return accounts


def check_group(session, token, group, timeout, covers=None):
    actual = writable_articles(get_draft(session, token, group["media_id"], timeout), covers, session, timeout)
    if not group_matches(actual, group["articles"]):
        raise ContentMismatch(actual, group["articles"])


def recover_pending_group(session, token, account, group, timeout):
    matches = [row["media_id"] for row in read_complete_draft_catalog(session, token, timeout)
               if row["media_id"] not in account["baseline_ids"]
               and group_matches(writable_articles(row), group["articles"])]
    require(len(matches) == 1, "previous_draft_add_outcome_unresolved")
    group.update(media_id=matches[0], status="accepted")


def scheduled_publication_lock(error):
    return (isinstance(error, WeChatError) and error.errcode == 53407
            and isinstance(error.errmsg, str) and error.errmsg.startswith("定时发布中，无法删除或修改"))


def finish_scheduled_hold(state, account, token, session, timeout, checkpoint):
    target = state["accounts"][account]
    # Roll back only IDs positively returned from our own draft/add. A catalog
    # match after a lost add acknowledgement does not establish ownership.
    originals = target["originals"]
    copies = [g for g in target["groups"] if g["media_id"] not in target["baseline_ids"]]
    def held(reason):
        target.update(status="held_for_editor", hold_reason=reason)
        checkpoint.save(state)
        raise EditionHeld(reason)

    def verify_originals():
        for row in originals:
            check_group(session, token, row, timeout, target.get("live_covers", {}))

    if (any(row["status"] != "present" for row in originals)
            or len({g["media_id"] for g in copies}) != len(copies)
            or any(g.get("created_by_edition") is not True or g["status"] not in
                   {"verified", "rollback_delete_in_flight", "rolled_back"} for g in copies)):
        held("scheduled_original_cleanup_unverified")
    try:
        verify_originals()
        for group in copies:
            if group["status"] == "verified":
                check_group(session, token, group, timeout, target.get("live_covers", {}))
    except (ValueError, WeChatError):
        held("scheduled_original_cleanup_unverified")
    for group in copies:
        if group["status"] == "rolled_back":
            continue
        try:
            verify_originals()
        except (ValueError, WeChatError):
            held("scheduled_original_cleanup_unverified")
        try:
            check_group(session, token, group, timeout, target.get("live_covers", {}))
        except WeChatError as error:
            if error.errcode != 40007 or group["status"] != "rollback_delete_in_flight":
                held("scheduled_original_cleanup_unverified")
        except ValueError:
            held("scheduled_original_cleanup_unverified")
        else:
            group["status"] = "rollback_delete_in_flight"
            checkpoint.save(state)
            try:
                delete_draft(session, token, group["media_id"], timeout)
            except WeChatError as error:
                if error.errcode is None:
                    raise  # Reconcile an uncertain acknowledgement on the next run.
                held("scheduled_original_cleanup_unverified")
            try:
                get_draft(session, token, group["media_id"], timeout)
            except WeChatError as error:
                if error.errcode != 40007:
                    held("scheduled_original_cleanup_unverified")
            else:
                held("scheduled_original_cleanup_unverified")
        group["status"] = "rolled_back"
        checkpoint.save(state)
    held("scheduled_original_preserved")


def apply_account(state, account, token, session, timeout, checkpoint, *, daily_edition=False):
    target = state["accounts"][account]
    # Keep historical drafts intact. Regrouping requires exact article
    # conservation and may not create a fresh copy of an excluded article.
    if any(draft_article_reason(article) for group in target["groups"]
           if group["status"] in {"not_started", "add_in_flight"} for article in group["articles"]):
        raise EditionHeld(SKIP_REASON)
    covers = target.get("live_covers", {})
    def bind_verified_materials():
        for proof in covers.values():
            if proof["status"] == "verified":
                marker = "regroup-live-cover-" + proof["sha256"]
                for group in [*target["originals"], *target["groups"]]:
                    for article in group["articles"]:
                        if article["thumb_media_id"] == marker:
                            article["thumb_media_id"] = proof["media_id"]
    bind_verified_materials()
    check_originals(target, session, token, timeout)
    for proof in covers.values():
        cover_media.ensure_material(proof, session, token, timeout, lambda: checkpoint.save(state))
    if covers:
        bind_verified_materials()
        checkpoint.save(state)
    for group in target["groups"]:
        if group["status"] == "add_in_flight":
            if daily_edition:
                # draft/add never returned an ID. An editor can also have
                # created an identical draft since this private checkpoint.
                target.update(status="held_for_editor", hold_reason="previous_add_owner_unconfirmed")
                checkpoint.save(state)
                raise EditionHeld(target["hold_reason"])
            recover_pending_group(session, token, target, group, timeout)
            checkpoint.save(state)
        if group["status"] == "not_started":
            group["status"] = "add_in_flight"
            checkpoint.save(state)
            try:
                media_id = add_draft(session, token, group["articles"], timeout)
            except WeChatError as error:
                if error.errcode is not None:
                    group["status"] = "not_started"
                    checkpoint.save(state)
                raise
            group.update(media_id=media_id, status="accepted")
            if daily_edition:
                group["created_by_edition"] = True
            checkpoint.save(state)
        check_group(session, token, group, timeout, covers)
        group["status"] = "verified"
        checkpoint.save(state)

    kept_ids = {group["media_id"] for group in target["groups"]}
    check_originals(target, session, token, timeout)

    for original in target["originals"]:
        if original["media_id"] in kept_ids or original["status"] == "deleted":
            continue
        try:
            actual = writable_articles(get_draft(session, token, original["media_id"], timeout), covers, session, timeout)
        except WeChatError as error:
            require(error.errcode == 40007 and original["status"] == "delete_in_flight", "original_draft_disappeared")
        else:
            require(group_matches(actual, original["articles"]), "original_content_changed_before_delete")
            for group in target["groups"]:
                check_group(session, token, group, timeout, covers)
            original["status"] = "delete_in_flight"
            checkpoint.save(state)
            try:
                delete_draft(session, token, original["media_id"], timeout)
            except WeChatError as error:
                if not daily_edition or not scheduled_publication_lock(error):
                    raise
                original["status"] = "present"
                target["status"] = "scheduled_rollback_pending"
                checkpoint.save(state)
                finish_scheduled_hold(state, account, token, session, timeout, checkpoint)
        original["status"] = "deleted"
        checkpoint.save(state)

    current = {row["media_id"]: row
               for row in read_complete_draft_catalog(session, token, timeout)}
    expected_articles = Counter(fingerprint(article) for row in target["originals"] for article in row["articles"])
    actual_articles = []
    for group in target["groups"]:
        require(group["media_id"] in current and group_matches(writable_articles(current[group["media_id"]], covers, session, timeout), group["articles"]),
                "final_replacement_readback_failed")
        actual_articles.extend(group["articles"])
    require(Counter(map(fingerprint, actual_articles)) == expected_articles, "final_article_count_mismatch")
    require(all(row["media_id"] in kept_ids or row["media_id"] not in current for row in target["originals"]),
            "original_draft_still_present")
    target["status"] = "complete"
    checkpoint.save(state)


def check_originals(target, session, token, timeout):
    for original in target["originals"]:
        if original["status"] in {"deleted", "delete_in_flight"}:
            continue
        actual = writable_articles(get_draft(session, token, original["media_id"], timeout), target.get("live_covers"), session, timeout)
        require(group_matches(actual, original["articles"]), "original_content_changed_since_snapshot")


def public_report(state, apply):
    return {
        "publication_date": state["publication_date"], "applied": apply,
        "complete": apply and all(row["status"] == "complete" for row in state["accounts"].values()),
        "accounts": [{
            "account": ACCOUNT_NAMES[account], "status": row["status"],
            "remaining_articles": sum(len(group["articles"]) for group in row["groups"]),
            "original_drafts": len(row["originals"]),
            "original_group_sizes": [len(original["articles"]) for original in row["originals"]],
            "edited_receipt_covers": sum(original.get("edited_receipt_covers", 0) for original in row["originals"]),
            "live_cover_images": [{"width": c["width"], "height": c["height"], "material_status": c["status"]}
                                  for c in row.get("live_covers", {}).values()],
            "unavailable_original_drafts": len(row["unavailable"]),
            "group_sizes": [len(group["articles"]) for group in row["groups"]],
            "deleted_original_drafts": sum(original["status"] == "deleted" for original in row["originals"]),
        } for account, row in state["accounts"].items()],
    }


def read_edition_catalog(session, token, timeout):
    try:
        return read_complete_draft_catalog(session, token, timeout, request_attempts=2)
    except DraftCatalogError as error:
        if str(error) not in {"catalog_changed_during_scan", "catalog_incomplete_page"}:
            raise
    time.sleep(2)
    return read_complete_draft_catalog(session, token, timeout, request_attempts=2)


def edition_draft_sizes(catalog, trusted_groups):
    """Count distinct live posts bound to accepted receipts for this edition."""
    receipt_articles = {cover_independent_key(article, article_identity(article))
                        for articles in trusted_groups.values() for article in articles}
    leads = set()
    sizes = []
    for draft in catalog:
        articles = draft_news_items(draft)
        if draft["media_id"] not in trusted_groups and not any(
                cover_independent_key(article, article_identity(article)) in receipt_articles for article in articles):
            continue
        lead = visible_wechat_content_text(articles[0]["content"])
        if lead.strip() and lead not in leads:
            leads.add(lead)
            sizes.append(len(articles))
    return sizes


def reconcile_edition_account(drafts, account, tokens, session, day, apply, timeout, checkpoint_for):
    """Resume a partial write before incorporating late arrivals or later editor changes."""
    prefix = f"_workflow-state/wechat/daily-edition/{day}/{account}"
    checkpoint = checkpoint_for(prefix + "/current.json")
    sources = sorted(fingerprint((draft["media_id"], draft["articles"])) for draft in drafts)
    account_id = hashlib.sha256(account_credentials(account)[0].encode()).hexdigest()
    trusted_groups = {draft["media_id"]: materialize_private_article_payload(
        draft["articles"], os.environ.get("PORTAL_SITE_URL", "")) for draft in drafts}
    prior = checkpoint.load()
    if prior:
        require(prior.get("publication_date") == day.isoformat() and prior.get("version") == 1
                and set(prior.get("accounts", {})) == {account}
                and prior["accounts"][account]["account_fingerprint"] == account_id
                and set(prior["source_groups"]).issubset(sources), "daily_edition_receipt_or_account_changed")
        previous = prior["accounts"][account]
        if previous["status"] == "held_for_editor":
            raise EditionHeld(previous["hold_reason"])
        if previous["status"] == "scheduled_rollback_pending":
            if apply:
                finish_scheduled_hold(prior, account, tokens[account], session, timeout, checkpoint)
            raise EditionHeld("scheduled_original_preserved")
        if previous["status"] != "complete":
            if not apply:
                raise EditionHeld("prior_edition_write_unresolved")
            if not prior.get("verified_edition_owners") and any(
                    original["media_id"] not in trusted_groups
                    or not group_matches(original["articles"], trusted_groups[original["media_id"]])
                    for original in previous["originals"]):
                raise EditionHeld("prior_edition_original_owner_unconfirmed")
            apply_account(prior, account, tokens[account], session, timeout, checkpoint, daily_edition=True)
        trusted_groups.update({group["media_id"]: group["articles"] for group in previous["groups"]
                               if group["status"] in {"verified", "accepted"} and
                               (group.get("created_by_edition") or group.get("retained_verified_group"))})

    catalog = read_edition_catalog(session, tokens[account], timeout)
    sizes = edition_draft_sizes(catalog, trusted_groups)
    if len(sizes) >= MIN_DRAFTS_PER_ACCOUNT:
        return {"account": ACCOUNT_NAMES[account], "status": "complete" if apply else "planned",
                "group_sizes": sizes, "remaining_articles": sum(sizes), "retained_layout": True,
                "deleted_original_drafts": 0}

    # Receipt content is sufficient for counting; writes still require ownership.
    try:
        accounts = snapshot(drafts, tokens, session, timeout, match_current=True, daily_edition=True,
                            trusted_groups=trusted_groups, catalogs={account: catalog})
    except EditionHeld as error:
        raise EditionHeld(str(error), sizes) from None
    except CohortMismatch as error:
        evidence = error.evidence.get("unresolved_accounts", {}).get(ACCOUNT_NAMES[account], {})
        if (type(evidence.get("expected")) is int and type(evidence.get("matched")) is int
                and 0 <= evidence["matched"] < evidence["expected"] and evidence.get("duplicate") == 0
                and evidence.get("mixed_group") is False and evidence.get("same_title_different_fields") == {}
                and evidence.get("missing_live_covers") == []):
            raise EditionHeld("current_edition_articles_missing_from_drafts", sizes) from None
        raise
    target = accounts[account]
    for group in target["groups"]:
        if group["media_id"] in trusted_groups and group["status"] == "accepted":
            group["retained_verified_group"] = True
    state = {"version": 1, "publication_date": day.isoformat(), "source_groups": sources, "accounts": accounts,
             "verified_edition_owners": True}
    unchanged = all(group["status"] == "accepted" for group in target["groups"])
    if unchanged:
        target["status"] = "complete" if apply else "planned"
        # Record the expanded source set even if the new layout was already balanced.
        if apply and (not prior or prior["source_groups"] != sources):
            checkpoint.save(state)
    elif apply:
        # Keep the pre-change backup when a later producer adds more articles,
        # or a manual merge requires another pass over the same receipts.
        revision = fingerprint((sources, target["originals"]))
        backup = checkpoint_for(f"{prefix}/originals/{revision}.json")
        if backup.load() is None:
            backup.save(state)
        checkpoint.save(state)
        apply_account(state, account, tokens[account], session, timeout, checkpoint, daily_edition=True)
    return public_report(state, apply)["accounts"][0]


def reconcile_daily_edition(drafts, tokens, session, day, apply, timeout, checkpoint_for):
    report = {"publication_date": day.isoformat(), "applied": apply, "complete": False, "accounts": []}
    failed = False
    for account in dict.fromkeys(draft_account(draft) for draft in drafts):
        own = [draft for draft in drafts if draft_account(draft) == account]
        try:
            row = reconcile_edition_account(own, account, tokens, session, day, apply, timeout, checkpoint_for)
        except EditionHeld as error:
            row = {"account": ACCOUNT_NAMES[account], "status": "held_for_editor", "reason": str(error)}
            if error.group_sizes is not None:
                row["group_sizes"] = error.group_sizes
                row["remaining_articles"] = sum(error.group_sizes)
            failed |= str(error) not in EDITOR_HOLD_REASONS
        except Exception as error:
            row = {"account": ACCOUNT_NAMES[account], "status": "unverified", "error_type": type(error).__name__}
            if isinstance(error, (CohortMismatch, ContentMismatch)) or type(error) is ValueError:
                row["error_code"] = str(error)
            if isinstance(error, CohortMismatch):
                row["identity_checks"] = error.evidence
            if isinstance(error, WeChatError):
                row["wechat_error_code"] = error.errcode
            failed = True
        report["accounts"].append(row)
    if failed:
        report["error_type"] = "UnverifiedEdition"
    report["complete"] = (apply and {row["account"] for row in report["accounts"]} == set(ACCOUNT_NAMES.values())
                          and all(row["status"] == "complete" and len(row["group_sizes"]) >= MIN_DRAFTS_PER_ACCOUNT
                                  for row in report["accounts"]))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-root", type=Path, required=True)
    parser.add_argument("--publication-date", type=date.fromisoformat, required=True)
    parser.add_argument("--source-run-id", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--receipt-bundle", type=Path, help="Validated production receipts for a same-day live regroup")
    parser.add_argument("--daily-edition", action="store_true", help="Balance all authenticated receipts for a Beijing publication day")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--match-current", action="store_true", help="Match the entire receipt across current draft IDs")
    parser.add_argument("--accounts", default="", help="Comma-separated account aliases to regroup")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args(argv)
    report = {"complete": False, "applied": args.apply}
    state = None
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            if args.daily_edition:
                require(args.match_current and args.receipt_bundle and not args.accounts, "daily_edition_requires_all_receipts")
                require(exact_three_enabled(args.publication_date), "daily_edition_before_cutover")
                require(not args.apply or args.publication_date == datetime.now(ZoneInfo("Asia/Shanghai")).date(),
                        "daily_edition_only_applies_to_current_day")
            receipts = None
            if args.receipt_bundle:
                require(args.match_current, "receipt_bundle_requires_current_draft_matching")
                receipts = json.loads(args.receipt_bundle.read_text())
                drafts = bundled_source_drafts(args.artifact_root, receipts, args.publication_date, args.source_run_id,
                                              daily_edition=args.daily_edition)
            else:
                drafts = source_drafts(args.artifact_root, args.publication_date)
            if args.daily_edition:
                with requests.Session() as session:
                    tokens = draft_tokens(session, drafts, args.timeout, get_stable_access_token)
                    client, bucket = build_r2_client(), r2_bucket()
                    report = reconcile_daily_edition(drafts, tokens, session, args.publication_date,
                        args.apply, args.timeout, lambda key: PrivateCheckpoint(client, bucket, key))
            else:
                selected = {part.strip() for part in args.accounts.split(",")} if args.accounts else set()
                if selected:
                    require(args.match_current and selected.issubset({draft_account(row) for row in drafts}),
                            "invalid_regroup_accounts")
                    drafts = [draft for draft in drafts if draft_account(draft) in selected]
                source_identity = fingerprint(drafts)
                scope = "current-articles-v1" if args.match_current else "v1"
                if receipts:
                    scope += "/bundle-" + fingerprint(sorted(receipts, key=lambda row: row["run_id"]))
                if selected:
                    scope += "/" + "-".join(sorted(selected))
                key = f"_workflow-state/wechat/regroup/{scope}/{args.publication_date}/{args.source_run_id}.json"
                checkpoint = PrivateCheckpoint(build_r2_client(), r2_bucket(), key)
                state = None if args.match_current and not args.apply else checkpoint.load()
                if state is not None:
                    require(state.get("version") == 1 and state.get("source_identity") == source_identity
                            and state.get("publication_date") == args.publication_date.isoformat(), "regroup_source_changed")
                with requests.Session() as session:
                    tokens = draft_tokens(session, drafts, args.timeout, get_stable_access_token)
                    if state is None:
                        state = {"version": 1, "publication_date": args.publication_date.isoformat(),
                                 "source_identity": source_identity,
                                 "accounts": snapshot(drafts, tokens, session, args.timeout, match_current=args.match_current)}
                        if args.apply:
                            checkpoint.save(state)
                    for account, target in state["accounts"].items():
                        require(target["account_fingerprint"] == hashlib.sha256(account_credentials(account)[0].encode()).hexdigest(),
                                "regroup_account_changed")
                        if args.apply:
                            apply_account(state, account, tokens[account], session, args.timeout, checkpoint)
                    report = public_report(state, args.apply)
    except Exception as error:
        if state is not None:
            report = public_report(state, args.apply)
        report.update(error_type=type(error).__name__)
        if isinstance(error, CohortMismatch):
            report.update(error_code=str(error), account=ACCOUNT_NAMES[error.account], identity_checks=error.evidence)
        if isinstance(error, ContentMismatch):
            report.update(error_code=str(error), field_differences=error.differences)
        if type(error) is ValueError or isinstance(error, EditionHeld):
            report["error_code"] = str(error)
        if isinstance(error, WeChatError):
            report["wechat_error_code"] = error.errcode
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return int("error_type" in report or (args.apply and not args.daily_edition and not report["complete"]))


if __name__ == "__main__":
    raise SystemExit(main())
