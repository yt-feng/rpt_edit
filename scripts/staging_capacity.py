"""Read-only source metadata checks for the catalog build.

The private policy defines a root, upper and lower byte watermarks, a minimum
number of recent date folders, and the file suffix used by the build.
An optional historical checkpoint compares surviving file bytes by server
modification time. It is a consistency check, not proof of account identity.
Only aggregate state labels may reach the build log.
"""
import base64
import hashlib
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


def authorization(*, reduced=True):
    url = "https://api.dropboxapi.com/oauth2/token"
    params = {"grant_type": "refresh_token", "refresh_token": os.environ["DROPBOX_REFRESH_TOKEN"]}
    try:
        auth = post(url, {**params, "scope": "files.metadata.read"} if reduced else params)
    except HTTPError as error:
        if not reduced or error.code != 400:
            raise
        # Some grants cannot request a reduced scope on renewal. Use the
        # existing catalog client grant, with the same two read-only routes.
        auth = post(url, params)
    token = auth["access_token"]
    if not token:
        raise ValueError
    return auth


def access_token(*, reduced=True):
    return authorization(reduced=reduced)["access_token"]


def capability_status(grant):
    """Examine declared scopes only. Never use the probe token on files."""
    scope = grant.get("scope")
    required = {"files.metadata.read", "files.content.write"}
    if isinstance(scope, str) and scope.strip():
        return "present" if required <= set(scope.split()) else "absent"
    refresh = os.environ.get("DROPBOX_REFRESH_TOKEN")
    if not refresh:
        return "unknown"
    try:
        # Request a subset of the existing grant, never a new authorization.
        probe = post("https://api.dropboxapi.com/oauth2/token", {
            "grant_type": "refresh_token", "refresh_token": refresh,
            "scope": "files.metadata.read files.content.write",
        })
    except (HTTPError, URLError, TimeoutError):
        return "unconfirmed"
    if not probe.get("access_token"):
        return "unknown"
    declared = probe.get("scope")
    if not isinstance(declared, str) or not declared.strip():
        return "unspecified"
    return "present" if required <= set(declared.split()) else "absent"


def compare_receipt(receipt, grant, folder):
    """Compare a short-lived private receipt without logging identities."""
    if not isinstance(receipt, dict) or receipt.get("schema") != 1 or not all(
        isinstance(receipt.get(k), str) and re.fullmatch(r"[0-9a-f]{64}", receipt[k])
        for k in ("salt", "identity")
    ):
        return "unverified"
    account = grant.get("account_id")
    if not account:
        try:
            account = post("https://api.dropboxapi.com/2/users/get_current_account",
                           None, grant["access_token"]).get("account_id")
        except (HTTPError, URLError, TimeoutError):
            return "unverified"
    parts = (account, folder.get("id"))
    if not all(isinstance(part, str) and part.strip() for part in parts):
        return "unverified"
    message = json.dumps(["binding-v1", receipt["salt"], *parts],
                         ensure_ascii=True, separators=(",", ":")).encode()
    return "match" if hashlib.sha256(message).hexdigest() == receipt["identity"] else "different"


def binding_status(config):
    """Compare an independently supplied identity using metadata only.

    Inspect the existing catalog grant as issued. Request no new permissions,
    retain no credentials or identifiers, and never assume a matching path
    identifies a particular account or folder.
    """
    grant = authorization(reduced=False)
    state = {"capability": capability_status(grant), "binding": "unverified"}
    try:
        folder = post("https://api.dropboxapi.com/2/files/get_metadata",
                      {"path": config["root"]}, grant["access_token"])
    except (HTTPError, URLError, TimeoutError):
        return state
    expected = (config.get("account_id"), config.get("folder_id"))
    actual = (grant.get("account_id"), folder.get("id"))
    if folder.get(".tag") != "folder" or folder.get("path_lower") != config["root"].lower():
        state["binding"] = "different"
    elif "binding_receipt" in config:
        if expected == (None, None):
            state["binding"] = compare_receipt(config["binding_receipt"], grant, folder)
    elif not all(isinstance(part, str) and part.strip() for part in expected):
        state["binding"] = "unpinned"
    elif all(isinstance(part, str) and part.strip() for part in actual):
        state["binding"] = "match" if actual == expected else "different"
    return state


def list_partition(path, token, *, recursive):
    endpoint = "https://api.dropboxapi.com/2/files/list_folder"
    page = post(endpoint, {
        "path": path, "recursive": recursive, "include_deleted": False,
    }, token)
    seen = set()
    latest = {}
    prefix = path.lower() + "/"
    while True:
        for entry in page["entries"]:
            tag = entry[".tag"]
            key = (entry.get("path_lower") or entry.get("path_display") or "").lower()
            if not key and not recursive:
                key = prefix + entry["name"].lower()
            if key == path.lower() and tag == "folder":
                continue
            if not key.startswith(prefix) or any(
                piece in ("", ".", "..") for piece in key[len(prefix):].split("/")
            ):
                raise ValueError
            if not recursive and "/" in key[len(prefix):]:
                raise ValueError
            if tag == "deleted":
                for stale in [k for k in latest if k == key or k.startswith(key + "/")]:
                    del latest[stale]
            elif tag == "file" and entry.get("is_downloadable") is False:
                latest.pop(key, None)
            else:
                latest[key] = {**entry, "path_lower": key}
        if not page["has_more"]:
            return list(latest.values())
        cursor = page["cursor"]
        if not cursor or cursor in seen:
            raise ValueError
        seen.add(cursor)
        page = post(endpoint + "/continue", {"cursor": cursor}, token)


def read_partition(path, token, *, recursive):
    try:
        return list_partition(path, token, recursive=recursive), token
    except HTTPError as error:
        if error.code not in (400, 401, 403):
            raise
        # Reuse the grant accepted by the catalog reader. Neither credential
        # is sent to any service other than the original metadata provider.
        token = access_token(reduced=False)
        return list_partition(path, token, recursive=recursive), token


def metadata(root, token):
    children, token = read_partition(root, token, recursive=False)
    records = list(children)
    for child in children:
        if child[".tag"] != "folder":
            continue
        nested, token = read_partition(child["path_lower"], token, recursive=True)
        records.extend(nested)
    return records


def error_kind(error):
    if isinstance(error, HTTPError):
        if error.code in (400, 401, 403, 404, 409, 429, 500, 502, 503, 504):
            return "http-" + str(error.code)
        return "http"
    if isinstance(error, (TimeoutError, URLError)):
        return "transport"
    if isinstance(error, KeyError):
        return "field"
    if isinstance(error, ValueError):
        return "format"
    return "unavailable"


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
        if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
            stage = "binding"
            result.update(binding_status(config))
    except Exception as error:
        print("status=" + stage + "-" + error_kind(error))
        return 1
    for key, value in result.items():
        word = key + "=" + value
        print(("::warning::" if value in ("different", "reached", "incomplete", "overlap") else "") + word)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
