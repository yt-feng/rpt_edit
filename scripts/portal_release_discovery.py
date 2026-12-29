"""Track first appearances on a stable published release, independent of list sizes.

Only public canonical pages are eligible. Bootstrap records fingerprints, never
submits history. The private ledger distinguishes HTTP receipts from indexing.
"""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
import os
import re
import sys
import time
from urllib.parse import parse_qs, urljoin, urlsplit
from xml.etree import ElementTree as ET

from portal_notify_recent import DELIVERY, LATEST_RECEIPT, proof_key, send_verified_urls
from portal_recent_guides import PublicSite, Storage

NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
SCRIPT = "zh-Hant"
REPORT = re.compile(r"/reports/([0-9a-f]{24})\.html")
ARTICLE = re.compile(r"/blog/(?:[a-z]{3}-)?20[0-9]{6}-[0-9a-f]{16}\.html")
SHARD = re.compile(r"/sitemap-(reports|blog)-([1-9][0-9]{0,2})\.xml")
EDITION = "/sitemap-extended-" + SCRIPT + ".xml"
BATCH = 64
RETRY = (1800, 7200, 21600)
KEEP = 63 * 86400


def token(value):
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def document(site, path):
    response = site.get(path)
    if response.status_code != 200 or len(response.content) > 4 * 1024 * 1024:
        raise ValueError("Missing public document")
    return response.content


def release(site):
    state = json.loads(document(site, "/.well-known/edge-state"))
    if (state.get("schema_version") != 1 or state.get("slot") not in ("a", "b")
            or not re.fullmatch("[a-f0-9]{32}", state.get("release_id", ""))
            or not re.fullmatch("[a-f0-9]{64}", state.get("tree_sha256", ""))):
        raise ValueError("Invalid release state")
    return state["release_id"] + ":" + state["tree_sha256"]


def locations(site, path, index=False):
    body = document(site, path)
    if b"<!" in body or b"\0" in body:
        raise ValueError("Unsupported XML")
    root = ET.fromstring(body.decode("utf-8"))
    if root.tag != NS + ("sitemapindex" if index else "urlset") or not 0 < len(root) <= 50000:
        raise ValueError("Unexpected inventory")
    found = set()
    for node in root:
        loc = node.findtext(NS + "loc") or ""
        if (node.tag != NS + ("sitemap" if index else "url") or len(node.findall(NS + "loc")) != 1
                or not loc.startswith(site.origin + "/") or loc in found):
            raise ValueError("Inconsistent location")
        found.add(loc)
        yield loc[len(site.origin):]


def kind(path):
    if REPORT.fullmatch(path):
        return "reports"
    if ARTICLE.fullmatch(path):
        return "articles"
    if path.startswith("/" + SCRIPT + "/") and ARTICLE.fullmatch(path[len(SCRIPT) + 1:]):
        return "editions"
    raise ValueError("Unrecognized public document")


def inventory(site):
    shards = {"reports": [], "blog": []}
    paths = set()
    indexes = set(locations(site, "/sitemap.xml", True))
    quality = json.loads(document(site, "/data/discovery_quality.json"))
    if quality.get("schema_version") != 1 or EDITION not in indexes:
        raise ValueError("Missing inventory reference")
    for name in indexes:
        match = SHARD.fullmatch(name)
        if match:
            shards[match[1]].append(int(match[2]))
        elif name.startswith(("/sitemap-reports-", "/sitemap-blog-")):
            raise ValueError("Unsupported shard")
    for numbers in shards.values():
        if not numbers or sorted(numbers) != list(range(1, len(numbers) + 1)):
            raise ValueError("Incomplete shard series")
    counts = dict(reports=0, articles=0, editions=0)
    for name in sorted(indexes):
        match = SHARD.fullmatch(name)
        if not match and name != EDITION:
            continue
        expected = ("articles" if match[1] == "blog" else "reports") if match else "editions"
        for path in locations(site, name):
            if path in paths or kind(path) != expected:
                raise ValueError("Inconsistent shard")
            paths.add(path)
            counts[expected] += 1
    if any(counts[k] != quality.get(k) for k in ("reports", "articles")):
        raise ValueError("Catalog changed during enumeration")
    if any(p[len(SCRIPT) + 1:] not in paths for p in paths if kind(p) == "editions"):
        raise ValueError("Missing original")
    return paths, counts


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.canonical, self.robots, self.bodies, self.links = [], [], [], []
        self.in_heading = self.heading = self.article = False
        self.in_card = self.binding = False
        self.sources = []

    def handle_starttag(self, tag, attrs):
        attrs = {k: v or "" for k, v in attrs}
        if tag == "link" and "canonical" in attrs.get("rel", "").lower().split():
            self.canonical.append(attrs.get("href"))
        if tag == "meta" and attrs.get("name", "").lower() in ("googlebot", "bingbot", "robots"):
            self.robots.append(attrs.get("content", ""))
        if tag == "body":
            self.bodies.append(attrs)
        if tag == "h1":
            self.in_heading = True
        if tag == "article":
            self.article = True
        if tag == "aside" and attrs.get("data-issue-binding") == "1":
            self.in_card = self.binding = True
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
            if self.in_card:
                self.sources.append(attrs["href"])

    def handle_data(self, value):
        if self.in_heading and value.strip():
            self.heading = True

    def handle_endtag(self, tag):
        if tag == "h1":
            self.in_heading = False
        if tag == "aside":
            self.in_card = False


def detail_link(url, link, rid):
    resolved = urlsplit(urljoin(url, link))
    query = parse_qs(resolved.query)
    return (resolved.scheme == "https" and resolved.netloc == urlsplit(url).netloc
            and resolved.path == "/report.html" and query.get("id") == [rid] and "request" not in query)


def check(site, path):
    family = kind(path)
    response = site.get(path)
    headers = {k.lower(): v for k, v in response.headers.items()}
    if (response.status_code != 200 or not headers.get("content-type", "").lower().startswith("text/html")
            or len(response.content) > 2 * 1024 * 1024):
        return None
    page = Page()
    page.feed(response.content.decode("utf-8"))
    page.close()
    url = site.origin + path
    directives = ",".join(page.robots + [headers.get("x-robots-tag", "")])
    if (page.canonical != [url] or not page.heading or len(page.bodies) != 1
            or re.search(r"\b(noindex|none)\b", directives, re.I)
            or re.search(r'\brel\s*=\s*"?canonical\b', headers.get("link", ""), re.I)):
        return None
    body = page.bodies[0]
    if family == "reports":
        rid = REPORT.fullmatch(path)[1]
        if (body.get("data-page") != "seo-report" or body.get("data-source") != "catalog"
                or body.get("data-report-id") != rid or not any(detail_link(url, a, rid) for a in page.links)):
            return None
        return "detail"
    if not page.article or body.get("data-page") != "blog-article":
        return None
    if family == "articles" and body.get("data-source") != "blog":
        return None
    if family == "editions" and "extended-page" not in body.get("class", "").split():
        return None
    if not page.binding:
        return "article"
    if not page.sources:
        return "awaiting_source"
    if (len(page.sources) == 1 and page.sources[0].startswith(site.origin + "/")
            and REPORT.fullmatch(page.sources[0][len(site.origin):])):
        return "linked"
    return None


def save(storage, state, etag):
    data = json.dumps(state, separators=(",", ":"), sort_keys=True).encode()
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("Ledger capacity reached")
    condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
    storage.client.put_object(Bucket=storage.bucket, Key=DELIVERY, Body=data, ContentType="application/json",
                              CacheControl="private, no-store", **condition)
    readback, tag = storage.document(DELIVERY)
    if readback != state or not tag:
        raise ValueError("Unconfirmed ledger")
    return tag


def defer(row, now):
    row["attempts"] = attempt = row.get("attempts", 0) + 1
    if attempt > len(RETRY):
        row.update(stage="held")
    else:
        row.update(stage="waiting", due=now + RETRY[attempt - 1])


def refresh(storage, site, key, now, budget=200):
    deadline = time.monotonic() + budget
    state, etag = storage.document(DELIVERY)
    host = token(site.origin)
    first = state is None
    if first:
        state = dict(version=1, host=host, start=now, known=[], recent={}, release=None)
    elif (not etag or state.get("version") != 1 or state.get("host") != host or not state.get("known")
          or len(state["known"]) != len(set(state["known"]))
          or any(not re.fullmatch("[a-f0-9]{32}", x) for x in state["known"])):
        raise ValueError("Unrecognized ledger")
    current = release(site)
    recent = state["recent"]
    changed = state["release"] != current
    if changed:
        paths, totals = inventory(site)
        known = set(state["known"])
        for path in list(recent):
            row = recent[path]
            if row["stage"] in ("queued", "waiting") and path not in paths:
                row["stage"] = "withdrawn"
            if row["stage"] not in ("queued", "waiting") and row["seen"] < now - KEEP:
                del recent[path]
        if not first:
            for path in sorted(paths):
                if token(path) not in known:
                    recent[path] = dict(stage="queued", seen=now, family=kind(path))
        known.update(map(token, paths))
        state.update(release=current, known=sorted(known), totals=totals)
    due = sorted((v["seen"], p) for p, v in recent.items()
                 if v["stage"] in ("queued", "waiting") and v.get("due", 0) <= now)
    if not changed and not due:
        return "unchanged"
    latest = storage.read(LATEST_RECEIPT) or {}
    covered = set(latest.get("submitted_ids", [])) if latest.get("status") in (200, 202) else set()
    outgoing = []
    for _, path in due[:BATCH]:
        if time.monotonic() >= deadline:
            break
        row = recent[path]
        kind(path)
        try:
            label = check(site, path)
        except Exception:
            label = None
        row.update(checked=now)
        if not label:
            defer(row, now)
            continue
        row["route"] = label
        match = REPORT.fullmatch(path)
        if match and match[1] in covered:
            row.update(stage="covered", via="list")
        else:
            outgoing.append(path)
    if release(site) != current:
        raise ValueError("Release moved")
    if changed or due:
        # Retain all queued work even when key verification is unavailable.
        etag = save(storage, state, etag)
    if not outgoing:
        return "baseline" if first else "observed"
    proof = proof_key(site, key)
    if release(site) != current:
        raise ValueError("Release moved before notification")
    for path in outgoing:
        recent[path].update(stage="sending", sent=now)
    # An interrupted write/post must never turn into an automatic repeat.
    etag = save(storage, state, etag)
    try:
        response = send_verified_urls(site, proof, [site.origin + p for p in outgoing])
    except Exception:
        for path in outgoing:
            recent[path].update(stage="unknown")
        save(storage, state, etag)
        raise
    status = response.status_code
    for path in outgoing:
        row = recent[path]
        row["http"] = status
        if status in (200, 202):
            row.update(stage="accepted", acknowledged=now)
        else:
            defer(row, now)
    save(storage, state, etag)
    if status not in (200, 202):
        raise ValueError("Missing acknowledgement")
    return "acknowledged"


if __name__ == "__main__":
    try:
        refresh(Storage(), PublicSite(os.environ["PORTAL_SITE_URL"]), os.getenv("INDEXNOW_KEY", ""), int(time.time()))
        print("Publication check complete")
    except Exception:
        print("Publication check deferred", file=sys.stderr)
        sys.exit(1)
