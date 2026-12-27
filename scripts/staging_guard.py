"""Check staging coverage before a catalog build's retention policy can run."""
import json
import os
import sys
from pathlib import Path
from urllib.request import Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
import staging_capacity as capacity
from staging_retention import fingerprint, plan, require


def scoped_grant():
    grant = capacity.post("https://api.dropboxapi.com/oauth2/token", {
        "grant_type": "refresh_token", "refresh_token": os.environ["DROPBOX_REFRESH_TOKEN"],
        "scope": "files.metadata.read files.content.write",
    })
    require(set(grant.get("scope", "").split()) == {"files.metadata.read", "files.content.write"})
    return grant["access_token"]


def folder(config, token):
    meta = capacity.post("https://api.dropboxapi.com/2/files/get_metadata", {"path": config["root"]}, token)
    require(meta.get(".tag") == "folder" and meta.get("id"))
    require(meta.get("path_lower") == config["root"].lower())
    require(not meta.get("symlink_info") and not meta.get("shared_folder_id"))
    return meta["id"]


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


def scheduled_build(event_name, event, repository, revision):
    job = event.get("workflow_run", {})
    return (event_name == "workflow_run" and bool(repository) and bool(revision)
            and job.get("event") == "schedule" and job.get("conclusion") == "success"
            and job.get("head_branch") == "main" and job.get("head_sha") == revision
            and job.get("head_repository", {}).get("full_name") == repository)


def preview(config):
    token = capacity.access_token(reduced=False)
    start = folder(config, token)
    rows = inventory(config, token)
    state, items = assess_plan(config, rows)
    require(start == folder(config, token))
    return state, rows, items, start


def main():
    try:
        config = capacity.policy(os.environ["STAGING_CAPACITY_POLICY"])
        state, rows, items, identity = preview(config)
        print("plan=" + ("ready" if items else "not-needed"))
    except Exception as error:
        print("::warning::plan=unverified-" + capacity.error_kind(error))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
