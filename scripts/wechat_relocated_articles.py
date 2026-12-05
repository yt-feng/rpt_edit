"""Read-only verification of receipt articles whose original draft IDs are gone."""
from collections import Counter, defaultdict
import html
import os

from push_portal_translated_to_wechat_drafts import (
    draft_news_items, get_draft, materialize_private_article_payload,
    wechat_editorial_contract_check, wechat_media_contract_check,
)
from repair_wechat_draft_images import prose_identity, read_complete_draft_catalog
from wechat_accounts import draft_account


def identity(article):
    return (*prose_identity(article), html.unescape(str(article.get("content_source_url") or "")).strip())


def full_match(actual, expected):
    return (identity(actual) == identity(expected)
            and bool(expected.get("thumb_media_id"))
            and wechat_editorial_contract_check(actual, expected)["matches"]
            and wechat_media_contract_check(actual, expected)["matches"])


def verify_relocated(drafts, rows, session, tokens, timeout):
    """A missing ID can only be resolved with an initially verified payload."""
    results = [dict(row) for row in rows]
    missing = defaultdict(list)
    group_numbers = {}
    def group_number(account, media):
        return group_numbers.setdefault((account, media), len(group_numbers) + 1)

    for index, (draft, row) in enumerate(zip(drafts, results)):
        account = draft_account(draft)
        row.pop("errmsg", None)
        row.pop("error", None)
        row.update(verified_article_count=0, relocated_article_count=0, current_group_indices=[])
        if row.get("ok") is True and row.get("article_count") == len(draft["articles"]):
            row.update(original_id_status="verified", verified_article_count=len(draft["articles"]),
                       current_group_indices=[group_number(account, draft["media_id"])])
        elif row.get("errcode") == 40007:
            row.update(original_id_status="invalid_media_id", original_id_errcode=40007)
            if draft.get("initially_verified") is True:
                missing[account].append(index)
        else:
            row["original_id_status"] = "unverified"

    for account, indices in missing.items():
        token = tokens if isinstance(tokens, str) else tokens[account]
        expected = {i: materialize_private_article_payload(draft["articles"], os.environ.get("PORTAL_SITE_URL", ""))
                    for i, draft in enumerate(drafts) if draft_account(draft) == account}
        expected_counts = Counter(identity(article) for group in expected.values() for article in group)
        wanted = {identity(article) for i in indices for article in expected[i]}
        wanted_titles = {key[0] for key in wanted}
        candidates = defaultdict(list)
        by_title = defaultdict(list)
        try:
            catalog = read_complete_draft_catalog(session, token, timeout)
            for group in catalog:
                for position, article in enumerate(draft_news_items(group)):
                    key = identity(article)
                    if key[0] in wanted_titles:
                        by_title[key[0]].append(key)
                    if key in wanted:
                        candidates[key].append((group["media_id"], position, article))
        except Exception as error:
            for i in indices:
                results[i].update(relocation_status="catalog_unavailable", catalog_error_type=type(error).__name__)
            continue

        direct = {}
        for i in indices:
            row = results[i]
            outcomes = []
            diagnostics = []
            groups = set()
            for article in expected[i]:
                key = identity(article)
                matches = candidates[key]
                if not key[0] or not key[2] or not article.get("thumb_media_id"):
                    outcomes.append("incomplete_receipt")
                    continue
                if expected_counts[key] != 1 or len(matches) > 1:
                    outcomes.append("ambiguous")
                    continue
                if not matches:
                    fields = ("title", "author", "prose", "source")
                    diagnostics.append({"article_index": len(outcomes) + 1, "same_title_differences": [
                        [field for field, actual_value, expected_value in zip(fields, same, key)
                         if actual_value != expected_value] for same in by_title[key[0]]]})
                    outcomes.append("not_found")
                    continue
                media, position, member = matches[0]
                if media == drafts[i]["media_id"] or not full_match(member, article):
                    media_check = wechat_media_contract_check(member, article)
                    diagnostics.append({"article_index": len(outcomes) + 1,
                                        "matches_editorial": wechat_editorial_contract_check(member, article)["matches"],
                                        "media_checks": {field: value for field, value in media_check.items()
                                                         if field.startswith("matches")}})
                    outcomes.append("catalog_mismatch")
                    continue
                if media not in direct:
                    try:
                        direct[media] = draft_news_items(get_draft(session, token, media, timeout))
                    except Exception:
                        direct[media] = []
                current = direct[media]
                if (position >= len(current) or not full_match(current[position], article)
                        or sum(identity(item) == key for item in current) != 1):
                    outcomes.append("direct_readback_mismatch")
                    continue
                outcomes.append("verified")
                groups.add(group_number(account, media))
            count = outcomes.count("verified")
            complete = count == len(expected[i])
            row.update(relocation_status="verified" if complete else "unresolved",
                       relocation_articles=outcomes, verified_article_count=count, relocated_article_count=count,
                       current_group_indices=sorted(groups), ok=complete)
            if diagnostics:
                row["relocation_diagnostics"] = diagnostics
            if complete:
                row.pop("errcode", None)
                row.update(article_count=count, expected_article_count=count, matches_expected_titles=True,
                           matches_expected_article_count=True, matches_editorial_contract=True, matches_media_contract=True,
                           verification_scope="relocated_articles_current_containers", media_repair_attempted=False)
    return results


def delivery_counts(drafts, rows):
    verified = relocated = original_count = missing_ids = 0
    groups = defaultdict(set)
    by_account = Counter()
    for index, (draft, row) in enumerate(zip(drafts, rows)):
        account = draft_account(draft)
        count = row.get("verified_article_count", len(draft["articles"]) if row.get("ok") is True else 0)
        verified += count
        by_account[account] += count
        relocated += row.get("relocated_article_count", 0)
        original_count += row.get("original_id_status") == "verified" or (
            "original_id_status" not in row and row.get("ok") is True)
        missing_ids += row.get("original_id_status") == "invalid_media_id"
        groups[account].update(row.get("current_group_indices", [index + 1] if count else []))
    draft_counts = {account: len(indices) for account, indices in groups.items()}
    return {"verified_article_count": verified, "verified_draft_count": sum(draft_counts.values()),
            "verified_draft_counts_by_alias": draft_counts,
            "relocated_article_count": relocated, "original_id_verified_article_count": verified - relocated,
            "original_id_verified_draft_count": original_count, "missing_original_id_count": missing_ids,
            "unverified_article_count": sum(len(draft["articles"]) for draft in drafts) - verified,
            "verified_article_counts_by_alias": dict(by_account)}
