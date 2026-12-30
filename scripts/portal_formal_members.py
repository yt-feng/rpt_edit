#!/usr/bin/env python3
"""Daily private attribution of first observed unlimited site-wide access grants.

An access audit is evidence of access, not payment. Only the canonical account
snapshot determines current access. All windows use complete Beijing days.
No raw events, account identifiers or client-supplied labels leave this job.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from portal_entry_evidence import article_entries, channel_proof, entry_summary, public_reports, report_key
from portal_entry_evidence import AI_DOMAINS, PAID, SOCIAL_TAGS, ai_entry, entry_language
from portal_growth_users_r2_bridge import client_from_env
from portal_analytics_records import decode_analytics_records

BJT = timezone(timedelta(hours=8))
DAY = timedelta(days=1)
SEARCH = timedelta(seconds=30)
AUDIT = "_account/access_audit/"
ROOTS = ("_analytics/events/", "_analytics_backup/events/")
OUT = "_analytics/formal-members/v1/"
GUIDES = "_discovery/recent-guides/v1.json"
SOURCES = set("chatgpt perplexity claude gemini copilot other_ai google bing baidu other_search social email referral campaign direct self unknown".split())
LANDINGS = set("home report institution topic index blog recent latest detail other unknown".split())
HOT = {"recent_page", "guide_link", "hot_report", "none", "unknown"}
PLACEMENTS = set(("index navigation home_hero research_intro research_limit report_detail daily_goal account_modal "
                  "research_tab home_research blog_article public_cache account membership access support "
                  "privacy refund deep_link post_download course_full feedback report_discussion english_commentary").split())
DOMAINS = {
    **AI_DOMAINS,
    "google": ("google.com",),
    "bing": ("bing.com",), "baidu": ("baidu.com",),
    "other_search": ("sogou.com", "so.com", "duckduckgo.com", "yahoo.com", "yandex.com", "yandex.ru"),
    "social": ("t.co", "x.com", "linkedin.com", "facebook.com", "zhihu.com", "weibo.com", "reddit.com", "weixin.qq.com"),
}


def instant(value):
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Timestamp requires timezone")
    return dt.astimezone(BJT)


def address(row):
    return (row.get("email") or "").strip().lower()


def unlimited(state):
    limit = state.get("download_limit")
    return (state.get("access_mode") == "all" and type(limit) is int and limit == 0
            and state.get("source") != "vid2ppt_trial" and state.get("duration_value") != "trial_3d")


def formal(state, when):
    end = instant(state.get("current_period_end"))
    return bool(unlimited(state) and state.get("status") == "active"
                and (state.get("lifetime") is True or (end and end > when)))


def accounts(snapshot):
    rows = snapshot["users"]
    if (snapshot.get("schema") != "portal-growth-current-users-v1" or snapshot.get("complete") is not True
            or not rows or len(rows) != snapshot["user_count"] or not instant(snapshot["generated_at"])):
        raise ValueError("Incomplete account directory")
    counts = Counter(address(row) for row in rows)
    seen = set()
    result = []
    for row in rows:
        access = row["effective_access"]
        if (not row["id"] or row["id"] in seen or type(row["disabled"]) is not bool
                or row["role"] not in {"user", "operator", "super"} or type(access["active"]) is not bool
                or type(access["download_limit"]) is not int or access.get("source") == "error"):
            raise ValueError("Invalid account snapshot")
        seen.add(row["id"])
        if row["role"] != "user":
            continue
        email = address(row)
        link = counts[email] == 1 and "@" in email and not email.startswith("redacted@") and not email.endswith(".invalid")
        result.append(dict(uid=row["id"], email=email if link else None, created=instant(row["created_at"]),
                           active=not row["disabled"] and access["active"] and unlimited(access)))
    return result


def first_grants(history, start, stop):
    """Scan the full timeline. A prior full state still counts after expiry or closure."""
    grouped = defaultdict(dict)
    for audit in history:
        when = instant(audit["updated_at"])
        email = address(audit)
        if audit["type"] != "user_access_update" or not when or not email:
            raise ValueError("Malformed access audit")
        if when >= stop:
            continue
        prev, new = audit["previous"], audit["next"]
        if any(address(state) and address(state) != email for state in (prev, new)):
            raise ValueError("Inconsistent account identity")
        # Old and encoded R2 keys can contain the same write.
        if grouped[email].setdefault(when, (prev, new)) != (prev, new):
            raise ValueError("Conflicting audit state")
    changes = Counter()
    first = {}
    for email, rows in grouped.items():
        seen = False
        uncertain = False
        previous_time = None
        for when, (prev, new) in sorted(rows.items()):
            prior_time = instant(prev.get("updated_at"))
            if not seen and (prev.get("access_mode") == "all" and prev.get("download_limit") is None
                             or prior_time and prior_time != previous_time):
                uncertain = True
            # An expired prior grant can have active=false but still be a renewal.
            if formal(prev, prior_time or when) or (
                    unlimited(prev) and prev.get("status") == "active"):
                seen = True
            if formal(new, when) and new.get("active") is True:
                if seen:
                    kind = "renewal_or_update"
                elif uncertain:
                    kind = "incomplete_history"
                else:
                    kind = "first"
                    first[email] = when
                seen = True
            elif prev.get("access_mode") != "none" and (
                    new.get("access_mode") == "none" or new.get("status") == "inactive"):
                kind = "close"
            else:
                kind = "limited_or_other"
                if new.get("access_mode") == "all" and (
                        new.get("download_limit") is None or formal(new, when)):
                    uncertain = True
            previous_time = when
            if when >= start:
                changes[kind] += 1
    return first, dict(changes)


def source(event, site):
    medium = (event.get("utm_medium") or "").lower()
    tag = (event.get("utm_source") or "").lower().strip()
    host = (event.get("referrer_host") or "").lower().strip().rstrip(".")
    if medium in {"email", "newsletter"}:
        return "email"
    if medium in PAID:
        return "campaign"
    if tag in SOCIAL_TAGS:
        return "social"
    label, _ = ai_entry(tag, host, {site})
    if label:
        return label if label in AI_DOMAINS else "unknown"
    if tag:
        if tag in {"email", "newsletter"}:
            return "email"
        if tag in {"wechat", "weixin", "zhihu"}:
            return "social"
        if tag in DOMAINS:
            return tag
        host = tag
    if not tag and host in {"", "invalid", "unknown"}:
        return "unknown"
    if host == "direct" and not tag:
        return "direct"
    if not tag and site and host in {site, "www." + site}:
        return "self"
    for label, domains in DOMAINS.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return label
    if re.search(r"(^|\.)google\.([a-z]{2}|(?:com|co)\.[a-z]{2})$", host):
        return "google"
    return "campaign" if tag else "referral"


def landing(path):
    if not path:
        return "unknown"
    if entry_language(path) == "cn":
        return "cn_catalog"
    if report_key(path):
        return "report"
    path = re.sub(r"^/[a-z]{2}(?:-[a-z]{2,4})?/", "/", path.lower().split("?")[0].split("#")[0])
    if path in {"/", "/index.html"}:
        return "home"
    if path in {"/report.html", "/doc.html", "/doc"}:
        return "detail"
    if path in {"/reports/latest", "/reports/latest/"}:
        return "latest"
    if path in {"/reports/recent", "/reports/recent/"}:
        return "recent"
    if path.startswith("/reports/institutions/"):
        return "institution"
    if path.startswith("/reports/topics/"):
        return "topic"
    if re.fullmatch(r"/reports/[a-f0-9]{24}\.html", path):
        return "report"
    if path == "/reports" or path.startswith("/reports/"):
        return "index"
    return "blog" if path == "/blog" or path.startswith("/blog/") else "other"


def attribution(account, events, site):
    created = account["created"]
    owners = defaultdict(set)
    matches = set()
    evidence = {}
    blog_paths = set()
    signals, languages = set(), set()
    for event in events:
        when = instant(event.get("ts"))
        if not when or not created <= when < created + SEARCH or when > account["grant"]:
            continue
        user = event.get("user") or {}
        uid = user.get("id")
        sid = (event.get("session_id") or "").strip()
        if not uid or not sid:
            continue
        owners[sid].add(uid)
        if (uid != account["uid"] or event.get("type") != "account_auth" or event.get("action") != "register"
                or event.get("status") != "success" or user.get("role") != "user"
                or event.get("verified_bot") or event.get("device_type") == "bot"
                or event.get("bot_hint") in {"verified_bot", "likely_bot", "user_agent_bot"}):
            continue
        if address(user) and address(user) != account["email"]:
            return {"match": "conflict"}
        def controlled(key, allowed):
            return event[key] if event.get(key) in allowed else "unknown"
        touch = controlled("hot_touch", HOT)
        code = event.get("hot_touch_id") or ""
        if landing(event.get("landing_path")) == "blog":
            blog_paths.add(re.split(r"[?#]", event["landing_path"], maxsplit=1)[0])
        key = report_key(event.get("landing_path"))
        current = report_key(event.get("path"))
        at = ("same_report" if key and current and key[0] == current[0] else
              "other_report" if current else landing(event.get("path")))
        evidence.setdefault((key, at, channel_proof(event, site)), event)
        label, proof = ai_entry(event.get("utm_source"), event.get("referrer_host"), {site})
        if label and (source(event, site) in AI_DOMAINS or label == "conflict" and source(event, site) == "unknown"):
            signals.add(label + "/" + proof)
        else:
            signals.add("unconfirmed")
        languages.add(entry_language(event.get("landing_path")))
        matches.add((sid, source(event, site), landing(event.get("landing_path")),
                     controlled("placement", PLACEMENTS), controlled("first_touch_source", SOURCES),
                     controlled("first_touch_landing", LANDINGS), touch,
                     controlled("latest_touch", {"list", "new_report", "archive", "none", "unknown"}),
                     code if touch in {"guide_link", "hot_report"} and re.fullmatch("hot:[a-f0-9]{16}", code) else ""))
    if not matches:
        return {"match": "unknown"}
    if len(matches) != 1 or any(len(owners[row[0]]) > 1 for row in matches):
        return {"match": "conflict"}
    _, channel, page, placement, first_source, first_page, hot, latest, code = matches.pop()
    # Keep broad counts if duplicate records disagree at URL level.
    account["_blog_conflict"] = len(blog_paths) > 1
    account["_entry"] = next(iter(evidence.items())) if len(evidence) == 1 else None
    return dict(match="matched", registration_sources=channel, landing_pages=page,
                entry_signals=next(iter(signals)) if len(signals) == 1 else "conflict",
                registration_languages=next(iter(languages)) if len(languages) == 1 else "unknown",
                registration_placements=placement, first_touch_sources=first_source,
                first_touch_landings=first_page, hot_touches=hot, latest_touches=latest, code=code)


def counts(rows, key):
    return dict(Counter(r["attr"].get(key, "unknown") for r in rows))


def distribution(rows, public_ids):
    result = {"n": len(rows)}
    for key in ("match", "registration_sources", "landing_pages", "registration_placements",
                "entry_signals", "registration_languages",
                "first_touch_sources", "first_touch_landings", "hot_touches", "latest_touches"):
        result[key] = counts(rows, key)
    for key, field in (("first_touch_coverage", "first_touch_sources"), ("hot_touch_coverage", "hot_touches"), ("latest_touch_coverage", "latest_touches")):
        result[key] = len(rows) - result[field].get("unknown", 0)
    # Retain only recurring combinations for prioritising existing acquisition paths.
    paths = Counter((r["attr"]["registration_sources"], r["attr"]["landing_pages"],
                     r["attr"]["registration_placements"]) for r in rows if r["attr"]["match"] == "matched")
    result["registration_paths_min_2"] = [
        dict(source=source, landing=page, placement=placement, n=n)
        for (source, page, placement), n in paths.most_common() if n >= 2
    ]
    by_id = Counter(r["attr"].get("code") for r in rows)
    result["public_guide_counts_min_2"] = {k: n for k, n in by_id.items() if k in public_ids and n >= 2}
    return result


def registered(rows, start, stop):
    return [r for r in rows if r["created"] and start <= r["created"] < stop]


def matured(rows, start):
    subset = registered(rows, start, start + 28 * DAY)
    converted = sum(1 for r in subset if r["grant"] and r["grant"] < r["created"] + 7 * DAY)
    return dict(start=str(start.date()), end=str((start + 27 * DAY).date()), registrations=len(subset),
                granted_within_7d=converted, rate=converted / len(subset) if subset else None)


def report(snapshot, history, event_lookup, site, public_ids, stop, catalog=None):
    rows = accounts(snapshot)
    begin, recent = stop - 63 * DAY, stop - 28 * DAY
    first, changes = first_grants(history, recent, stop)
    for row in rows:
        grant = first.get(row["email"])
        row["grant"] = grant if grant and row["created"] and row["created"] <= grant else None
    granted = [r for r in rows if r["grant"] and r["grant"] >= begin]
    with ThreadPoolExecutor(max_workers=8) as pool:
        for r, events in zip(granted, pool.map(event_lookup, granted)):
            r["attr"] = attribution(r, events, site)
    all_recent = [r for r in granted if r["grant"] >= recent]
    new = registered(all_recent, recent, stop)
    daily = []
    for n in range(63):
        day = begin + n * DAY
        day_grants = [r for r in granted if day <= r["grant"] < day + DAY]
        daily.append(dict(date=str(day.date()), registrations=len(registered(rows, day, day + DAY)),
                          first_grants=len(day_grants), match=counts(day_grants, "match"),
                          registration_sources=counts(day_grants, "registration_sources"),
                          first_touch_sources=counts(day_grants, "first_touch_sources"),
                          hot_touches=counts(day_grants, "hot_touches"),
                          latest_touches=counts(day_grants, "latest_touches")))
    groups = dict(first_grants_28d=all_recent, new_registrants_granted_28d=new,
                  prior_registrants_granted_28d=[r for r in all_recent if r["created"] < recent],
                  new_still_active_28d=[r for r in new if r["active"]],
                  registered_and_granted_63d=registered(granted, begin, stop))
    entries = entry_summary(groups["registered_and_granted_63d"], catalog or {}, event_lookup, instant, site)
    blogs = (article_entries(groups["registered_and_granted_63d"], catalog, site)
             if catalog and any(r["attr"].get("landing_pages") == "blog" for r in granted) else [])
    return dict(report_entries_63d=entries, article_entries_63d=blogs, schema="portal-formal-members-v1", through=str((stop - DAY).date()), timezone="Asia/Shanghai",
                snapshot_at=instant(snapshot["generated_at"]).isoformat(),
                definition="First audited active unlimited all-site grant. No payment inference. Active at snapshot.",
                evidence="Authenticated register success with explicit session within 30 seconds of account creation.",
                privacy=dict(raw_events=False, private_paths=False, account_identifiers=False),
                registrations_28d=len(registered(rows, recent, stop)), changes_28d=changes,
                first_unlinked_28d=changes.get("first", 0) - len(all_recent),
                registrations_pending_7d=len(registered(rows, stop - 7 * DAY, stop)),
                mature_28d=[matured(rows, begin), matured(rows, begin + 28 * DAY)],
                daily=daily, **{k: distribution(v, public_ids) for k, v in groups.items()})


def stamp(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-%f")[:-3] + "Z"


class PrivateArchive:
    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket

    def read(self, key, *, analytics=False):
        obj = self.client.get_object(Bucket=self.bucket, Key=key)
        body = obj["Body"]
        try:
            raw = body.read(4 * 1024 * 1024 + 1)
        finally:
            body.close()
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("Read limit exceeded")
        return decode_analytics_records(raw) if analytics else json.loads(raw)

    def keys(self, prefix, lower="", upper=""):
        args = dict(Bucket=self.bucket, Prefix=prefix, MaxKeys=1000)
        if lower:
            args["StartAfter"] = lower
        while True:
            try:
                page = self.client.list_objects_v2(**args)
            except Exception as error:
                code = getattr(error, "response", {}).get("Error", {}).get("Code")
                if "StartAfter" not in args or code not in {"InvalidArgument", "NotImplemented", "InvalidRequest"}:
                    raise
                # Still bounded to an exact UTC minute within the Beijing day.
                del args["StartAfter"]
                continue
            for entry in page.get("Contents", []):
                key = entry["Key"]
                if upper and key >= upper:
                    return
                if key > lower and key.startswith(prefix):
                    yield key
            if not page.get("IsTruncated"):
                return
            token = page.get("NextContinuationToken")
            if not token or token == args.get("ContinuationToken"):
                raise ValueError("Incomplete archive listing")
            args.pop("StartAfter", None)
            args["ContinuationToken"] = token

    def history(self):
        keys = list(self.keys(AUDIT))
        if not keys:
            raise ValueError("Access history unavailable")
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(self.read, keys))

    def events(self, row):
        start = row["created"].astimezone(BJT)
        stop = min(start + SEARCH, row["grant"] + timedelta(milliseconds=1))
        copies = defaultdict(list)
        minute = start.replace(second=0, microsecond=0)
        while minute < stop:
            for root in ROOTS:
                base = root + str(minute.date()) + "/"
                prefix = base + stamp(minute)[:17]  # YYYY-MM-DDTHH-MM-
                for key in self.keys(prefix, base + stamp(max(start, minute)), base + stamp(stop)):
                    if key.endswith(".json"):
                        copies[key[len(root):]].append(key)
            minute += timedelta(minutes=1)
        result = []
        for keys in copies.values():
            for key in keys:
                try:
                    events = self.read(key, analytics=True)
                    if not all(instant(event.get("ts")) for event in events):
                        raise ValueError("Invalid event")
                except Exception:
                    if key == keys[-1]:
                        raise
                    continue
                result.extend(events)
                break
        return result

    def guide_ids(self):
        try:
            guides = self.read(GUIDES)
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return set()  # The publisher may not have produced its first issue yet.
            raise
        return {item["id"] for item in guides["items"] if re.fullmatch("hot:[a-f0-9]{16}", item.get("id", ""))}

    def save(self, summary):
        if (not re.fullmatch(r"\d{4}-\d{2}-\d{2}", summary["through"])
                or summary.get("privacy") != dict(raw_events=False, private_paths=False, account_identifiers=False)):
            raise ValueError("Expected a private aggregate")
        key = OUT + summary["through"] + ".json"
        self.client.put_object(Bucket=self.bucket, Key=key, Body=json.dumps(summary, sort_keys=True).encode(),
                               ContentType="application/json", CacheControl="private, no-store")
        if self.read(key) != summary:
            raise ValueError("Private archive readback failed")


def main():
    logging.disable(logging.CRITICAL)
    stage = "snapshot"
    try:
        snapshot = json.loads(Path(sys.argv[1]).read_bytes())
        stop = instant(snapshot["generated_at"]).replace(hour=0, minute=0, second=0, microsecond=0)
        site = os.environ.get("PORTAL_SITE_URL", "").strip()
        host = urlsplit(site if "://" in site else "//" + site).hostname
        if not host:
            raise ValueError("Site configuration unavailable")
        stage = "access history"
        store = PrivateArchive(*client_from_env())
        history = store.history()
        stage = "guide index"
        guides = store.guide_ids()
        try:
            catalog = public_reports(host)
        except Exception:
            catalog = {}  # Keep established totals available, mark entries unresolved.
            print("::warning::Public catalog unavailable. Report entries require a refresh.")
        stage = "registration evidence"
        summary = report(snapshot, history, store.events, host.removeprefix("www."), guides, stop, catalog)
        stage = "archive verification"
        store.save(summary)
        if not catalog:
            return 1  # Persist coarse totals but never show a green run for a missing catalog.
    except Exception:
        # In a public repository neither exceptions nor business metrics belong in the log.
        print(f"Private attribution failed during {stage}.", file=sys.stderr)
        return 1
    print("Private attribution verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
