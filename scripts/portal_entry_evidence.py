"""Private, public-report-level attribution. Never export user or session data."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import re

from portal_report_visibility import FLOOR_PATH, retirement_floor, retired_report_ids

LOCALES = set("en fr pt es ja tr ru ar ko th it de vi ms id tl hi zh-Hant pl cs nl km my fa gu ur te mr he bn ta uk bo kk mn ug yue".split())
DAY = timedelta(days=1)
AI_DOMAINS = {
    "chatgpt": ("chatgpt.com", "chat.openai.com"), "perplexity": ("perplexity.ai",),
    "claude": ("claude.ai",), "gemini": ("gemini.google.com",),
    "copilot": ("copilot.microsoft.com",),
    "other_ai": ("deepseek.com", "doubao.com", "kimi.com", "kimi.moonshot.cn", "grok.com", "qwen.ai"),
}
SOCIAL_TAGS = {"twitter", "linkedin", "youtube", "facebook", "substack", "tiktok", "x", "instagram", "threads"}
PAID = {"paid", "cpc", "ppc", "paid_social", "display"}


def entry_language(path):
    path = re.split(r"[?#]", path or "", maxsplit=1)[0]
    if not path.startswith("/"):
        return "unknown"
    prefix = path.split("/", 2)[1]
    return prefix if prefix in LOCALES or prefix in {"cn", "zh-Hans"} else "default"


def ai_label(value, tag=False):
    value = str(value or "").strip().lower().rstrip(".")
    if tag and value in AI_DOMAINS:
        return value
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", value):
        return ""
    return next((key for key, domains in AI_DOMAINS.items()
                 if any(value == name or value.endswith("." + name) for name in domains)), "")


def ai_entry(tag, host, sites=()):
    """Allowlist exact signals. An outside referrer can contradict a tagged link."""
    tag = str(tag or "").strip().lower()
    host = str(host or "").strip().lower().rstrip(".")
    source = ai_label(tag, tag=True)
    origin = ai_label(host)
    if source:
        if origin == source:
            return source, "both"
        if host in {"", "direct", "(direct)", "invalid", "unknown"}:
            return source, "tag_only"
        if host.removeprefix("www.") in sites:
            return source, "tag_self"
        return "conflict", "conflict"
    if origin and not tag:
        return origin, "referrer"
    if tag in {"ai", "ai_referral", "ai-search"}:
        return (origin, "referrer") if origin else ("unconfirmed", "unconfirmed")
    return "", "unconfirmed"


def report_key(path):
    match = re.fullmatch(r"/(?:([A-Za-z-]+)/)?reports/([a-f0-9]{24})\.html", re.split(r"[?#]", path or "", maxsplit=1)[0])
    if match and (not match[1] or match[1] in LOCALES):
        return match[2], match[1] or "zh"
    return None


def channel_proof(event, site=""):
    host = (event.get("referrer_host") or "").lower().strip().rstrip(".")
    tag = (event.get("utm_source") or "").lower().strip()
    def chat(value):
        return bool(re.fullmatch(r"(?:[a-z0-9-]+\.)*(?:chatgpt\.com|chat\.openai\.com)", value))
    if chat(host):
        return "both" if tag == "chatgpt" or chat(tag) else "referrer" if not tag else "conflict"
    if tag == "chatgpt" or chat(tag):
        if site and host in {site, "www." + site}:
            # Older collectors substituted a same-site Referer when the external
            # header was missing. It cannot independently corroborate the tag.
            return "tag_self"
        return "tag_only" if host in {"", "direct", "unknown", "invalid"} else "conflict"
    return "unconfirmed"


def public_reports(host):
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    with requests.Session() as client:
        client.mount("https://", HTTPAdapter(max_retries=Retry(
            total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods={"GET"}, respect_retry_after_header=False)))
        response = client.get("https://" + host + "/data/catalog.json", timeout=(5, 45), allow_redirects=False)
        if response.status_code != 200:
            raise ValueError("Catalog not available")
        catalog = response.json()
    if not catalog.get("items") or catalog.get("item_count", len(catalog["items"])) != len(catalog["items"]):
        raise ValueError("Incomplete public projection")
    blocked = retired_report_ids(catalog) | retirement_floor(FLOOR_PATH)
    result = {}
    for row in catalog["items"]:
        rid = row.get("id", "")
        if not re.fullmatch(r"[a-f0-9]{24}", rid) or rid in blocked:
            continue
        title = str(row.get("title_zh") or row.get("title") or "").strip()[:360]
        if title:
            result[rid] = dict(title=title, original=str(row.get("title") or "")[:360],
                               published=str(row.get("published_at") or "")[:10],
                               collected=str(row.get("first_seen_at_bjt") or "")[:10])
    if not result:
        raise ValueError("Public catalog unavailable")
    return result


def source_tag(event):
    value = (event.get("utm_source") or "").lower().strip()
    if value == "chatgpt.com":
        return "domain_tag"
    return "short_tag" if value == "chatgpt" else "other_tag" if value else "absent"


def page_proof(row, event, lookup, instant, site=""):
    if not lookup or not event.get("visitor_id"):
        return "unknown"
    try:
        stamp = instant(event["ts"])
        delta = instant(event["client_ts"]) - instant(event["session_started_at"])
        if not timedelta() <= delta <= DAY:
            return "unknown"
        start = stamp - delta - timedelta(seconds=12)
        events = lookup(dict(created=start, grant=stamp))
        key = report_key(event["landing_path"])
        confirmations = set()
        for view in events:
            if view.get("session_id") != event["session_id"] or instant(view["ts"]) > stamp:
                continue
            if (view.get("user") or {}).get("id") not in (None, "", row["uid"]):
                return "conflict"
            if (view.get("type") == "page_view" and view.get("visitor_id") == event["visitor_id"]
                    and report_key(view.get("path")) == key and report_key(view.get("landing_path")) == key
                    and view.get("page") == "seo-report" and view.get("source") == "catalog"
                    and view.get("report_id") == key[0] and not view.get("verified_bot")
                    and view.get("device_type") != "bot"):
                confirmations.add((channel_proof(view, site), source_tag(view)))
        if len(confirmations) == 1:
            return ("confirmed", *confirmations.pop())
        return ("confirmed", "conflict", "mixed") if confirmations else "unobserved"
    except Exception:
        return "unknown"  # Secondary checks must not drop a verified grant.


def age_band(day, raw):
    try:
        gap = (day - date.fromisoformat(raw)).days
    except (ValueError, TypeError):
        return "unknown"
    if gap < 0:
        return "later"
    return "0-14" if gap <= 14 else "15-90" if gap <= 90 else "91-180" if gap <= 180 else "181+"


def title_day(meta):
    dates = set()
    for key in ("title", "original"):
        match = re.search(r"[-_~\s–—]+(20\d{2}-\d{2}-\d{2}|20\d{6}|\d{6})(?:\.pdf)?$", meta.get(key, ""), re.I)
        if match:
            raw = match[1].replace("-", "")
            try:
                dates.add(datetime.strptime("20"+raw if len(raw)==6 else raw, "%Y%m%d").date().isoformat())
            except ValueError:
                return ""
    return dates.pop() if len(dates)==1 else ""


def entry_summary(rows, catalog, lookup, instant, site=""):
    eligible = [r for r in rows if r["attr"].get("landing_pages") == "report"]
    sessions = Counter(r["_entry"][1]["session_id"] for r in rows if r.get("_entry"))
    groups, missing = defaultdict(list), Counter()
    for r in eligible:
        entry = r.get("_entry")
        if not entry or sessions[entry[1]["session_id"]] != 1:
            missing["conflict"] += 1
            continue
        (key, at, proof), event = entry
        if not key or key[0] not in catalog:
            missing["unresolved"] += 1
            continue
        channel = r["attr"]["registration_sources"]
        witness = page_proof(r, event, lookup, instant, site)
        view, arrival, arrival_tag = witness if isinstance(witness, tuple) else (witness, "unknown", "unknown")
        if view == "conflict":
            missing["conflict"] += 1
            continue
        meta = catalog[key[0]]
        day = r["created"].date()
        groups[(channel, key[0])].append(dict(
              arrival=arrival, arrival_tag=arrival_tag, signup_tag=source_tag(event),
              since_title=age_band(day, title_day(meta)), since_publication=age_band(day, meta.get("published")),
              since_catalog=age_band(day, meta.get("collected")), locale=key[1], at=at, proof=proof, view=view,
              placement=r["attr"]["registration_placements"], active=r["active"],
              first=event.get("is_returning") is False, fast=r["grant"]-r["created"] < DAY,
              week=r["grant"]-r["created"] < 7*DAY))
    items = []
    for (channel, rid), sample in sorted(groups.items()):
        counts = {field: dict(Counter(x[field] for x in sample)) for field in (
            "locale", "at", "view", "placement", "since_title", "since_publication", "since_catalog")}
        if channel == "chatgpt":
            for field in ("proof", "signup_tag", "arrival", "arrival_tag"):
                counts[field] = dict(Counter(x[field] for x in sample))
        totals = {field: sum(x[field] for x in sample) for field in ("active", "first", "fast", "week")}
        items.append(dict(source=channel, id=rid, n=len(sample), **catalog[rid], **counts, **totals))
    return dict(total=len(eligible), missing=dict(missing), items=items,
                chatgpt_landings=dict(Counter(r["attr"]["landing_pages"] for r in rows
                                               if r["attr"].get("registration_sources") == "chatgpt")))


def article_entries(rows, catalog, host, get=None):
    """Keep blog index, verified article entries and unresolved paths separate."""
    from portal_public_readings import BLOG_PATH, public_article
    if get is None:
        import requests
        def get(path):
            return requests.get("https://" + host + path, timeout=(3, 5), allow_redirects=False)

    seen = Counter(r["_entry"][1]["session_id"] for r in rows if r.get("_entry"))
    resolved, groups = {}, defaultdict(Counter)
    for row in rows:
        attr = row["attr"]
        if attr.get("landing_pages") != "blog":
            continue
        entry = row.get("_entry")
        key, status = "", "unknown"
        proof = "unconfirmed"
        if entry and seen[entry[1]["session_id"]] == 1 and not row.get("_blog_conflict"):
            proof = entry[0][2]
            path = re.split(r"[?#]", entry[1]["landing_path"], maxsplit=1)[0]
            if path in ("/blog", "/blog/", "/blog/index.html"):
                status = "index"
            elif BLOG_PATH.fullmatch(path):
                if path not in resolved:
                    resolved[path] = public_article(path, "https://" + host, catalog, get)
                if resolved[path]:
                    key, status = path, "article"
        source = attr["registration_sources"]
        group = groups[(source, status, key)]
        group["n"] += 1
        group["active"] += int(row["active"])
        if source == "chatgpt":
            group[proof] += 1
    return [dict(source=source, status=status, **counts, **(resolved.get(path) or {}))
            for (source, status, path), counts in sorted(groups.items())]
