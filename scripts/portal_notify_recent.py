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
LATEST_PAGE = "/reports/latest/"
LATEST_OUTPUT = "_discovery/latest-reports/v1.json"
LATEST_RECEIPT = "_discovery/latest-reports/indexnow-v1.json"
RECEIPT = "_discovery/recent-guides/indexnow-v1.json"
DELIVERY = "_discovery/release-coverage/v1.json"


class LivePage(HTMLParser):
    def __init__(self, latest=False):
        self.latest = latest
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
        if tag == "body" and attrs.get("data-latest-reports" if self.latest else "data-recent-guides") == "v1":
            self.count = attrs.get("data-latest-count" if self.latest else "data-recent-count")
        key = "data-report" if self.latest else "data-guide"
        if tag == "a" and attrs.get(key):
            self.ids.append((attrs[key], attrs.get("href")))


def visible_digest(response, url, items, latest=False):
    if not items or response.status_code != 200 or response.headers.get("x-latest-reports" if latest else "x-recent-guides") != "v1":
        return None
    page = LivePage(latest)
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


def notify(storage, site, key, latest=False):
    receipt_key = LATEST_RECEIPT if latest else RECEIPT
    snapshot = storage.read(LATEST_OUTPUT if latest else OUTPUT) or {}
    items = snapshot.get("items")
    if snapshot.get("version") != 1 or not items:
        return "empty"
    path = LATEST_PAGE if latest else PAGE
    url = site.origin + path
    digest = visible_digest(site.get(path), url, items, latest)
    if not digest:
        return "awaiting_visibility"
    prior = storage.read(receipt_key) or {}
    if prior.get("digest") == digest:
        return "unchanged"
    urls = [url]
    # The separate latest list contains verified, public canonical report pages
    # only. Submit additions, never old related links or unverified detail paths.
    seen = []
    if latest:
        seen = prior.get("submitted_ids", [])
        deliveries = (storage.read(DELIVERY) or {}).get("recent", {})
        for row in items:
            rid = row["id"]
            if not re.fullmatch(r"[0-9a-f]{24}", rid) or row["path"] != "/reports/" + rid + ".html":
                raise ValueError("Non-public report path")
            # A catalog entry can appear on this list after the release scan.
            # Never replay a confirmed or uncertain delivery to fill a list slot.
            if rid not in seen and deliveries.get(row["path"], {}).get("stage") not in ("accepted", "sending", "unknown"):
                if not site.live(rid):
                    raise ValueError("Report not visible")
                urls.append(site.origin + row["path"])
        seen = list(dict.fromkeys([r["id"] for r in items if site.origin + r["path"] in urls] + seen))[:300]
    result = send_verified_urls(site, proof_key(site, key), urls)
    if result.status_code not in (200, 202):
        print("Notification HTTP status", result.status_code)
        raise RuntimeError("IndexNow did not acknowledge")
    receipt = dict(version=1, digest=digest, acknowledged_at=iso(datetime.now(timezone.utc)), status=result.status_code)
    if latest:
        receipt.update(submitted_ids=seen, notified_count=len(urls))
    storage.client.put_object(Bucket=storage.bucket, Key=receipt_key, Body=json.dumps(receipt).encode(),
                              ContentType="application/json", CacheControl="private, no-store")
    if receipt != storage.read(receipt_key):
        raise ValueError("Missing receipt")
    return "acknowledged_" + str(result.status_code)


def proof_key(site, key):
    # The deployed slot can use the builder's public proof even when a
    # separately configured notification key has been rotated. Only a matching
    # live file on this exact HTTPS host is authoritative. No key is changed.
    for candidate in dict.fromkeys((key.strip(), SITE_BUILD_KEY)):
        if not re.fullmatch("[a-zA-Z0-9-]{8,128}", candidate):
            continue
        key_path = "/" + candidate + ".txt"
        proof = site.get(key_path)
        if proof.status_code == 200 and proof.content.decode("utf-8-sig").strip() == candidate:
            return candidate
    raise ValueError("Public site verification pending")


def send_verified_urls(site, key, urls):
    if not urls or not all(url.startswith(site.origin + "/") for url in urls):
        raise ValueError("Missing or foreign URL")
    return site.site.post("https://api.indexnow.org/indexnow", timeout=(5, 20), allow_redirects=False, json={
        "host": urlsplit(site.origin).hostname, "key": key, "keyLocation": site.origin + "/" + key + ".txt", "urlList": urls,
    })


if __name__ == "__main__":
    try:
        print(notify(Storage(), PublicSite(os.environ["PORTAL_SITE_URL"]), os.getenv("INDEXNOW_KEY", ""), latest=sys.argv[1:] == ["--latest"]))
    except Exception as exc:
        print("Notification deferred (" + type(exc).__name__ + "). Will retry next refresh.", file=sys.stderr)
        sys.exit(1)
