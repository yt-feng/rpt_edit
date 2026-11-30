#!/usr/bin/env python3
"""Read back existing draft IDs from an archived upload; never create or publish."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from typing import Any

import requests

from wechat_accounts import draft_account, draft_tokens

from push_portal_translated_to_wechat_drafts import (
    WeChatError,
    draft_group_key,
    get_draft,
    get_stable_access_token,
    materialize_private_article_payload,
    normalize_space,
    verify_draft_get,
)


def load_drafts(artifact_root: Path, *, with_acceptance=False) -> list[dict[str, Any]]:
    root = artifact_root.resolve()
    summaries = sorted(root.rglob("wechat_draft_summary.json"))
    if not summaries:
        return load_restored_drafts(root)
    drafts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for path in summaries:
        if not path.resolve().is_relative_to(root):
            raise ValueError("Summary escapes artifact directory")
        summary = json.loads(path.read_text(encoding="utf-8"))
        if summary.get("dry_run"):
            raise ValueError("Cannot verify a dry-run summary")
        for draft in summary.get("drafts", []):
            media_id = str(draft.get("media_id") or "").strip()
            identity = (draft_account(draft), media_id)
            if not media_id or identity in seen:
                raise ValueError("Summary contains a missing or duplicate draft ID")
            # Upload artifacts preserve payload files beside their summary even
            # when GitHub strips the common parent directory from the archive.
            payload_name = Path(str(draft.get("payload") or "")).name
            if not payload_name.startswith("draft_payload_") or not payload_name.endswith(".json"):
                raise ValueError("Draft payload filename is invalid")
            payload_path = path.parent / payload_name
            if not payload_path.resolve().is_relative_to(root):
                raise ValueError("Payload escapes artifact directory")
            payload = json.loads(payload_path.read_text(encoding="utf-8"))
            if payload.get("account") != draft.get("account"):
                raise ValueError("Draft payload account differs from summary")
            articles = payload.get("articles")
            if not isinstance(articles, list) or not articles or not all(isinstance(a, dict) for a in articles):
                raise ValueError("Draft payload must contain articles")
            if len(articles) != draft.get("article_count"):
                raise ValueError("Payload article count differs from summary")
            seen.add(identity)
            row = {"media_id": media_id, "articles": articles}
            if "account" in draft:
                dirs = draft.get("report_dirs")
                if not isinstance(dirs, list) or len(dirs) != len(articles) or not all(
                    isinstance(directory, str) and directory for directory in dirs
                ):
                    raise ValueError("Routed draft receipt must identify each source directory")
                row.update(account=identity[0], report_dirs=dirs)
            if with_acceptance:
                proof = draft.get("draft_get") or {}
                row["initially_verified"] = bool(
                    summary.get("dry_run") is False and summary.get("publish") is False
                    and draft.get("status") == "verified" and draft.get("media_id")
                    and draft.get("group_key") == draft_group_key(articles, account=draft.get("account"))
                    and proof.get("article_count") == proof.get("expected_article_count") == len(articles)
                    and all(proof.get(field) is True for field in ("ok", "matches_expected_titles",
                            "matches_expected_article_count", "matches_editorial_contract", "matches_media_contract")))
            drafts.append(row)
    if not drafts:
        raise ValueError("Artifact contains no existing drafts")
    return drafts


def load_restored_drafts(root: Path) -> list[dict[str, Any]]:
    """Load identity-only receipts without inventing a reusable article payload."""
    paths = sorted(root.rglob("restore_receipt.json"))
    if len(paths) != 1 or not paths[0].resolve().is_relative_to(root):
        raise ValueError("Artifact must contain exactly one contained restoration receipt")
    receipt = json.loads(paths[0].read_text(encoding="utf-8"))
    if (not isinstance(receipt, dict) or type(receipt.get("schema_version")) is not int
            or receipt["schema_version"] != 1 or receipt.get("publish") is not False
            or receipt.get("dry_run") is not False):
        raise ValueError("Restoration receipt must be version 1 and real draft-only")
    rows = receipt.get("drafts")
    if (not isinstance(rows, list) or not rows or type(receipt.get("draft_count")) is not int
            or receipt["draft_count"] != len(rows)):
        raise ValueError("Restoration draft count is inconsistent")
    drafts, seen, total = [], set(), 0
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid restoration draft record")
        media_id, titles, count = row.get("media_id"), row.get("titles"), row.get("article_count")
        if (not isinstance(media_id, str) or not media_id.strip() or media_id.strip() in seen
                or not isinstance(titles, list) or not titles
                or not all(isinstance(title, str) and title.strip() for title in titles)
                or type(count) is not int or count != len(titles)):
            raise ValueError("Restoration draft identity or article count is invalid")
        media_id = media_id.strip()
        seen.add(media_id)
        total += count
        # Deliberately no `articles`: consumers requiring complete upload
        # payloads must not use a title-only receipt to construct new content.
        drafts.append({"verification_scope": "restored_receipt_identity", "media_id": media_id,
                       "expected_titles": titles, "expected_article_count": count})
    if type(receipt.get("expected_article_count")) is not int or receipt["expected_article_count"] != total:
        raise ValueError("Restoration article total is inconsistent")
    for key, expected in (
        ("verified_draft_count", sum(row.get("status") == "verified" for row in rows)),
        ("verified_article_count", sum(row["article_count"] for row in rows if row.get("status") == "verified")),
    ):
        if key in receipt and (type(receipt[key]) is not int or receipt[key] != expected):
            raise ValueError("Restoration verified counts are inconsistent")
    return drafts


def verify_restored_identity(draft: dict[str, Any], session: requests.Session, token: str, timeout: int) -> dict[str, Any]:
    """Read a saved new ID, retaining edits and distinguishing absence from uncertainty."""
    import contextlib
    import io
    from datetime import datetime, timezone
    result = {"verification_scope": "restored_receipt_identity", "ok": False,
              "media_id": draft["media_id"], "id_exists": None, "identity_status": "unknown",
              "expected_article_count": draft["expected_article_count"],
              "expected_titles": draft["expected_titles"], "article_count": None, "titles": [],
              "matches_expected_article_count": False, "matches_expected_titles": False,
              "create_time": None, "update_time": None, "errcode": None}
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            data = get_draft(session, token, draft["media_id"], timeout)
        rows = data.get("news_item", data.get("articles")) if isinstance(data, dict) else None
        if (not isinstance(rows, list) or not rows or not all(isinstance(row, dict)
                and isinstance(row.get("title"), str) and row["title"].strip() for row in rows)):
            raise ValueError("Malformed draft identity response")
        titles = [normalize_space(row["title"]) for row in rows]
        count_matches = len(rows) == draft["expected_article_count"]
        titles_match = titles == [normalize_space(title) for title in draft["expected_titles"]]
        result.update(id_exists=True, article_count=len(rows), titles=titles,
                      matches_expected_article_count=count_matches, matches_expected_titles=titles_match,
                      ok=count_matches and titles_match,
                      identity_status="matched" if count_matches and titles_match else
                                      "article_count_changed" if not count_matches else "titles_changed")
        for key in ("create_time", "update_time"):
            if type(data.get(key)) is int:
                result[key] = data[key]
    except WeChatError as exc:
        result["errcode"] = exc.errcode if type(exc.errcode) is int else None
        if exc.errcode == 40007:
            result.update(id_exists=False, identity_status="invalid_media_id")
        result["error_type"] = "WeChatError"
    except Exception as exc:
        result["error_type"] = type(exc).__name__
    result["checked_at"] = datetime.now(timezone.utc).isoformat()
    return result


def verify_existing(drafts: list[dict[str, Any]], session: requests.Session, tokens: str | dict[str, str], timeout: int) -> dict[str, Any]:
    results = []
    for index, draft in enumerate(drafts, 1):
        token = tokens if isinstance(tokens, str) else tokens[draft_account(draft)]
        if draft.get("verification_scope") == "restored_receipt_identity":
            result = verify_restored_identity(draft, session, token, timeout)
        else:
            articles = materialize_private_article_payload(draft["articles"], os.environ.get("PORTAL_SITE_URL", ""))
            result = verify_draft_get(session, token, draft["media_id"], timeout, len(articles), articles)
        if "account" in draft:
            result["account"] = draft["account"]
        results.append({"draft_index": index, **result})
    report = {
        "ok": bool(results) and all(item.get("ok") is True for item in results),
        "read_only": True,
        "draft_count": len(results),
        "expected_article_count": sum(draft["expected_article_count"] if draft.get("verification_scope") == "restored_receipt_identity"
                                      else len(draft["articles"]) for draft in drafts),
        "verified_article_count": sum(item.get("article_count", 0) for item in results if item.get("ok") is True),
        "drafts": results,
    }
    if results and all(row.get("verification_scope") == "restored_receipt_identity" for row in results):
        report.update(verification_scope="restored_receipt_identity",
                      existing_draft_count=sum(row["id_exists"] is True for row in results),
                      interpretation="Checks draft ID existence and ordered titles/count only; does not verify body, editorial/media contract or publication status.")
    elif results:
        from wechat_relocated_articles import delivery_counts, verify_relocated
        results = verify_relocated(drafts, results, session, tokens, timeout)
        report.update(delivery_counts(drafts, results), ok=all(row.get("ok") is True for row in results), drafts=results)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    drafts = load_drafts(args.artifact_root, with_acceptance=True)
    try:
        with requests.Session() as session, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            tokens = draft_tokens(session, drafts, args.timeout, get_stable_access_token)
            report = verify_existing(drafts, session, tokens, args.timeout)
    except Exception as error:
        report = {"ok": False, "read_only": True, "error_type": type(error).__name__,
                  "draft_count": len(drafts), "verified_article_count": 0, "verified_draft_count": 0}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "drafts"}, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
