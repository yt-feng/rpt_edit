"""Resume an already generated Daily edition from its exact public digest and private sources."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil

import progressive_wechat_delivery as progressive
from recovered_article_delivery import inputs, optional_download, require
from wechat_flash_receipt import load_receipt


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
    return isinstance(proof, dict) and proof.get("state") == "blocked" and proof.get("reason") == "sensitive_api_hit" and not proof.get("policy_version")


def reopen_exclusions(plan, group, directory, stale_ids, client, bucket):
    """Reopen only stale, article-free group decisions. Never clear a submission intent or accepted ACK."""
    stale_ids = set(group["source_ids"]) & stale_ids
    if not stale_ids:
        return
    marker = progressive.restore_group(plan, group, directory, client, bucket)
    review_path = directory / "flash_group_review.json"
    if review_path.is_file():
        review = progressive.read_json(review_path)
        require(review == {"plan_sha256": plan["plan_sha256"], "group_id": group["group_id"], "policy_version": 2},
                "frozen_group_review_changed")
        return
    prepared_path = directory / "progressive_prepared.json"
    if not prepared_path.is_file():
        return
    prepared = progressive.read_json(prepared_path)
    old = {source for source in stale_ids if prepared["metadata"].get(source, {}).get("metadata", {}).get(
        "wechat_flash_guard_reason") == "wechat_flash_guard_blocked"}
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
    progressive.write_json(review_path, {"plan_sha256": plan["plan_sha256"], "group_id": group["group_id"], "policy_version": 2})
    progressive.save_group(plan, group, directory, client, bucket, complete=False)


def prepare_sources(plan, article_root, workspace, client, bucket):
    from sensitive_content_guard import guard_flash_article
    recovery = progressive.recovery_source_dirs(plan, article_root)
    root = workspace / "frozen-sources" / plan["date_folder"]
    root.mkdir(parents=True)
    prefix = f"_private-workflow-handoff/xhs/{plan['source_run_id']}/{plan['date_folder']}"
    for shard in sorted({Path(row["report_relative"]).parts[0] for row in plan["sources"]}):
        require(re.fullmatch(r"shard_\d+", shard), "frozen_shard_invalid")
        optional_download(f"{prefix}/{shard}.tar.gz", root / shard, client, bucket)
    directories = progressive.restore_ready_sources(plan, root, client, bucket)
    primary = len(directories)
    stale_ids = set()
    args = argparse.Namespace(use_free_api="true", sensitive_api_url=os.environ.get(
        "SENSITIVE_API_URL", "https://v.api.aa1.cn/api/api-mgc/index.php"), max_check_chunks=20)
    for row in plan["sources"]:
        source = row["source_id"]
        if source not in directories:
            target = root / row["report_relative"]
            require(not target.exists(), "frozen_incomplete_primary_conflict")
            shutil.copytree(recovery[source], target)
            directories[source] = target
        report = directories[source]
        status = progressive.read_json(report / "status.json")
        if progressive.valid_wechat_skip(report, status):
            continue
        receipt = load_receipt(report, source_id=row["content_sha256"])
        article = report / "wechat_article.md"
        require(receipt["markdown_sha256"] == progressive.digest(article.read_bytes()), "frozen_article_changed")
        prior = status.get("wechat_flash_guard")
        if stale_guard(prior):
            require(prior["markdown_sha256"] == receipt["markdown_sha256"], "frozen_guard_identity_changed")
            stale_ids.add(source)
        if not prior or source in stale_ids or prior.get("state") == "unavailable":
            result = guard_flash_article(article, args)
            require(result["flash_guard"] in {"passed", "blocked"}, "frozen_guard_unavailable")
    return directories, stale_ids, primary


def resume(plan, article_root, output_dir, workspace, client, bucket):
    base = workspace / ".frozen-upload" / plan["date_folder"]
    base.mkdir(parents=True)
    args = ["--dropbox-output-root", str(base.parent), "--min-inline-images", "3", "--max-inline-images", "3"]
    with progressive.publisher_lease(plan, client, bucket):
        directories, stale_ids, primary = prepare_sources(plan, article_root, workspace, client, bucket)
        for group in plan["groups"]:
            reopen_exclusions(plan, group, progressive.group_directory(workspace, plan, group), stale_ids, client, bucket)
        progressive.upload_ready_groups(plan, directories, output_dir, workspace, client, bucket, args)
        result = progressive.validate_progressive_delivery(output_dir, plan, directories, live=True)
        progressive.write_json(workspace / "frozen_review_counts.json", {
            "primary_article_sources": primary, "recovered_article_sources": len(directories) - primary,
            "legacy_guards_rechecked": len(stale_ids),
        })
        progressive.save_complete(plan, output_dir, client, bucket, directories)
        return result | {"primary_article_sources": primary, "recovered_article_sources": len(directories)-primary,
                         "legacy_guards_rechecked": len(stale_ids)}


if __name__ == "__main__":
    import sys
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        for k, v in frozen_outputs(Path(sys.argv[1]), os.environ).items():
            stream.write(f"{k}={v}\n")
