"""Notify IndexNow only after the visible recent reading list has actually changed."""
import hashlib
from html.parser import HTMLParser
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

from build_portal_suite_site import INDEXNOW_KEY as SITE_BUILD_KEY
from portal_recent_guides import PublicSite, Storage, OUTPUT, iso

PAGE = "/reports/recent/"
RECEIPT = "_discovery/recent-guides/indexnow-v1.json"


class LivePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.canonical = []
        self.robots = []
        self.ids = []
        self.count = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonical.append(attrs.get("href"))
        if tag == "meta" and attrs.get("name") in ("robots", "bingbot", "googlebot"):
            self.robots.append(attrs.get("content", ""))
        if tag == "body" and attrs.get("data-recent-guides") == "v1":
            self.count = attrs.get("data-recent-count")
        if tag == "a" and attrs.get("data-guide"):
            self.ids.append((attrs["data-guide"], attrs.get("href")))


def visible_digest(response, url, items):
    if not items or response.status_code != 200 or response.headers.get("x-recent-guides") != "v1":
        return None
    page = LivePage()
    html = response.content.decode("utf-8")
    page.feed(html)
    robots = ",".join(page.robots + [response.headers.get("x-robots-tag", "")])
    if (page.canonical != [url] or page.count != str(len(items)) or
            re.search(r"\b(noindex|none)\b", robots, re.I) or
            page.ids != [(row["id"], row["path"]) for row in items]):
        return None
    # The main block excludes CSS, navigation, tracking and generation timestamps.
    main = re.search(r"<main>.*?</main>", html, re.S)
    return hashlib.sha256(main[0].encode()).hexdigest() if main else None


def notify(storage, site, key):
    snapshot = storage.read(OUTPUT) or {}
    items = snapshot.get("items")
    if snapshot.get("version") != 1 or not items:
        return "empty"
    url = site.origin + PAGE
    digest = visible_digest(site.get(PAGE), url, items)
    if not digest:
        return "awaiting_visibility"
    if (storage.read(RECEIPT) or {}).get("digest") == digest:
        return "unchanged"
    # The deployed slot can use the builder's public proof even when a
    # separately configured notification key has been rotated. Only a matching
    # live file on this exact HTTPS host is authoritative. No key is changed.
    for candidate in dict.fromkeys((key.strip(), SITE_BUILD_KEY)):
        if not re.fullmatch("[a-zA-Z0-9-]{8,128}", candidate):
            continue
        key_path = "/" + candidate + ".txt"
        proof = site.get(key_path)
        if proof.status_code == 200 and proof.content.decode("utf-8-sig").strip() == candidate:
            key = candidate
            break
    else:
        raise ValueError("Public site verification pending")
    result = site.site.post("https://api.indexnow.org/indexnow", timeout=(5, 20), allow_redirects=False, json={
        "host": urlsplit(site.origin).hostname, "key": key, "keyLocation": site.origin + key_path, "urlList": [url],
    })
    if result.status_code not in (200, 202):
        print("Notification HTTP status", result.status_code)
        raise RuntimeError("IndexNow did not acknowledge")
    receipt = dict(version=1, digest=digest, acknowledged_at=iso(datetime.now(timezone.utc)), status=result.status_code)
    storage.client.put_object(Bucket=storage.bucket, Key=RECEIPT, Body=json.dumps(receipt).encode(),
                              ContentType="application/json", CacheControl="private, no-store")
    if receipt != storage.read(RECEIPT):
        raise ValueError("Missing receipt")
    return "acknowledged_" + str(result.status_code)


if __name__ == "__main__":
    try:
        print(notify(Storage(), PublicSite(os.environ["PORTAL_SITE_URL"]), os.getenv("INDEXNOW_KEY", "")))
    except Exception as exc:
        print("Notification deferred (" + type(exc).__name__ + "). Will retry next refresh.", file=sys.stderr)
        sys.exit(1)
