"""Bind and reconcile today's accepted WeChat drafts across production uploads."""
import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo
import zipfile

from wechat_accounts import ACCOUNT_NAMES
from wechat_draft_grouping import EDITION_START, MIN_DRAFTS_PER_ACCOUNT
from wechat_account_routing import parse_source_date
from wechat_attempt_history import GitHubHistory, HistoryError, require
from wechat_regroup_receipts import DAILY_WORKFLOW, PRODUCERS, RECOVERY_WORKFLOW, bind_upload


BEIJING = ZoneInfo("Asia/Shanghai")
DATED = re.compile(r"(xhs-notes|portal-translated|institution|consulting|ark-invest)-wechat-drafts-"
                   r"([0-9]{6})-([1-9][0-9]*)-attempt-([1-9][0-9]*)(-retry)?")
RECOVERY = re.compile(r"recovered-wechat-drafts-([1-9][0-9]*)-attempt-([1-9][0-9]*)(-retry)?")
RECOVERY_TITLE = re.compile(r"(?:Recover (?:consulting|institution)|Handoff replay) ([0-9]{6}) from [1-9][0-9]*")
WAKEUP_WORKFLOW = ".github/workflows/daily-report-source-wakeup.yml"
DAILY_PREFIXES = {"xhs-notes", "portal-translated"}


class PendingEditionReceipts(HistoryError):
    def __init__(self, run_id):
        super().__init__("edition_source_has_partial_draft_receipts")
        self.run_id = run_id


def today():
    return datetime.now(BEIJING).date()


def event_gate(event_name, event, repository, now):
    """Only a current morning wake-up can act as a clock without a source receipt."""
    now = now.astimezone(BEIJING)
    if now.date() < EDITION_START:
        return False, ""
    if event_name in {"schedule", "workflow_dispatch"}:
        return True, ""
    run = event.get("workflow_run") or {}
    if (event_name != "workflow_run" or run.get("status") != "completed" or run.get("head_branch") != "main"
            or run.get("head_repository", {}).get("full_name") != repository
            or run.get("event") not in {"schedule", "workflow_dispatch"}):
        return False, ""
    if run.get("path") == WAKEUP_WORKFLOW:
        finished = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00")).astimezone(BEIJING)
        return 7 <= now.hour < 11 and finished.date() == now.date() and 7 <= finished.hour < 11, ""
    if run.get("path") in {*PRODUCERS, RECOVERY_WORKFLOW} and type(run.get("id")) is int and run["id"] > 0:
        return True, str(run["id"])
    return False, ""


def export_event_gate():
    env = os.environ
    now = datetime.now(BEIJING)
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
    allowed, trigger = event_gate(env["GITHUB_EVENT_NAME"], event, env["GITHUB_REPOSITORY"], now)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"reconcile={str(allowed).lower()}", f"trigger={trigger}", f"edition={now.date()}", sep="\n", file=output)


class ArtifactRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        require(target.scheme == "https" and target.hostname and target.username is None and target.password is None,
                "invalid_github_artifact_redirect")
        redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
        if redirected:
            redirected.remove_header("Authorization")
        return redirected


def github_api(repository, endpoint, *, stdout=None):
    """Read a JSON page or stream a signed archive without forwarding the token."""
    request = Request(f"https://api.github.com/repos/{repository}/{endpoint}", headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
    })
    request.add_unredirected_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
    opener = build_opener(ArtifactRedirect())
    for attempt in range(3):
        try:
            with opener.open(request, timeout=60) as response:
                if stdout is None:
                    return json.load(response)
                stdout.seek(0)
                stdout.truncate()
                shutil.copyfileobj(response, stdout)
                return
        except HTTPError as error:
            status = error.code
            error.close()
            if status not in {408, 429, 500, 502, 503, 504} or attempt == 2:
                raise ValueError(f"github_edition_read_http_{status}") from None
        except (HTTPException, URLError, TimeoutError):
            if attempt == 2:
                raise ValueError("github_edition_read_unavailable") from None
        time.sleep(1 + 2 * attempt)


def recent_artifacts(repository, day):
    # A Daily folder D-1 belongs to edition D. Include yesterday's UTC+8
    # uploads even when the morning producer was triggered before midnight.
    earliest = datetime.combine(day - timedelta(days=1), datetime.min.time(), BEIJING)
    returned = set()
    page = 1
    while True:
        endpoint = f"actions/artifacts?per_page=100&page={page}"
        items = github_api(repository, endpoint)["artifacts"]
        require(isinstance(items, list), "invalid_edition_artifact_page")
        # The REST list is ordered by artifact ID, not created_at. A runner can
        # finalize an older artifact after newer IDs, so examine every page.
        for row in items:
            created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
            if created >= earliest and row["id"] not in returned:
                returned.add(row["id"])
                yield row
        if len(items) < 100:
            return
        page += 1


def daily_source_without_receipt(repository, day, artifacts):
    # Each production plan has a manifest keyed by the original Daily run ID.
    # Only report a pending edition if GitHub confirms the exact source date.
    ids = {str(item["workflow_run"]["id"]) for item in artifacts
           if isinstance(item.get("workflow_run"), dict) and item["workflow_run"].get("head_branch") == "main"
           and item.get("name") == f"selected-macro-manifest-{item['workflow_run'].get('id')}"}
    date_folder = (day - timedelta(days=1)).strftime("%y%m%d")
    for run_id in sorted(ids, key=int, reverse=True):
        run = github_api(repository, f"actions/runs/{run_id}")
        if (str(run.get("id")) == run_id and run.get("path") == DAILY_WORKFLOW
                and run.get("repository", {}).get("full_name") == repository and run.get("head_branch") == "main"
                and run.get("event") in {"schedule", "workflow_dispatch"}
                and run.get("display_title") in {f"Batch processing [{date_folder}]",
                                                 f"Daily report articles and translations [{date_folder}]"}):
            return run_id
    return ""


def candidates(rows, day):
    by_run = defaultdict(list)
    for row in rows:
        name = row.get("name", "")
        dated = DATED.fullmatch(name)
        if dated:
            prefix, source_day, run_id, attempt, retry = dated.groups()
            if parse_source_date(source_day) + timedelta(days=int(prefix in DAILY_PREFIXES)) != day:
                continue
        else:
            recovery = RECOVERY.fullmatch(name)
            if not recovery:
                continue
            run_id, attempt, retry = recovery.groups()
            prefix = "recovered"
        if row.get("expired") is True:
            continue
        owner = row.get("workflow_run") or {}
        if owner.get("id") != int(run_id) or owner.get("head_branch") != "main":
            continue
        by_run[run_id].append((int(attempt), bool(retry), prefix, row))
    return by_run


def receipt_files(repository, binding, directory):
    directory.mkdir()
    with tempfile.TemporaryFile() as archive:
        github_api(repository, f"actions/artifacts/{binding['artifact_id']}/zip", stdout=archive)
        return extract_receipts(archive, directory)


def extract_receipts(archive, directory):
    with zipfile.ZipFile(archive) as bundle:
        selected = [entry for entry in bundle.infolist() if
                    entry.filename.rsplit("/", 1)[-1] == "wechat_draft_summary.json"
                    or re.fullmatch(r"draft_payload_(?:[a-f0-9]{64}_)?[0-9]+\.json", entry.filename.rsplit("/", 1)[-1])]
        require(sum(entry.file_size for entry in selected) <= 128 * 1024 * 1024,
                "edition_receipt_payload_too_large")
        for entry in selected:
            path = directory / entry.filename
            require(path.resolve().is_relative_to(directory.resolve()) and ".." not in Path(entry.filename).parts
                    and not Path(entry.filename).is_absolute() and not stat.S_ISLNK(entry.external_attr >> 16)
                    and not path.exists(), "invalid_edition_receipt_path")
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(entry) as src, path.open("xb") as dst:
                shutil.copyfileobj(src, dst)
    summaries = list(directory.rglob("wechat_draft_summary.json"))
    require(len(summaries) == 1, "edition_receipt_summary_missing")
    return json.loads(summaries[0].read_bytes())


def select_receipts(repository, day, workspace, by_run, *, make_history, download=receipt_files):
    selected = []
    for run_id, attempts in sorted(by_run.items(), key=lambda item: int(item[0])):
        history = make_history(run_id)
        run = history.get()
        if (run.get("id") != int(run_id) or run.get("repository", {}).get("full_name") != repository
                or run.get("head_branch") != "main" or run.get("head_repository", {}).get("full_name") != repository
                or run.get("event") not in {"schedule", "workflow_dispatch"}
                or run.get("path") not in {*PRODUCERS, RECOVERY_WORKFLOW}):
            continue
        if run["path"] == RECOVERY_WORKFLOW:
            title = RECOVERY_TITLE.fullmatch(run.get("display_title") or "")
            require(title is not None, "unexpected_recovery_run_title")
            if parse_source_date(title[1]) != day:
                continue
        usable = [item for item in attempts if item[2] == (
            "recovered" if run["path"] == RECOVERY_WORKFLOW else PRODUCERS[run["path"]][2])
            or (run["path"] == DAILY_WORKFLOW and item[2] == "portal-translated")]
        if not usable:
            continue
        # Reruns restore the previous draft checkpoint. An earlier authenticated
        # receipt remains useful if a later attempt only reran unrelated jobs.
        # A partial latest upload must be investigated before changing drafts.
        artifact = min(usable, key=lambda item: (-item[0], item[1]))[3]
        require(len({item[2] for item in usable}) == 1, "multiple_edition_upload_paths_in_one_run")
        binding = bind_upload(repository, run_id, day, history, artifact=artifact)
        directory = workspace / run_id
        summary = download(repository, binding, directory)
        observed = parse_source_date(summary["date_folder"]) + timedelta(days=binding["day_offset"])
        require(observed == day, "edition_receipt_source_date_mismatch")
        if summary.get("dry_run") is True or summary.get("publish") is True or not summary.get("drafts"):
            continue
        status = summary.get("status")
        if status == "in_progress":
            raise PendingEditionReceipts(run_id)
        require(status == "verified", "edition_source_has_partial_draft_receipts")
        selected.append(binding)
    return sorted(selected, key=lambda row: (row["workflow"] != DAILY_WORKFLOW, int(row["run_id"])))


def write_summary(report):
    labels = {account: f"渠道 {i}" for i, account in enumerate(ACCOUNT_NAMES.values(), 1)}
    lines = [f"## 草稿核对 · {report['publication_date']}", ""]
    if report.get("reason"):
        lines.append(report["reason"].replace("微信草稿", "草稿"))
    elif report.get("accounts"):
        lines += [f"| 渠道 | 已核验草稿（目标至少 {MIN_DRAFTS_PER_ACCOUNT} 条） | 每条篇数 | 核对结果 |",
                  "| --- | ---: | --- | --- |"]
        for account in report["accounts"]:
            draft_sizes = account.get("group_sizes")
            sizes = " / ".join(map(str, draft_sizes)) if draft_sizes else "—"
            count = str(len(draft_sizes)) if draft_sizes is not None else "—"
            if account.get("status") == "complete":
                label = "已核对" if len(draft_sizes) >= MIN_DRAFTS_PER_ACCOUNT else "草稿数待补足"
            elif account.get("status") == "held_for_editor":
                label = ("定时原稿已保留，副本状态需人工核对" if account.get("reason") == "scheduled_original_cleanup_unverified"
                         else "定时原稿已保留" if account.get("reason") == "scheduled_original_preserved"
                         else "部分稿件已不在草稿箱，保留当前安排"
                         if account.get("reason") == "current_edition_articles_missing_from_drafts"
                         else "保留编辑现状，等待人工核对")
            else:
                label = "未通过核对"
            channel = labels.get(account["account"], "其他渠道")
            lines.append(f"| {channel} | {count} | {sizes} | {label} |")
        included = {account["account"] for account in report["accounts"]}
        missing = [label for name, label in labels.items() if name not in included]
        if missing:
            lines.extend(["", "本次缺少可核对的来源回执 " + "、".join(missing)])
    elif "receipt_count" in report:
        lines.append(f"已验收 {report['receipt_count']} 份来源回执，共 {report['initially_verified_groups']} 条草稿、"
                     f"{report['articles']} 篇文章。")
    else:
        lines.append("此次任务未取得草稿核对结果。")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            output.write("\n".join(lines) + "\n")


def run(day, result_path, trigger=None, *, inspect_receipts=False):
    result_path.parent.mkdir(parents=True, exist_ok=True)
    def skip(reason, **details):
        result = {"publication_date": day.isoformat(), "applied": False, "reason": reason, **details}
        result_path.write_text(json.dumps(result, ensure_ascii=False))
        write_summary(result)

    if day != today() or (day < EDITION_START and not inspect_receipts):
        return skip("这次触发不属于当前启用的刊期。")
    repository = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GH_TOKEN"]
    artifacts = list(recent_artifacts(repository, day))
    by_run = candidates(artifacts, day)
    if trigger and trigger not in by_run:
        return skip("触发任务没有本刊期的已上传草稿。")
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as temp:
        workspace = Path(temp)
        try:
            receipts = select_receipts(repository, day, workspace, by_run,
                                       make_history=lambda i: GitHubHistory(repository, i, token))
        except PendingEditionReceipts as pending:
            if inspect_receipts:
                raise
            return skip("来源批次的草稿回执尚未齐全，本次暂缓重排。",
                        reason_code="source_receipts_pending", source_run_id=pending.run_id)
        if not receipts and not trigger:
            source_id = daily_source_without_receipt(repository, day, artifacts)
            if source_id:
                return skip(f"本期研报已选入任务 {source_id}，尚未取得可用于核对的微信草稿回执。",
                            reason_code="source_receipts_pending", source_run_id=source_id)
        if not receipts or (trigger and not any(row["run_id"] == trigger for row in receipts)):
            return skip("本次没有需要核对的当期草稿。")
        if inspect_receipts:
            from verify_existing_wechat_drafts import load_drafts
            groups = [draft for row in receipts for draft in load_drafts(workspace / row["run_id"], with_acceptance=True)]
            require(groups and all(draft.get("initially_verified") for draft in groups), "preview_unverified_receipt")
            result = {"publication_date": day.isoformat(), "applied": False, "receipt_count": len(receipts),
                      "initially_verified_groups": len(groups), "articles": sum(len(draft["articles"]) for draft in groups)}
            result_path.write_text(json.dumps(result))
            print(json.dumps(result))
            write_summary(result)
            return
        require(day == today(), "edition_day_changed_before_apply")
        bundle = workspace / "receipts.json"
        bundle.write_text(json.dumps(receipts))
        completed = subprocess.run([sys.executable, str(Path(__file__).with_name("regroup_wechat_drafts.py")),
                        "--artifact-root", str(workspace), "--receipt-bundle", str(bundle),
                        "--source-run-id", receipts[0]["run_id"], "--publication-date", day.isoformat(),
                        "--daily-edition", "--match-current", "--apply", "--output", str(result_path)], check=False)
        if not result_path.is_file():
            completed.check_returncode()
            raise ValueError("edition_readback_report_missing")
        report = json.loads(result_path.read_bytes())
        write_summary({"publication_date": day.isoformat(), **report})
        completed.check_returncode()
        verify_edition_report(report, day)


def verify_edition_report(report, day):
    require(report["publication_date"] == day.isoformat() and report["applied"] is True
            and type(report["complete"]) is bool and report["accounts"] and "error_type" not in report,
            "edition_readback_incomplete")
    observed = set()
    ready = set()
    expected = set(ACCOUNT_NAMES.values())
    for row in report["accounts"]:
        account = row["account"]
        require(account in expected and account not in observed, "edition_readback_account_mismatch")
        observed.add(account)
        require(row["status"] in {"complete", "held_for_editor"}, "edition_readback_account_failed")
        sizes = row.get("group_sizes")
        if sizes is None:
            require(row["status"] == "held_for_editor", "edition_readback_counts_missing")
            continue
        require(isinstance(sizes, list) and all(type(size) is int and 1 <= size <= 9 for size in sizes)
                and sum(sizes) == row["remaining_articles"], "edition_readback_counts_mismatch")
        if row["status"] == "complete" and len(sizes) >= MIN_DRAFTS_PER_ACCOUNT:
            ready.add(account)
    require(report["complete"] == (ready == expected), "edition_readback_target_mismatch")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check-event", action="store_true", help="Export workflow eligibility without external services")
    parser.add_argument("--publication-date", type=date.fromisoformat, help="Current Beijing date when this job was queued")
    parser.add_argument("--trigger-run")
    parser.add_argument("--inspect-receipts-only", action="store_true", help="Check GitHub receipts; never contact WeChat or R2")
    args = parser.parse_args()
    if args.check_event:
        export_event_gate()
    elif args.output:
        run(args.publication_date or today(), args.output, args.trigger_run, inspect_receipts=args.inspect_receipts_only)
    else:
        parser.error("--output is required for receipt verification or reconciliation")
