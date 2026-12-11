"""Resume an already generated Daily edition from its exact public digest and private sources."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil

import progressive_wechat_delivery as progressive
from recovered_article_delivery import inputs, optional_download, require
from wechat_flash_receipt import load_receipt
from sensitive_content_guard import FLASH_GUARD_VERSION


def frozen_outputs(path, env):
    config = inputs(env)
    data = json.loads(path.read_bytes())
    require(data.get("schema_version") == 1 and data.get("source_run_id") == config["SOURCE_RUN_ID"]
            and data.get("date_folder") == config["DATE_FOLDER"]
            and data.get("source_report_count") == config["EXPECTED_ARTICLES"], "frozen_edition_identity_changed")
    names = ["manifest_sha256", "context_sha256", "article_receipt_sha256"]
    require(all(re.fullmatch("[0-9a-f]{64}", str(data.get(key))) for key in names), "frozen_digest_invalid")
    outputs = {key: data[key] for key in names}
    outputs["article_count"] = data["source_report_count"]
    outputs["article_handoff_prefix"] = (
        f"_private-workflow-handoff/xhs-recovery/{data['source_run_id']}/{data['date_folder']}/{data['manifest_sha256']}/articles"
    )
    return outputs


def stale_guard(proof):
    return (isinstance(proof, dict)
            and (proof.get("state") == "unavailable" or (proof.get("state") == "blocked"
                 and proof.get("reason") == "sensitive_api_hit"))
            and proof.get("policy_version") != FLASH_GUARD_VERSION)


def reopen_exclusions(plan, group, directory, stale_ids, client, bucket):
    """Reopen only stale, article-free group decisions. Never clear a submission intent or accepted ACK."""
    stale_ids = set(group["source_ids"]) & stale_ids
    if not stale_ids:
        return
    marker = progressive.restore_group(plan, group, directory, client, bucket)
    review_path = directory / "flash_group_review.json"
    if review_path.is_file():
        review = progressive.read_json(review_path)
        require(review.get("plan_sha256") == plan["plan_sha256"] and review.get("group_id") == group["group_id"]
                and type(review.get("policy_version")) is int and review["policy_version"] <= FLASH_GUARD_VERSION,
                "frozen_group_review_changed")
        if review["policy_version"] == FLASH_GUARD_VERSION:
            return
    prepared_path = directory / "progressive_prepared.json"
    if not prepared_path.is_file():
        return
    prepared = progressive.read_json(prepared_path)
    old = {source for source in stale_ids if prepared["metadata"].get(source, {}).get("metadata", {}).get(
        "wechat_flash_guard_reason") in {"wechat_flash_guard_blocked", "wechat_flash_guard_unavailable"}}
    if not old:
        return
    summary_path = directory / "wechat_draft_summary.json"
    summary = progressive.read_json(summary_path) if summary_path.exists() else {}
    require(not summary.get("drafts") and not summary.get("articles") and not prepared.get("articles")
            and not list(directory.glob("draft_submission_*.json")), "frozen_mixed_submission_requires_reconciliation")
    if marker.get("complete"):
        require(summary.get("status") == "skipped_title_policy" and summary.get("skipped_title_policy"),
                "frozen_group_exclusion_unproven")
    for source in old:
        del prepared["metadata"][source]
    progressive.write_json(prepared_path, prepared)
    summary_path.unlink(missing_ok=True)
    progressive.write_json(review_path, {"plan_sha256": plan["plan_sha256"], "group_id": group["group_id"], "policy_version": FLASH_GUARD_VERSION})
    progressive.save_group(plan, group, directory, client, bucket, complete=False)
    return True


def restore_primary_sources(plan, root, client, bucket):
    root.mkdir(parents=True, exist_ok=True)
    prefix = f"_private-workflow-handoff/xhs/{plan['source_run_id']}/{plan['date_folder']}"
    for shard in sorted({Path(row["report_relative"]).parts[0] for row in plan["sources"]}):
        require(re.fullmatch(r"shard_\d+", shard), "frozen_shard_invalid")
        optional_download(f"{prefix}/{shard}.tar.gz", root / shard, client, bucket)
    return progressive.restore_ready_sources(plan, root, client, bucket)


def prepare_sources(plan, article_root, workspace, client, bucket, *, failures=None, receipts_only=False):
    from sensitive_content_guard import guard_flash_article, refresh_flash_advisory
    recovery = progressive.recovery_source_dirs(plan, article_root)
    root = workspace / "frozen-sources" / plan["date_folder"]
    directories = restore_primary_sources(plan, root, client, bucket)
    primary = len(directories)
    stale_ids = set()
    args = argparse.Namespace(use_free_api="true", sensitive_api_url=os.environ.get(
        "SENSITIVE_API_URL", "https://v.api.aa1.cn/api/api-mgc/index.php"), max_check_chunks=20)
    for row in plan["sources"]:
        source = row["source_id"]
        try:
            if source not in directories:
                target = root / row["report_relative"]
                require(not target.exists(), "frozen_incomplete_primary_conflict")
                shutil.copytree(recovery[source], target)
                directories[source] = target
            report = directories[source]
            status = progressive.read_json(report / "status.json")
            require(status.get("original_pdf_sha256") == row["content_sha256"], "frozen_original_changed")
            if progressive.valid_wechat_skip(report, status):
                continue
            receipt = load_receipt(report, source_id=row["content_sha256"])
            article = report / "wechat_article.md"
            require(receipt["markdown_sha256"] == progressive.digest(article.read_bytes()), "frozen_article_changed")
            prior = status.get("wechat_flash_guard")
            if receipts_only:
                if prior is not None:
                    require(isinstance(prior, dict) and prior.get("markdown_sha256") == receipt["markdown_sha256"],
                            "frozen_guard_identity_changed")
                    # The group audit proves any first-pass exclusion. Normalize
                    # only a historical API advisory in this local source copy.
                    refresh_flash_advisory(report, status=status)
                continue
            if stale_guard(prior):
                require(prior["markdown_sha256"] == receipt["markdown_sha256"], "frozen_guard_identity_changed")
                stale_ids.add(source)
            if not prior or source in stale_ids or prior.get("state") == "unavailable":
                result = guard_flash_article(article, args)
                if result["flash_guard"] != "passed":
                    # upload-wechat captures this stream only in its private R2 diagnostics.
                    print(json.dumps({"source_id": source, "reason": result.get("error"),
                                      "hit_classes": result.get("hit_classes", {}),
                                      "matched_terms": result.get("api_hits", [])}, ensure_ascii=False), flush=True)
                require(result["flash_guard"] in {"passed", "blocked"}, "frozen_guard_unavailable")
        except Exception as error:
            if failures is None:
                raise
            # This report cannot be admitted to its assigned group. Preserve its
            # private files and leave the group eligible for an exact retry.
            directories.pop(source, None)
            stale_ids.discard(source)
            failures[source] = type(error).__name__
    return directories, stale_ids, primary


def source_inventory(plan, workspace):
    """Recheck the exact mixed edition rather than the secondary generation package."""
    root = workspace / "frozen-sources" / plan["date_folder"]
    dirs, identity = {}, {}
    for row in plan["sources"]:
        source = row["source_id"]
        report = root / row["report_relative"]
        require(report.resolve() == root.resolve() / row["report_relative"] and root in report.parents,
                "frozen_source_location_changed")
        status = progressive.read_json(report / "status.json")
        require(status.get("original_pdf_sha256") == row["content_sha256"], "frozen_original_changed")
        files = ["status.json"]
        if not progressive.valid_wechat_skip(report, status):
            receipt = load_receipt(report, source_id=row["content_sha256"])
            require(progressive.digest((report / "wechat_article.md").read_bytes()) == receipt["markdown_sha256"],
                    "frozen_article_changed")
            files.extend(("wechat_article.md", "wechat_flash.json"))
        identity[source] = [progressive.digest((report / name).read_bytes()) for name in files]
        dirs[source] = report
    return dirs, {"plan_sha256": plan["plan_sha256"], "source_files": identity}


def verify_frozen_delivery(plan, workspace, output_dir):
    dirs, identity = source_inventory(plan, workspace)
    require(progressive.read_json(output_dir / "frozen_source_inventory.json") == identity, "frozen_source_inventory_changed")
    return progressive.validate_progressive_delivery(output_dir, plan, dirs)


def restore_accepted_groups(plan, output_dir, workspace, client, bucket):
    """A fully acknowledged edition resumes through readback only, even without complete.json."""
    summary_path = output_dir / "wechat_draft_summary.json"
    prior = progressive.read_json(summary_path) if summary_path.is_file() else {}
    prior_drafts = prior.get("drafts", [])
    if prior_drafts:
        require(prior.get("progressive_plan_sha256") == plan["plan_sha256"], "frozen_accepted_plan_changed")
    required = bool(prior_drafts and prior.get("status") == "verified")
    stored = set()
    for group in plan["groups"]:
        directory = progressive.group_directory(workspace, plan, group)
        try:
            marker = progressive.restore_group(plan, group, directory, client, bucket)
            summary = progressive.read_json(directory / "wechat_draft_summary.json") if marker.get("complete") is True else {}
        except Exception:
            if required:
                raise
            # Let ordinary partial recovery isolate and retry just the failed group.
            return False
        if marker.get("complete") is not True:
            require(not required, "frozen_accepted_group_missing")
            return False
        drafts = summary.get("drafts", [])
        if not drafts and not required:
            # An old all-exclusion group may still need its first real upload.
            return False
        if not all(row.get("status") == "verified" and row.get("media_id")
                   and row.get("draft_get", {}).get("ok") is True for row in drafts):
            require(not required, "frozen_group_acceptance_missing")
            return False
        stored.update((group["group_id"], row.get("account"), row["media_id"]) for row in drafts)
    previous = {(row.get("progressive_group_id"), row.get("account"), row.get("media_id")) for row in prior_drafts}
    require(previous.issubset(stored) and (not required or previous == stored), "frozen_accepted_receipts_changed")
    return bool(stored)


def resume(plan, article_root, output_dir, workspace, client, bucket):
    base = workspace / ".frozen-upload" / plan["date_folder"]
    base.mkdir(parents=True)
    args = ["--dropbox-output-root", str(base.parent), "--min-inline-images", "3", "--max-inline-images", "3"]
    with progressive.publisher_lease(plan, client, bucket):
        prefix = progressive.progressive_prefix(plan["source_run_id"], plan["date_folder"])
        completed, _ = progressive.read_object(client, bucket, prefix + "/complete.json")
        if completed is not None:
            require(completed == {"plan_sha256": plan["plan_sha256"], "complete": True}, "frozen_completed_plan_changed")
            saved = workspace / ".frozen-completed"
            progressive.download_directory(prefix + "/complete.tar.gz", saved, client=client, bucket=bucket)
            if (saved / "frozen_source_inventory.json").is_file():
                # The prior upload may have finished just before the archive/Blog stage
                # failed. Remap the original group receipts and read the live drafts.
                root = workspace / "frozen-sources" / plan["date_folder"]
                progressive.download_directory(prefix + "/sources.tar.gz", root, client=client, bucket=bucket)
                directories, identity = source_inventory(plan, workspace)
                require(progressive.read_json(saved / "frozen_source_inventory.json") == identity,
                        "frozen_source_inventory_changed")
                for group in plan["groups"]:
                    progressive.restore_group(plan, group, progressive.group_directory(workspace, plan, group), client, bucket)
                progressive.aggregate(plan, directories, output_dir, workspace)
                progressive.write_json(output_dir / "frozen_source_inventory.json", identity)
                previous = progressive.read_json(saved / "frozen_review_counts.json")
                counts = {**previous, "legacy_guards_rechecked": 0, "rechecked_exclusions_by_reason": {},
                          "rechecked_exclusions_by_class": {}}
                progressive.write_json(workspace / "frozen_review_counts.json", counts)
                return progressive.validate_progressive_delivery(output_dir, plan, directories, live=True) | counts
        receipts_only = restore_accepted_groups(plan, output_dir, workspace, client, bucket)
        failed_sources = {}
        directories, stale_ids, primary = prepare_sources(plan, article_root, workspace, client, bucket,
                                                         failures=failed_sources, receipts_only=receipts_only)
        def review(group, directory):
            return reopen_exclusions(plan, group, directory, stale_ids, client, bucket)
        if receipts_only:
            require(not failed_sources, "frozen_accepted_sources_incomplete")
            print(json.dumps({"mode": "read_existing_drafts", "group_count": len(plan["groups"])}), flush=True)
            summary = progressive.aggregate(plan, directories, output_dir, workspace)
        else:
            summary = progressive.upload_ready_groups(plan, directories, output_dir, workspace, client, bucket, args,
                                                     before_group=review, source_failures=failed_sources)
        if summary.get("group_failures"):
            # All independent groups have now been attempted. Preserve their
            # receipts before the existing workflow reports partial completion.
            raise progressive.ProgressiveError("frozen_groups_pending")
        result = progressive.validate_progressive_delivery(output_dir, plan, directories, live=True)
        _, identity = source_inventory(plan, workspace)
        progressive.write_json(output_dir / "frozen_source_inventory.json", identity)
        remaining = Counter()
        classes = Counter()
        for source in stale_ids:
            proof = progressive.read_json(directories[source] / "status.json")["wechat_flash_guard"]
            if proof["state"] == "blocked":
                remaining[proof["reason"]] += 1
                classes.update(proof.get("hit_classes", {}))
        counts = {"primary_article_sources": primary, "recovered_article_sources": len(directories) - primary,
                  "legacy_guards_rechecked": len(stale_ids), "rechecked_exclusions_by_reason": dict(remaining),
                  "rechecked_exclusions_by_class": dict(classes)}
        progressive.write_json(workspace / "frozen_review_counts.json", counts)
        progressive.write_json(output_dir / "frozen_review_counts.json", counts)
        progressive.save_complete(plan, output_dir, client, bucket, directories)
        return result | counts


if __name__ == "__main__":
    import sys
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        for k, v in frozen_outputs(Path(sys.argv[1]), os.environ).items():
            stream.write(f"{k}={v}\n")
