"""Read-only source metadata checks for the catalog build.

The private policy defines a root, upper and lower byte watermarks, a minimum
number of recent date folders, and the file suffix used by the build.
An optional historical checkpoint compares surviving file bytes by server
modification time. It is a consistency check, not proof of account identity.
Only aggregate state labels may reach the build log.
"""
import base64
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def post(url, payload, token=None):
    if token:
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    else:
        body = urlencode(payload).encode()
        pair = os.environ["DROPBOX_APP_KEY"] + ":" + os.environ["DROPBOX_APP_SECRET"]
        basic = base64.b64encode(pair.encode()).decode("ascii")
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Authorization": "Basic " + basic}
    headers["User-Agent"] = "CatalogMetadataCheck/1.0"
    for attempt in range(3):
        try:
            with build_opener(NoRedirect).open(Request(url, body, headers), timeout=40) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code not in (408, 429, 500, 502, 503, 504) or attempt == 2:
                raise
            delay = min(60, max(1, int(error.headers.get("Retry-After", 2 ** attempt))))
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            delay = 2 ** attempt
        time.sleep(delay)


def access_token():
    url = "https://api.dropboxapi.com/oauth2/token"
    params = {"grant_type": "refresh_token", "refresh_token": os.environ["DROPBOX_REFRESH_TOKEN"]}
    try:
        auth = post(url, {**params, "scope": "files.metadata.read"})
    except HTTPError as error:
        if error.code != 400:
            raise
        # Some grants cannot request a reduced scope on renewal. Use the
        # existing catalog client grant, with the same two read-only routes.
        auth = post(url, params)
    token = auth["access_token"]
    if not token:
        raise ValueError
    return token


def metadata(root, token):
    endpoint = "https://api.dropboxapi.com/2/files/list_folder"
    page = post(endpoint, {
        "path": root, "recursive": True, "include_deleted": False,
        "include_non_downloadable_files": False,
    }, token)
    seen = set()
    latest = {}
    while True:
        # A paginated recursive response can update earlier entries.
        for entry in page["entries"]:
            key = entry["path_lower"]
            if not key.startswith(root.lower() + "/"):
                raise ValueError
            if entry[".tag"] == "deleted":
                for stale in [k for k in latest if k == key or k.startswith(key + "/")]:
                    del latest[stale]
            else:
                latest[key] = entry
        if page["has_more"] is False:
            return latest.values()
        cursor = page["cursor"]
        if not cursor or cursor in seen:
            raise ValueError
        seen.add(cursor)
        page = post(endpoint + "/continue", {"cursor": cursor}, token)


def policy(raw):
    config = json.loads(raw)
    root = config["root"]
    if not root.startswith("/") or any(s in ("", ".", "..") for s in root.split("/")[1:]):
        raise ValueError
    if not config["suffix"].startswith(".") or len(config["suffix"]) < 2:
        raise ValueError
    for key in ("low", "high", "keep"):
        if type(config[key]) is not int or config[key] <= 0:
            raise ValueError
    if config["low"] >= config["high"]:
        raise ValueError
    if "checkpoint" in config:
        cp = config["checkpoint"]
        datetime.strptime(cp["through"], "%Y-%m-%dT%H:%M:%SZ")
        if type(cp["bytes"]) is not int or cp["bytes"] <= 0:
            raise ValueError
    return config


def assess(config, entries):
    prefix = config["root"].lower() + "/"
    suffix = config["suffix"].lower()
    checkpoint = config.get("checkpoint")
    observed = 0
    folders, populated, paths = set(), set(), set()
    sizes, oldest = defaultdict(int), {}
    for row in entries:
        path = row["path_lower"]
        if not path.startswith(prefix) or path in paths:
            raise ValueError
        paths.add(path)
        top, nested, _ = path[len(prefix):].partition("/")
        if not top:
            raise ValueError
        if row[".tag"] == "folder":
            if not nested and re.fullmatch(r"[0-9]{6,8}", top):
                folders.add(top)
            continue
        if row[".tag"] != "file":
            raise ValueError
        size = row["size"]
        when = row["server_modified"]
        datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ")
        if type(size) is not int or size < 0:
            raise ValueError
        if checkpoint and when <= checkpoint["through"]:
            observed += size
        sizes[top] += size
        oldest[top] = min(oldest.get(top, when), when)
        if nested and size and path.endswith(suffix):
            populated.add(top)

    # Match the build's numeric ordering. Each selected partition must be usable.
    keep = config["keep"]
    protected = set(sorted(folders, key=int, reverse=True)[:keep])
    complete = len(protected) == keep and protected <= populated
    for name in protected:
        try:
            datetime.strptime(name, {6: "%y%m%d", 8: "%Y%m%d"}[len(name)])
        except (KeyError, ValueError):
            complete = False

    total = sum(sizes.values())
    reached = total >= config["high"]
    # Would an oldest-first reduction to the low watermark consume current inputs?
    overlap = False
    if reached:
        for top in sorted(sizes, key=lambda name: (oldest[name], name)):
            if total < config["low"]:
                break
            if top in protected:
                overlap = True
                break
            total -= sizes[top]
    baseline = "unchecked"
    if checkpoint:
        baseline = "match" if observed == checkpoint["bytes"] else "different"
    return {
        "checkpoint": baseline,
        "capacity": "reached" if reached else "below",
        "coverage": "complete" if complete else "incomplete",
        "protected": "overlap" if overlap else ("clear" if complete else "unknown"),
    }


def main():
    stage = "policy"
    try:
        config = policy(os.environ["STAGING_CAPACITY_POLICY"])
        stage = "authorization"
        token = access_token()
        stage = "listing"
        entries = metadata(config["root"], token)
        stage = "schema"
        result = assess(config, entries)
    except Exception:
        print("status=" + stage + "-unavailable")
        return 1
    for key, value in result.items():
        word = key + "=" + value
        print(("::warning::" if value in ("different", "reached", "incomplete", "overlap") else "") + word)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
