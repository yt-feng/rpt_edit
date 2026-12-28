"""Validate the input snapshot and apply its private retention policy after a successful build.

Manual runs are always read-only. Only a trusted scheduled build can retire
files. A second matching snapshot and a version precondition on each file
protect newer input, including files uploaded while a batch is in flight.
"""
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
import staging_capacity as capacity
from staging_retention import fingerprint, plan, require


def scoped_grant(*, write=False):
    scopes = {"files.metadata.read", "account_info.read"}
    if write:
        scopes.add("files.content.write")
    grant = capacity.post("https://api.dropboxapi.com/oauth2/token", {
        "grant_type": "refresh_token", "refresh_token": os.environ["DROPBOX_REFRESH_TOKEN"],
        "scope": " ".join(sorted(scopes)),
    })
    require(grant.get("access_token"))
    require(set(grant.get("scope", "").split()) == scopes)
    return grant


def folder(config, token):
    meta = capacity.post("https://api.dropboxapi.com/2/files/get_metadata", {"path": config["root"]}, token)
    require(meta.get(".tag") == "folder" and meta.get("id"))
    require(meta.get("path_lower") == config["root"].lower())
    require(not any(meta.get(k) for k in ("symlink_info", "shared_folder_id", "sharing_info",
                                          "parent_shared_folder_id", "is_team_folder", "is_inside_team_folder")))
    return meta["id"]


def checked_root(config, grant):
    identity = folder(config, grant["access_token"])
    require(capacity.compare_receipt(config.get("binding_receipt"), grant, {"id": identity}) == "match")
    return identity


def partition(path, token, recursive):
    api = "https://api.dropboxapi.com/2/files/list_folder"
    page = capacity.post(api, {"path": path, "recursive": recursive,
                              "include_deleted": False, "include_non_downloadable_files": True}, token)
    seen = set()
    rows = []
    while True:
        for row in page["entries"]:
            key = row.get("path_lower")
            if key == path.lower() and row[".tag"] == "folder":
                continue
            require(key and key.startswith(path.lower() + "/"))
            require(recursive or "/" not in key[len(path) + 1:])
            rows.append(row)
        if not page["has_more"]:
            return rows
        cursor = page["cursor"]
        require(cursor and cursor not in seen)
        seen.add(cursor)
        page = capacity.post(api + "/continue", {"cursor": cursor}, token)


def inventory(config, token):
    top = partition(config["root"], token, False)
    result = list(top)
    for item in top:
        if item[".tag"] == "folder":
            result.extend(partition(item["path_lower"], token, True))
    return result


def cohort(rows, path):
    return [r for r in rows if r["path_lower"] == path or r["path_lower"].startswith(path + "/")]


def assess_plan(config, rows):
    state = capacity.assess(config, rows)
    items = plan(config, rows, state)
    for it in items:
        sub = cohort(rows, it["path_lower"])
        require(fingerprint(sub) == it["fingerprint"])
        for r in sub:
            if r[".tag"] == "file":
                require(r.get("rev") and r["id"])
    return state, items


def scheduled_build(event, repository, source_id):
    # The build may publish a new commit. Pin the upstream workflow and
    # repository IDs instead of requiring the build and follow-up SHAs to agree.
    job = event.get("workflow_run") or {}
    origin = job.get("head_repository") or {}
    current = event.get("repository") or {}
    return (event.get("action") == "completed" and bool(repository)
            and origin.get("full_name") == current.get("full_name") == repository
            and type(current.get("id")) is int and current["id"] > 0
            and origin.get("id") == current["id"]
            and type(source_id) is int and source_id > 0 and job.get("workflow_id") == source_id
            and job.get("head_branch") == "main" and job.get("run_attempt") == 1
            and job.get("event") == "schedule" and job.get("status") == "completed"
            and job.get("conclusion") == "success"
            and bool(re.fullmatch("[0-9a-f]{40}", job.get("head_sha") or "")))


def apply_allowed(config, env):
    require(env.get("GITHUB_REF") == "refs/heads/main")
    if env.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return False
    require(env.get("GITHUB_EVENT_NAME") == "workflow_run")
    if env.get("GITHUB_RUN_ATTEMPT") != "1":
        return False
    require(config.get("enabled") is True)
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    require(scheduled_build(event, env["GITHUB_REPOSITORY"], config.get("source_id")))
    return True


def preview(config):
    grant = scoped_grant()
    token = grant["access_token"]
    start = checked_root(config, grant)
    rows = inventory(config, token)
    state, items = assess_plan(config, rows)
    require(start == folder(config, token))
    return state, rows, items, start


def select_versions(config, rows, items):
    # Send paths with exact revisions. Never submit a folder or recursively
    # remove its contents. Empty folders deliberately remain in place.
    selected = []
    for item in items:
        batch = cohort(rows, item["path_lower"])
        require(fingerprint(batch) == item["fingerprint"])
        files = [r for r in batch if r[".tag"] == "file"]
        require(len(files) == item["file_count"])
        for row in files:
            require(row["path_lower"].startswith(config["root"].lower() + "/"))
            require(isinstance(row["rev"], str) and row["rev"].strip())
            selected.append(row)
    require(0 < len(selected) <= 1000 and len({r["id"] for r in selected}) == len(selected))
    return selected


def submit_once(selected, token):
    # The read helper retries transient responses, so never use it for this
    # request. Resolve ambiguous outcomes by checking the inventory instead.
    payload = {"entries": [{"path": r["path_lower"], "parent_rev": r["rev"]} for r in selected]}
    request = Request("https://api.dropboxapi.com/2/files/delete_batch", json.dumps(payload).encode(),
                      {"Content-Type": "application/json", "Authorization": "Bearer " + token})
    with build_opener(capacity.NoRedirect).open(request, timeout=60) as response:
        return json.load(response)


def check_batch(result, selected, token):
    if result.get(".tag") == "async_job_id":
        job = result.get("async_job_id")
        require(isinstance(job, str) and job)
        for n in range(24):
            time.sleep(min(10, 2 ** min(n, 4)))
            result = capacity.post("https://api.dropboxapi.com/2/files/delete_batch/check",
                                   {"async_job_id": job}, token)
            if result.get(".tag") != "in_progress":
                break
    require(result.get(".tag") == "complete")
    results = result.get("entries", [])
    require(len(results) == len(selected))
    for row, response in zip(selected, results):
        require(response.get(".tag") == "success")
        meta = response.get("metadata") or {}
        require(meta.get(".tag") == "file" and meta.get("id") == row["id"])
        require(meta.get("path_lower") == row["path_lower"] and meta.get("rev") == row["rev"])


def confirm(config, previous, selected, root, token):
    current = inventory(config, token)
    require(folder(config, token) == root)
    state, pending = assess_plan(config, current)
    deleted = {r["id"] for r in selected}
    survivors = [r for r in previous if r["id"] not in deleted]
    require(fingerprint(current) == fingerprint(survivors))
    require(state["capacity"] == "below" and not pending)
    require(sum(r.get("size", 0) for r in current) < config["low"])


def retire(config, previous, items, root):
    require(config.get("enabled") is True)
    grant = scoped_grant(write=True)
    token = grant["access_token"]
    require(checked_root(config, grant) == root)
    current = inventory(config, token)
    require(fingerprint(previous) == fingerprint(current))
    state, approved = assess_plan(config, current)
    require(items and items == approved and state["capacity"] == "reached")
    selected = select_versions(config, current, approved)
    require(folder(config, token) == root)
    try:
        result = submit_once(selected, token)
        check_batch(result, selected, token)
    except HTTPError as error:
        if error.code not in (408, 500, 502, 503, 504):
            raise
        time.sleep(10)
    except (TimeoutError, URLError, json.JSONDecodeError):
        time.sleep(10)
    confirm(config, current, selected, root, token)


def main():
    stage = "policy"
    try:
        config = capacity.policy(os.environ["STAGING_CAPACITY_POLICY"])
        stage = "event"
        apply = apply_allowed(config, os.environ)
        print("mode=" + ("scheduled" if apply else "preview"))
        stage = "snapshot"
        state, rows, items, identity = preview(config)
        print("binding=match")
        for key, value in state.items():
            print(key + "=" + value)
        print("plan=" + ("ready" if items else "not-needed"))
        if not apply:
            # Verify that the grant needed by a future build is available
            # without issuing a file mutation or disclosing any identifiers.
            stage = "capability"
            require(checked_root(config, scoped_grant(write=True)) == identity)
            print("capability=present")
            print("retention=preview")
        elif not items:
            print("retention=not-needed")
        else:
            stage = "retention"
            retire(config, rows, items, identity)
            print("retention=verified")
    except Exception as error:
        print("::error::status=" + stage + "-" + capacity.error_kind(error))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
