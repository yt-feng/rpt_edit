#!/usr/bin/env python3
"""Select eligible records and reconcile the primary queue."""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import tempfile
import time
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import requests

from buffer_articles import BRAND, candidates, is_public, social_headline

SHANGHAI = ZoneInfo("Asia/Shanghai")
DAY = timedelta(days=1)
LOOKBACK = 7
QUEUE_LIMIT = 10
# A full day between Shorts also prevents two attempts across midnight.
CADENCE = {"twitter": 144, "linkedin": 288, "youtube": 1440}
ACTIVE = {"scheduled", "sending", "needs_approval"}
POST_FIELDS = "id channelId status text dueAt sentAt schedulingType"
SNAPSHOT = """
query Distribution($org: OrganizationId!, $ids: [ChannelId!]!, $since: DateTime!, $after: String) {
  channels(input:{organizationId:$org}) {
    id service isLocked isDisconnected isQueuePaused allowedActions
  }
  queue: posts(first:100, input:{organizationId:$org,filter:{
    channelIds:$ids,status:[scheduled,sending]}}) {
    edges { node { FIELDS } } pageInfo { hasNextPage }
  }
  approvals: posts(first:100, input:{organizationId:$org,filter:{
    channelIds:$ids,status:[needs_approval]}}) {
    edges { node { FIELDS } } pageInfo { hasNextPage }
  }
  history: posts(first:100,after:$after,input:{organizationId:$org,filter:{
    channelIds:$ids,status:[sent,error],dueAt:{start:$since}}}) {
    edges { node { FIELDS } } pageInfo { hasNextPage endCursor }
  }
}
""".replace("FIELDS", POST_FIELDS)
LIMITED_SNAPSHOT = SNAPSHOT.replace(
    "isQueuePaused allowedActions",
    "isQueuePaused allowedActions weeklyPostingLimit { limit scheduled sent }",
)
# Rich readback is opt-in on dry runs. Do not print titles, links or post IDs.
INSPECT_SNAPSHOT = LIMITED_SNAPSHOT.replace(POST_FIELDS, POST_FIELDS + " externalLink").replace(
    POST_FIELDS, POST_FIELDS + " assets { mimeType } metadata { ... on YoutubePostMetadata { title } }", 1,
)
ORGANIZATIONS = "query Limits { account { organizations { id limits { scheduledPosts } } } }"
CREATE = """
mutation Distribute($input:CreatePostInput!) {
  createPost(input:$input) {
    __typename
    ... on PostActionSuccess { post { FIELDS } }
    ... on MutationError { message }
  }
}
""".replace("FIELDS", POST_FIELDS)


EDIT = """
mutation Revise($input:EditPostInput!) {
  editPost(input:$input) {
    __typename
    ... on PostActionSuccess { post { FIELDS } }
  }
}
""".replace("FIELDS", POST_FIELDS)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def instant(post):
    value = post.get("sentAt") or post["dueAt"]
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(SHANGHAI)


class DistributionError(Exception):
    """Only fixed public diagnostics may be raised here. Never log API payloads."""


def restricted_automatic_video(raw):
    """Check the provider's own public incident feed, never follow item links."""
    if len(raw) > 256 * 1024 or b"<!DOCTYPE" in raw.upper() or b"\0" in raw:
        raise ValueError("invalid status document")
    items = ElementTree.fromstring(raw).findall("./channel/item")
    if not items:
        raise ValueError("empty status document")
    for item in items:
        title = (item.findtext("title") or "").casefold()
        if "youtube shorts" not in title:
            continue
        body = html.unescape(re.sub("<[^>]+>", " ", item.findtext("description") or ""))
        body = " ".join(body.casefold().replace("’", "'").split())
        if not body.startswith("status: "):
            raise ValueError("unknown status document")
        if re.match(r"status: (resolved|completed)\b", body):
            continue
        free = body.partition("free plan")[2].partition("paid plan")[0]
        if "temporary limits on publishing" in title or (
            "automatic publishing" in free and any(x in free for x in ("unavailable", "not available", "isn't available"))
        ):
            return True
    return False


def video_restriction_active(api):
    # A separate unauthenticated GET. Do not forward request credentials,
    # trust redirects, or expose text from the feed in a public summary.
    for attempt in range(2):
        try:
            with requests.get("https://status.buffer.com/feed.rss", timeout=(4, 8),
                              allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    raise ValueError("unexpected status")
                raw = bytearray()
                for block in response.iter_content(8192):
                    raw.extend(block)
                    if len(raw) > 256 * 1024:
                        raise ValueError("oversized status")
                limited = restricted_automatic_video(bytes(raw))
                break
        except (requests.RequestException, ElementTree.ParseError, ValueError, LookupError):
            if attempt:
                raise DistributionError("automatic delivery status unavailable") from None
            time.sleep(2)
    if not limited:
        return False
    orgs = api.graphql(ORGANIZATIONS, {})["account"]["organizations"]
    limits = [row["limits"]["scheduledPosts"] for row in orgs if row["id"] == api.org]
    if len(limits) != 1 or type(limits[0]) is not int or limits[0] <= 0:
        raise DistributionError("unable to verify queue allowance")
    # The free tier has a ten-item queue per channel. Use the raw account
    # allowance, never the smaller local scheduling target for paid plans.
    return limits[0] == 10


def public_status(message):
    """Keep the hosted summary useful without printing provider and record identifiers."""
    for i, service in enumerate(CADENCE, 1):
        message = re.sub(rf"\b{service}\b", f"Route {i}", message, flags=re.I)
    message = re.sub(r"\b\d{8}-[0-9a-f]{16}\b", "[record]", message)
    message = re.sub(r"\b\d{4}-\d{2}-\d{2} \d\d:\d\d(?: Beijing)?", "[slot]", message)
    return (message.replace("Buffer research copy", "Source records")
            .replace("Buffer API remaining", "Requests remaining")
            .replace("Buffer", "Queue").replace("createPost", "write")
            .replace("verified public pages", "verified sources")
            .replace("title, description and video verified", "metadata and attachment verified")
            .replace(" on automatic posts", "").replace("No new posts", "No new records"))


def log(message):
    message = public_status(message)
    print(message, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(message, file=summary)


def free_budget(headers, channel_count):
    """Return remaining requests and usable requests above the free reserve."""
    h = {k.lower(): str(v) for k, v in headers.items()}
    windows = {"15m": 150, "24h": 600, "30d": min(3, max(1, channel_count)) * 1000}
    credit = max(0, int(h.get("buffer-ratelimit-credits", "0")))
    def parse(header, field):
        result = {}
        for label, value in re.findall(r'"(15m|24h|30d)"\s*;\s*' + field + r'\s*=\s*(\d+)\b', h.get(header, "")):
            result[label] = min(int(value), result.get(label, int(value)))
        return result
    remaining = parse("ratelimit", "r")
    limits = parse("ratelimit-policy", "q")
    if not remaining and h.get("x-ratelimit-remaining", "").isdigit():
        remaining["30d"] = int(h["x-ratelimit-remaining"])
        if h.get("x-ratelimit-limit", "").isdigit():
            limits["30d"] = int(h["x-ratelimit-limit"])
    left, room = [], []
    for name, value in remaining.items():
        extra = 0 if name == "15m" else credit
        cap = max(0, limits.get(name, windows[name] + extra) - extra)
        free = min(cap, max(0, value - extra))
        left.append(free)
        room.append(max(0, free - (cap + 9) // 10))
    return (min(left), min(room)) if left else (None, None)


class Buffer:
    def __init__(self, key, config, *, services=None):
        self.channels = {s: config[s] for s in (CADENCE if services is None else services)}
        ids = set(self.channels.values())
        if not key or not ids or not all(ids) or len(ids) != len(self.channels):
            raise DistributionError("incomplete channel configuration")
        self.headers = {"Authorization": "Bearer " + key}
        self.remaining = None
        self.free_headroom = None
        self.snapshot_pages = 1
        self.capacity = QUEUE_LIMIT
        self.weekly = {}
        self.query = SNAPSHOT
        self.org = config.get("organizationId")
        if services is not None:
            # Only resolve a missing organization when the credential has exactly one.
            self.query = LIMITED_SNAPSHOT
            orgs = self.graphql(ORGANIZATIONS, {})["account"]["organizations"]
            matches = [org for org in orgs if not self.org or org["id"] == self.org]
            if len(matches) != 1:
                raise DistributionError("ambiguous organization")
            self.org = matches[0]["id"]
            self.capacity = min(QUEUE_LIMIT, matches[0]["limits"]["scheduledPosts"])
        if not self.org or self.capacity < 1:
            raise DistributionError("incomplete channel configuration")

    def request(self, url, *, read=False, upload_headers=None, **kwargs):
        # Only read queries can be automatically retried. A timed-out create may
        # already exist on Buffer, so reconcile against the queue before any refill.
        for attempt in range(3 if read else 1):
            try:
                response = requests.post(url, headers={**self.headers, **(upload_headers or {})}, allow_redirects=False,
                                         timeout=(8, 90), **kwargs)
                if response.status_code < 500 or not read or attempt == 2:
                    if not 200 <= response.status_code < 300:
                        raise DistributionError(f"Buffer HTTP {response.status_code}")
                    if not upload_headers:
                        left, room = free_budget(response.headers, len(self.channels))
                        if room is not None:
                            self.remaining, self.free_headroom = left, room
                        elif self.free_headroom is not None:
                            self.free_headroom = max(0, self.free_headroom - 1)
                    return response.json()
            except (requests.RequestException, ValueError):
                if not read or attempt == 2:
                    raise DistributionError("Buffer response unavailable") from None
            time.sleep(2 ** attempt)

    def graphql(self, query, variables):
        if self.remaining is not None and self.remaining < 3:
            raise DistributionError("Buffer request budget exhausted")
        data = self.request("https://api.buffer.com", read=query in (SNAPSHOT, LIMITED_SNAPSHOT, INSPECT_SNAPSHOT, ORGANIZATIONS),
                            json={"query": query, "variables": variables})
        if data.get("errors") or not data.get("data"):
            raise DistributionError("Buffer GraphQL request rejected")
        return data["data"]

    def snapshot(self, now):
        variables = {"org": self.org, "ids": list(self.channels.values()),
                     "since": stamp(now - (LOOKBACK + 1) * DAY), "after": None}
        history = {}
        for page_number in range(1, 13):
            page = self.graphql(self.query, variables)
            self.snapshot_pages = page_number
            if any(page[group]["pageInfo"]["hasNextPage"] for group in ("queue", "approvals")):
                raise DistributionError("incomplete Buffer queue")
            for edge in page["history"]["edges"]:
                post = edge["node"]
                history[post["id"]] = post
            info = page["history"]["pageInfo"]
            if not info["hasNextPage"]:
                break
            variables["after"] = info["endCursor"]
        else:
            raise DistributionError("incomplete Buffer history")
        # Combining needs_approval with scheduled hides scheduled posts on the live API.
        for edge in page["queue"]["edges"] + page["approvals"]["edges"]:
            post = edge["node"]
            history[post["id"]] = post
        self.weekly = {c["id"]: c["weeklyPostingLimit"] for c in page["channels"]
                       if c.get("weeklyPostingLimit") is not None}
        allowed = {c["service"] for c in page["channels"]
                   if c["id"] == self.channels.get(c["service"])
                   and "scheduleUpdates" in c["allowedActions"]
                   and not (c["isLocked"] or c["isDisconnected"] or c["isQueuePaused"])}
        return allowed, list(history.values())

    def upload(self, path):
        def encode(value):
            return base64.b64encode(value.encode()).decode("ascii")

        size = path.stat().st_size
        if not 0 < size <= 100 * 1024 ** 2:
            raise DistributionError("invalid video size")
        with path.open("rb") as stream:
            asset = self.request("https://uploads.buffer.com/uploads", data=stream,
                                 upload_headers={
                                     "Tus-Resumable": "1.0.0",
                                     "Content-Type": "application/offset+octet-stream",
                                     "Upload-Length": str(size),
                                     "Upload-Metadata": f"filename {encode(path.name)},organizationId {encode(self.org)}",
                                 })
        if asset.get("type") != "video" or asset.get("status") != "ready" or not asset.get("id"):
            raise DistributionError("Buffer video is not ready")
        return asset["id"]

    def create(self, service, article, due, *, copy=None):
        payload = {"channelId": self.channels[service], "text": copy or article.text(service),
                   "mode": "customScheduled", "schedulingType": "automatic", "dueAt": stamp(due)}
        if service == "youtube":
            from buffer_short import render_short
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / f"{article.slug}.mp4"
                render_short(article.title, article.paragraphs, path)
                asset = self.upload(path)
            payload["assets"] = [{"video": {"id": asset}}]
            payload["metadata"] = {"youtube": {
                "title": article.video_title, "type": "short", "categoryId": "27",
                "privacy": "public", "madeForKids": False, "embeddable": True,
                "isAiGenerated": True, "license": "youtube", "notifySubscribers": True,
            }}
        return self.submit(payload, due, article.slug)

    def submit(self, payload, due, public_reference=None):
        # Rendering can take longer on shared runners. Never submit a past slot.
        if due <= datetime.now(SHANGHAI) + timedelta(seconds=45):
            raise DistributionError("schedule too close, replan next run")
        result = self.graphql(CREATE, {"input": payload})["createPost"]
        if result["__typename"] == "InvalidInputError":
            # Only fixed labels can reach the log. Never echo provider text.
            message = str(result.get("message", "")).casefold()
            length = " (character limit)" if "character" in message and "280" in message else ""
            if not length:
                for hint, label in (("free plan", "plan"), ("notify me", "delivery mode"),
                                    ("automatic publishing", "delivery mode"), ("limit", "quota"),
                                    ("title", "title"), ("video", "attachment"), ("dueat", "time")):
                    if hint in message:
                        length = f" ({label})"
                        break
            reference = f" for {public_reference}" if public_reference else ""
            raise DistributionError(f"createPost rejected: InvalidInputError{length}{reference}")
        if result["__typename"] != "PostActionSuccess":
            raise DistributionError("createPost rejected: " + result["__typename"])
        post = result["post"]
        if (post["channelId"] != payload["channelId"] or post["status"] != "scheduled"
                or post["schedulingType"] != "automatic" or abs(instant(post) - due) > timedelta(seconds=60)):
            raise DistributionError("unexpected scheduling receipt")
        return post


def edit_scheduled(api, existing, payload, at):
    # Never change time, target or publishing mode during an in-place correction.
    if at <= datetime.now(at.tzinfo) + timedelta(minutes=2):
        raise DistributionError("too close to delivery to edit")
    update = {"id": existing["id"], "text": payload["text"]}
    if "assets" in payload:
        update["assets"] = payload["assets"]
    result = api.graphql(EDIT, {"input": update})["editPost"]
    if result["__typename"] != "PostActionSuccess":
        raise DistributionError("edit rejected: " + result["__typename"])
    post = result["post"]
    if post["id"] != existing["id"] or post["channelId"] != existing["channelId"]:
        raise DistributionError("edit receipt mismatch")
    return post


def same_copy(expected, actual):
    """Allow only whitespace normalization and the built-in link shortener."""
    def normalize(value):
        return " ".join(value.split())

    expected, actual = normalize(expected), normalize(actual or "")
    if expected == actual:
        return True
    prefix, sep, _ = expected.rpartition(" https://")
    return bool(sep and actual.startswith(prefix + " ") and
                re.fullmatch(r"https://buff[.]ly/[a-zA-Z0-9_-]+", actual[len(prefix) + 1:]))


def has_credit(p):
    return any(line.strip().startswith(BRAND + " ") for line in (p.get("text") or "").splitlines())


def video_attached(post):
    return any(a["mimeType"].startswith("video/") for a in post.get("assets", []))


def log_label_counts(service, rows):
    scheduled = [p for p in rows if p["status"] == "scheduled"]
    count = sum(p.get("schedulingType") == "automatic"
                and has_credit(p)
                for p in scheduled)
    log(f"- {service} current credit on automatic posts {count}/{len(scheduled)}")
    delivered = [p for p in rows if p["status"] == "sent"
                 and p.get("schedulingType") == "automatic" and has_credit(p)]
    log(f"- {service} sent with current credit {len(delivered)}")
    if any("externalLink" in p for p in rows):
        # A linked receipt is stronger evidence than the queue status alone.
        # Report only its count on the existing read-only inspection.
        linked = sum(bool((p.get("externalLink") or "").strip()) for p in delivered)
        log(f"- {service} recent public receipts {linked}")
    if service == "youtube" and scheduled and "assets" in scheduled[0]:
        matches = sum(video_attached(p) and ((p.get("metadata") or {}).get("title") or "").endswith(" · " + BRAND)
                      and has_credit(p) for p in scheduled)
        log(f"- {service} title, description and video verified {matches}/{len(scheduled)}")


def correct_queue(api, now, pool, pins, *, apply=False, verify=is_public):
    """Correct only previously recorded text deliveries. Never refill or touch video."""
    old = pins["previous"]
    slots_by_service = pins["slots"]
    if (not isinstance(old, str) or not old.strip() or old == BRAND or not slots_by_service
            or not set(slots_by_service) <= {"twitter", "linkedin"}):
        raise DistributionError("invalid correction settings")
    allowed, posts = api.snapshot(now)
    articles = {a.slug: a for a in pool if not a.needs_review()}
    checks, edits, receipts = {}, [], {}
    for service, pins_by_time in slots_by_service.items():
        if service not in allowed or not 1 <= len(pins_by_time) <= QUEUE_LIMIT:
            raise DistributionError("correction target unavailable")
        channel = api.channels[service]
        rows = [p for p in posts if p["channelId"] == channel and p["status"] == "scheduled"
                and p.get("dueAt") and not p.get("sentAt") and p.get("schedulingType") == "automatic"]
        count = 0
        for clock, slug in sorted(pins_by_time.items()):
            matches = [p for p in rows if instant(p).strftime("%Y-%m-%dT%H:%M") == clock]
            if len(matches) != 1 or slug not in articles:
                raise DistributionError("missing or ambiguous correction target")
            row = matches[0]
            at = instant(row)
            if not now + timedelta(minutes=5) < at <= now + DAY:
                raise DistributionError("outside correction window")
            article = articles[slug]
            previous = article.text(service, label=old)
            marker = f"\n\n{old} "
            if previous.count(marker) != 1:
                raise DistributionError("ambiguous credit")
            text = previous.replace(marker, f"\n\n{BRAND} ")
            if same_copy(text, row.get("text")):
                continue
            if not same_copy(previous, row.get("text")):
                raise DistributionError("prior copy changed")
            if slug not in checks:
                checks[slug] = verify(article)
            if not checks[slug]:
                raise DistributionError("source unavailable for correction")
            edits.append((row, text, at))
            count += 1
        log(f"- {service} matched for revision {count}")
    if apply and edits:
        if api.remaining is not None and api.remaining < len(edits) + 3:
            raise DistributionError("insufficient budget for corrections")
        for row, text, at in edits:
            reply = edit_scheduled(api, row, {"text": text}, at)
            receipts[reply["id"]] = (row["channelId"], text, at)
        _, posts = api.snapshot(datetime.now(SHANGHAI))
        current = {p["id"]: p for p in posts}
        for pid, (channel, expected, at) in receipts.items():
            p = current.get(pid)
            if (not p or p["status"] != "scheduled" or p["channelId"] != channel
                    or p.get("schedulingType") != "automatic" or p.get("sentAt")
                    or not p.get("dueAt") or instant(p) != at or not same_copy(expected, p.get("text"))):
                raise DistributionError("correction readback mismatch")
    for service, channel in api.channels.items():
        log_label_counts(service, [p for p in posts if p["channelId"] == channel])
    log(f"- {'Revised and verified' if apply else 'Would revise'} {len(edits)}. No new posts.")
    return True


def slots(service, now, posts, *, stock=None):
    """Fill only the coming day. Count manual items too, even on paused/error runs."""
    free = QUEUE_LIMIT - sum(p["status"] in ACTIVE for p in posts)
    if free <= 0:
        return []
    # An overdue Short may still go out after midnight. Wait for its receipt
    # before anchoring the next day to a potentially stale due time.
    if service == "youtube" and any(
        p["status"] in ACTIVE and (not p.get("dueAt") or instant(p) <= now)
        for p in posts
    ):
        return []
    gap = timedelta(minutes=CADENCE[service])
    if stock is not None:
        # Slow down when there is less than two days of material left.
        gap = max(gap, DAY / max(1, stock // 2))
    lead = timedelta(minutes=5 if service == "youtube" else 3)
    cursor = now.replace(second=0, microsecond=0) + lead
    # A Short rejected at publication still occupies its original time slot.
    occupied = sorted(instant(p) for p in posts
                      if (service == "youtube" or p["status"] != "error")
                      and (p.get("sentAt") or p.get("dueAt")))
    result = []
    while cursor < now + DAY and len(result) < free:
        overlap = [dt for dt in occupied if abs(cursor - dt) < gap]
        if overlap:
            cursor = max(overlap) + gap
            if service == "youtube" and (cursor.second or cursor.microsecond):
                cursor = cursor.replace(second=0, microsecond=0) + timedelta(minutes=1)
            continue
        result.append(cursor)
        cursor += gap
    return result


def used(article, posts):
    # Keep matching old posts and rewritten headlines even after link shortening.
    slugs = {article.slug, *article.related_slugs}
    titles = {article.title, *article.related_titles}
    titles |= {social_headline(t) for t in titles}
    for p in posts:
        text = p.get("text") or ""
        first = text.strip().partition("\n")[0].strip()
        if first in titles or any(slug in text for slug in slugs):
            return True
        # Shorts descriptions and compact X posts start with the evidence.
        if len(first) >= 20 and article.paragraphs[0].startswith(first):
            return True
    return False


def choose(pool, count, checks, verify, *, service=None):
    selected = []
    missing = Counter()
    for article in pool:
        if len(selected) == count:
            break
        if article.needs_review() or (service == "twitter" and not article.twitter_copy()):
            continue
        if service == "youtube":
            from buffer_short import can_render_short
            description = article.text(service)
            if (len(article.video_title) > 100 or any(c in description + article.video_title for c in "<>")
                    or not can_render_short(article.title, article.paragraphs)):
                continue
        # A fresh day can be archived hours before the website deploys.
        # Sample that day, then look for live pages from previous editions.
        day = article.slug[:8]
        if article.slug not in checks:
            if missing[day] >= 4:
                continue
            checks[article.slug] = verify(article)
        if not checks[article.slug]:
            missing[day] += 1
        else:
            selected.append(article)
    return selected


def delivery_alerts(errors, *, ledger=None, apply=False, acknowledge=None):
    """Deduplicate delayed delivery errors only. Never clear an operational failure."""
    if not errors:
        return False
    seen = set()
    if ledger and ledger.exists():
        try:
            seen = set(ledger.read_text(encoding="ascii").splitlines())
        except (OSError, UnicodeError):
            log("- Buffer delivery history unreadable, treating failures as new")
    # A manual retry of the same post at a different time is a new attempt.
    current, reviewed = set(), set()
    for service, post in errors:
        at = instant(post)
        identity = f"{post['channelId']}:{post['id']}:{stamp(at)}"
        key = hashlib.sha256(identity.encode()).hexdigest()
        current.add(key)
        if acknowledge == f"{service}@{at:%Y-%m-%dT%H:%M}":
            reviewed.add(key)
        status = "previously reported" if key in seen else "unreported"
        log(f"- {service} delivery failed {at:%Y-%m-%d %H:%M} Beijing ({status})")
    if acknowledge and len(reviewed) != 1:
        raise DistributionError("expected exactly one matching delivery error")
    new = (current if apply else reviewed) - seen
    if new and ledger and (apply or acknowledge):
        # Cache only digests, bounded by the current 24-hour snapshot.
        ledger.write_text("\n".join(sorted((current & seen) | new)) + "\n", encoding="ascii")
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print("save_alerts=true", file=output)
        if acknowledge:
            log(f"- Acknowledged {len(new)} previously reviewed delivery failure(s)")
    return bool(new and apply)


def distribute(api, now, pool, *, apply=False, verify=is_public, ledger=None, acknowledge=None,
               video_gate=None):
    allowed, posts = api.snapshot(now)
    eligible = [a for a in pool if not a.needs_review()]
    log(f"- Buffer research copy: {len(eligible)} eligible, {len(pool) - len(eligible)} held for review")
    checks, created, failures = {}, {}, []
    for service, channel in api.channels.items():
        rows = [p for p in posts if p["channelId"] == channel]
        if service not in allowed:
            log(f"- {service} unavailable, locked or paused")
            failures.append(service)
            continue
        try:
            available = [a for a in eligible if not used(a, rows)]
            due = slots(service, now, rows, stock=len(available))
            if service == "youtube":
                log(f"- youtube minimum gap {CADENCE[service]} min, open slots in next 24h {len(due)}")
                if acknowledge and os.environ.get("QUEUE_MEDIA_READY", "true") != "true":
                    log("- media tools unavailable for preview")
                    continue
                if due and video_gate and video_gate(api):
                    log("- youtube deferred: provider restriction on automatic delivery. No upload or write. "
                        "Will check again on the next reconciliation.")
                    continue
            selected = choose(available, len(due), checks, verify, service=service)
            if due and not selected and not any(p["status"] in ACTIVE for p in rows):
                raise DistributionError("no eligible published article")
            for article, at in zip(selected, due):
                label = f"{service} {at:%Y-%m-%d %H:%M}"
                if apply:
                    post = api.create(service, article, at)
                    created[post["id"]] = (service, article)
                    log("- scheduled " + label)
                else:
                    log("- preview " + label)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, DistributionError) else type(exc).__name__
            log(f"- {service} stopped ({reason})")
            failures.append(service)
    if apply and (created or failures):
        _, posts = api.snapshot(datetime.now(SHANGHAI))
        indexed = {p["id"]: p for p in posts}
        for post_id, (service, article) in created.items():
            item = indexed.get(post_id)
            if (not item or item["channelId"] != api.channels[service] or not used(article, [item])
                    or item["status"] not in {"scheduled", "sending", "sent"}
                    or item["schedulingType"] != "automatic"):
                log(f"- {service} could not verify the new scheduling receipt")
                failures.append(service)
    errors = []
    for service, channel in api.channels.items():
        recent = [p for p in posts if p["channelId"] == channel and
                  (p["status"] in ACTIVE or instant(p) >= now - DAY)]
        counts = Counter(p["status"] for p in recent)
        log_label_counts(service, recent)
        log(f"- {service} scheduled {counts['scheduled']}, sent over 24h {counts['sent']}, errors {counts['error']}")
        errors.extend((service, p) for p in recent if p["status"] == "error")
    new_errors = delivery_alerts(errors, ledger=ledger, apply=apply, acknowledge=acknowledge)
    log(f"- Buffer API remaining {api.remaining}, verified public pages {sum(checks.values())}")
    return not failures and not new_errors


def main(argv=None, *, key=None, raw=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="actually submit posts")
    mode.add_argument("--acknowledge", help="mark one reviewed delivery error in preview")
    parser.add_argument("--alert-ledger", type=Path)
    args = parser.parse_args(argv)
    if args.acknowledge and not args.alert_ledger:
        parser.error("--acknowledge requires --alert-ledger")
    now = datetime.now(SHANGHAI)
    log("### Queue reconciliation")
    if key is None:
        key = os.environ.pop("BUFFER_API_KEY")
    if raw is None:
        raw = os.environ.pop("BUFFER_CHANNELS_JSON")
    api = Buffer(key, json.loads(raw))
    if os.environ.pop("CORRECT_QUEUE", "") == "true":
        if args.acknowledge:
            parser.error("correction does not acknowledge delivery errors")
        pins = json.loads(os.environ.pop("CORRECTION_CONFIG"))
        return 0 if correct_queue(api, now, candidates(now.date(), LOOKBACK), pins, apply=args.apply) else 1
    if args.acknowledge:
        return 0 if distribute(api, now, candidates(now.date(), LOOKBACK), ledger=args.alert_ledger,
                               acknowledge=args.acknowledge, video_gate=video_restriction_active) else 1
    from queue_daily import reconcile
    return 0 if reconcile(api, now, candidates(now.date(), LOOKBACK), apply=args.apply,
                          video_gate=video_restriction_active, ledger=args.alert_ledger) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        log(str(error) if isinstance(error, DistributionError) else type(error).__name__)
        raise SystemExit(1)
