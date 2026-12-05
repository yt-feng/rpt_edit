#!/usr/bin/env python3
"""Repair only the trusted December 4 institution articles in their current drafts."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import redirect_stderr, redirect_stdout
import html
import io
import json
import os
from pathlib import Path
import re
import time

import requests
import wechat_regroup_cover as covers

from push_portal_translated_to_wechat_drafts import (
    wechat_media_contract_check, wechat_editorial_contract_check,
    draft_news_items,
    get_draft,
    get_stable_access_token,
    materialize_private_article_payload,
    parse_wechat_json,
    post_wechat_json,
    visible_wechat_content_text,
)
from regroup_wechat_drafts import fingerprint, writable_articles
from repair_wechat_draft_images import read_complete_draft_catalog
from verify_existing_wechat_drafts import load_drafts
from wechat_accounts import all_account_credentials
from wechat_article_quality import (
    PORTAL_IMAGE_LABEL_RE,
    TRANSLATION_PROCESS_TAG_RE,
    contains_internal_wechat_title_text,
    strip_translation_process_notes,
    validate_wechat_reader_copy,
)
from wechat_relocated_articles import full_match, identity
from wechat_title_optimizer import title_quality_issues


SOURCE_RUN = 47320054973
TIMEOUT = 30
# The exact archived report-directory suffixes, including shortened filenames.
REVIEWED_TITLES = {
    "6e427084": "经合组织：秘鲁消费者政策入会审查",
    "f3cc1675": "经合组织：泽西零售通信服务价格分析",
    "bc0234f8": "经合组织：2026年退休储蓄激励措施调查",
    "e603ae41": "经合组织：如何衡量人工智能对政府的影响",
    "f24d1164": "经合组织：关于竞争为何重要的证据评估",
    "a73649b4": "经合组织：国际发展合作展望",
    "b95e96d1": "经合组织：如何让病假制度发挥作用",
    "cfaa190a": "经合组织：数字平台申报示范规则2026年更新",
    "1d402992": "经合组织：量子科学与技术生态系统",
    "46c4eb38": "经合组织：人工智能对就业的影响",
    "72b3d0e6": "经合组织：消费品中的数字技术如何影响健康与安全",
    "1da82138": "经合组织：为何要衡量人工智能对政府的影响",
    "d60bb54": "联合国贸发会议：2026年12月全球贸易更新",
    "30319a49": "联合国贸发会议：2026年统计手册",
    "8115fd3": "联合国贸发会议：东南非共同市场2026年引资报告",
    "eb66": "世界银行：印度单身女性租住住房面临的粉红税",
    "df3d": "世界银行：撒哈拉以南非洲的结构转型与不平等",
    "7a35": "世界银行：中小企业绿色信贷的银行评估",
}

BRANDED_HEADLINE = re.compile(
    r"(?P<open>>\s*外资精译\s*</p>\s*<p\b[^>]*>)(?P<title>[^<>]*)(?P<close></p>)", re.I
)
HEADING = re.compile(r"(<h[12]\b[^>]*>)([^<>]*)(</h[12]>)", re.I)
TEXT_BLOCK = re.compile(r"<(?P<tag>blockquote|p)\b[^>]*>[^<>]*</(?P=tag)>", re.I)
IMAGE_ALT = re.compile(r"""(<img\b[^>]*\s+alt\s*=\s*)(?P<q>["'])(?P<alt>[^"']*)(?P=q)""", re.I)


def require(condition, category):
    if not condition:
        raise ValueError(category)


def repaired_body(content, old_title, header, new_title):
    escaped = html.escape(new_title)
    title_body = html.escape(new_title.partition("：")[2])

    def remove_note(match):
        remaining, changes = strip_translation_process_notes(visible_wechat_content_text(match[0]))
        return "" if changes and not remaining.strip() else match[0]

    result = TEXT_BLOCK.sub(remove_note, content)
    result = TRANSLATION_PROCESS_TAG_RE.sub("", result)
    result, count = BRANDED_HEADLINE.subn(
        lambda match: match["open"] + title_body + match["close"], result,
    )
    require(count == 1, "unexpected_article_header")
    old_headings = {old_title, header, old_title.partition("：")[0] + "："}

    def replace_heading(match):
        prior = html.unescape(match[2]).strip()
        if prior not in old_headings and not PORTAL_IMAGE_LABEL_RE.search(prior):
            return match[0]
        return match[1] + escaped + match[3]

    def replace_alt(match):
        if not contains_internal_wechat_title_text(html.unescape(match["alt"])):
            return match[0]
        return match[1] + match["q"] + "报告图表" + match["q"]

    return IMAGE_ALT.sub(replace_alt, HEADING.sub(replace_heading, result))


def source_articles(artifact_root):
    drafts = load_drafts(artifact_root, with_acceptance=True)
    require(len(drafts) == 9 and all(row["initially_verified"] for row in drafts), "unverified_archive")
    summaries = list(artifact_root.rglob("wechat_draft_summary.json"))
    require(len(summaries) == 1, "unexpected_archive_summary")
    summary = json.loads(summaries[0].read_bytes())
    metadata = {row["report_dir"]: row for row in summary["articles"]}
    sources = defaultdict(list)
    codes = []
    for draft in drafts:
        articles = materialize_private_article_payload(draft["articles"], os.environ.get("PORTAL_SITE_URL", ""))
        for directory, article in zip(draft["report_dirs"], articles, strict=True):
            code = Path(directory).name.rsplit("_", 1)[-1]
            new_title = REVIEWED_TITLES[code]
            header = metadata[directory]["header_title"]
            require(article["title"] == metadata[directory]["wechat_title"], "archive_title_binding_changed")
            require(not title_quality_issues(new_title), "invalid_reviewed_title")
            codes.append(code)
            sources[draft["account"]].append((article, header, new_title))
    require(Counter(codes) == Counter(REVIEWED_TITLES.keys()), "unexpected_archive_articles")
    require(set(sources) == {"kc", "tt", "pankou"} and all(len(rows) == 6 for rows in sources.values()),
            "unexpected_archive_accounts")
    return sources


def same_copy(actual, expected):
    return (full_match(actual, expected)
            and (actual.get("digest") or "") == (expected.get("digest") or "")
            and visible_wechat_content_text(actual["content"]) == visible_wechat_content_text(expected["content"]))


def group_snapshot(articles):
    # WeChat generates a different preview URL on some reads. The article
    # content, all writable fields and the cover receipt remain snapshot-bound.
    return fingerprint([{key: value for key, value in row.items() if key not in {"url", "thumb_url"}} for row in articles])


def planned_article(current, header, title):
    payload, = writable_articles({"news_item": [current]})
    payload["content"] = repaired_body(current["content"], current["title"], header, title)
    payload["title"] = title
    digest, _ = strip_translation_process_notes(payload.get("digest") or "")
    if contains_internal_wechat_title_text(digest):
        digest = title
    payload["digest"] = digest.strip()
    validate_wechat_reader_copy(title, payload["digest"], payload["content"])
    return payload


def bound_cover(session, token, live, original, row):
    if same_copy(live, original):
        return live
    media = original["thumb_media_id"]
    candidate = dict(live, thumb_media_id=media)
    if not same_copy(candidate, original):
        return None
    row["cover_id_present"] = bool(live.get("thumb_media_id"))
    try:
        image = covers.image_proof(covers.live_bytes(session, live["thumb_url"], TIMEOUT))
        source = covers.material_proof(session, token, media, TIMEOUT)
        row["same_pixels"] = covers.same_image(image, source)
        if row["same_pixels"]:
            if live.get("thumb_media_id"):
                return live if covers.same_image(image, covers.material_proof(session, token, live["thumb_media_id"], TIMEOUT)) else None
            return candidate
    except Exception as exc:
        row["cover_check"] = type(exc).__name__
    return None


def prepare_plan(session, tokens, sources, report):
    operations = []
    for account, originals in sorted(sources.items()):
        token = tokens[account]
        wanted = {identity(article) for article, _, _ in originals}
        expected_counts = Counter(identity(article) for article, _, _ in originals)
        candidates = defaultdict(list)
        groups = {}
        catalog = []
        for group in read_complete_draft_catalog(session, token, TIMEOUT, request_attempts=2):
            for index, article in enumerate(draft_news_items(group)):
                key = identity(article)
                catalog.append((key, article))
                if key in wanted:
                    candidates[key].append((group["media_id"], index))
        report.setdefault("catalog", {})[account] = dict(
            placeholder_titles=sum(contains_internal_wechat_title_text(k[0]) for k,_ in catalog),
            process_notes=sum(bool(strip_translation_process_notes(visible_wechat_content_text(a.get("content") or ""))[1])
                              or "部分内容保留原文" in k[2] for k,a in catalog))
        for article, header, title in originals:
            key = identity(article)
            matches = candidates[key]
            row = {"account": account, "reviewed_title": title, "status": "no_unique_live_match"}
            report["articles"].append(row)
            row["comparisons"] = []
            for other, live in catalog:
                if not (key[0] == other[0] or key[2] == other[2] or
                        article.get("thumb_media_id") == live.get("thumb_media_id") or other[0] == title):
                    continue
                diffs = [k for k, a, b in zip(("title","author","body","link"), key, other) if a != b]
                if (live.get("digest") or "") != (article.get("digest") or ""):
                    diffs.append("digest" if live.get("digest") else "empty_digest")
                if not wechat_editorial_contract_check(live,article)["matches"]:
                    diffs.append("editorial")
                diffs.extend(k for k,v in wechat_media_contract_check(live,article).items() if k.startswith("matches_") and not v)
                row["comparisons"].append(dict(diffs=diffs, corrected_title=other[0]==title,
                    note="部分内容保留原文" in other[2], placeholder=bool(PORTAL_IMAGE_LABEL_RE.search(other[0])),
                    auto_digest=bool(live.get("digest")) and other[2].replace(" ","").startswith(live["digest"].replace(" ","")[:25])))
            if expected_counts[key] != 1 or len(matches) != 1:
                continue
            media_id, index = matches[0]
            if media_id not in groups:
                groups[media_id] = draft_news_items(get_draft(session, token, media_id, TIMEOUT))
            current = groups[media_id]
            bound = bound_cover(session, token, current[index], article, row) if index < len(current) else None
            if bound is None:
                row["status"] = "live_copy_differs"
                continue
            try:
                payload = planned_article(bound, header, title)
            except ValueError:
                row["status"] = "live_presentation_not_supported"
                continue
            row["status"] = "ready"
            operations.append({"account": account, "media_id": media_id, "index": index,
                               "snapshot": group_snapshot(current), "payload": payload, "row": row})
    return operations


def verify_update(articles, before, index, payload):
    if len(articles) != len(before) or group_snapshot(articles[:index] + articles[index + 1:]) != group_snapshot(before[:index] + before[index + 1:]):
        return False
    current = articles[index]
    protected = ("author", "content_source_url", "thumb_media_id", "cover_info",
                 "need_open_comment", "only_fans_can_comment", "article_type", "show_cover_pic")
    return (same_copy(current, payload)
            and all(current.get(key) == before[index].get(key) for key in protected))


def apply_plan(session, tokens, operations, save):
    latest = {}
    for operation in operations:
        account, media_id, index = (operation[k] for k in ("account", "media_id", "index"))
        token = tokens[account]
        key = (account, media_id)
        before = draft_news_items(get_draft(session, token, media_id, TIMEOUT))
        if group_snapshot(before) != latest.get(key, operation["snapshot"]):
            operation["row"]["status"] = "group_changed_before_update"
            save()
            continue
        payload = operation["payload"]
        if operation["row"].get("same_pixels"):
            image = covers.image_proof(covers.live_bytes(session, before[index]["thumb_url"], TIMEOUT))
            require(covers.same_image(image, covers.material_proof(session, token, payload["thumb_media_id"], TIMEOUT)), "cover_changed")
        operation["row"]["status"] = "update_pending_readback"
        save()
        try:
            response = post_wechat_json(session, f"https://api.weixin.qq.com/cgi-bin/draft/update?access_token={token}",
                                        {"media_id": media_id, "index": index, "articles": payload},
                                        TIMEOUT, max_attempts=1)
            parse_wechat_json(response, "receipt-bound draft update")
        except Exception:
            pass  # Verify the single submission before any further write.
        for attempt in range(3):
            current = draft_news_items(get_draft(session, token, media_id, TIMEOUT))
            checked_before = list(before)
            if not before[index].get("thumb_media_id"):
                checked_before[index] = dict(before[index], thumb_media_id=payload["thumb_media_id"])
            if verify_update(current, checked_before, index, payload):
                latest[key] = group_snapshot(current)
                operation["row"]["status"] = "readback_verified"
                save()
                break
            if group_snapshot(current) != group_snapshot(before) or attempt == 2:
                operation["row"]["status"] = "update_not_verified"
                save()
                raise ValueError("draft_update_not_verified")
            time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--apply-plan", default="")
    args = parser.parse_args()
    report = {"source_run": SOURCE_RUN, "mode": "apply" if args.apply_plan else "preview", "articles": []}
    args.output.parent.mkdir(parents=True, exist_ok=True)

    def save():
        report["counts"] = dict(Counter(row["status"] for row in report["articles"]))
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    try:
        with requests.Session() as session, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            tokens = {account: get_stable_access_token(session, appid, secret, TIMEOUT)
                      for account, (appid, secret) in all_account_credentials().items()}
            operations = prepare_plan(session, tokens, source_articles(args.artifact_root), report)
            report["plan_sha256"] = fingerprint([{key: value for key, value in row.items() if key != "row"}
                                                  for row in operations])
            save()
            if args.apply_plan:
                require(bool(operations) and args.apply_plan == report["plan_sha256"], "preview_plan_changed")
                apply_plan(session, tokens, operations, save)
    except Exception as error:
        report["error_type"] = type(error).__name__
        save()
        print(json.dumps({key: value for key, value in report.items() if key != "articles"}, ensure_ascii=False))
        return 1
    save()
    print(json.dumps({key: value for key, value in report.items() if key != "articles"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
