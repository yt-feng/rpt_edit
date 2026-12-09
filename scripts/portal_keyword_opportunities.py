"""Match aggregate demand to reviewed public vocabulary and live canonical pages."""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import argparse
import json
import os
from pathlib import Path
from functools import lru_cache
import re
import time

from audit_portal_seo_live import (HttpFetcher, SeoHtmlParser, canonical_identity, is_challenge_response,
                                   normalize_site_url, robots_has_noindex)
from build_portal_suite_site import (INSTITUTION_HUBS, TOPIC_HUBS, institution_display_name, institution_hub_for_item,
                                     institution_hub_path, item_industry, topic_hub_for_label, topic_hub_path)
from portal_discovery_quality import COMPANY_ALIASES, research_entities
from portal_report_visibility import retired_report_ids, retirement_floor
from compare_hymt_translation import LANGUAGES
from portal_keyword_funnels import CHANNELS, MEASURES, landing_funnel, validate_homepage_experience
from portal_catalog_entities import discover, validate_discovered
import summarize_portal_growth_range as growth


FINE_LABELS = {"gpu": "GPU", "gold": "黄金", "memory": "存储芯片", "hbm": "HBM 高带宽存储", "dram": "DRAM", "nand": "NAND 闪存",
               "cpo": "CPO 共封装光学", "foundry": "晶圆代工", "semi-equipment": "半导体设备",
               "data-center": "数据中心", "robotics": "机器人", "lng": "液化天然气", "inflation": "通胀", "freight": "航运物流"}
REPORT_ID = re.compile(r"[a-f0-9]{24}")
SEARCH_REFERRERS = {"bing.com", "cn.bing.com", "baidu.com", "m.baidu.com", "search.yahoo.com", "search.yahoo.co.jp",
                    "duckduckgo.com", "search.brave.com", "yandex.com", "yandex.ru", "sogou.com", "so.com",
                    "search.naver.com", "m.search.naver.com", "search.seznam.cz"}
GOOGLE_SEARCH = re.compile(r"google\.(?:com|ca|de|fr|es|it|nl|ch|at|be|ie|se|no|fi|pt|pl|co\.(?:uk|in|jp|kr|nz)|com\.(?:au|sg|hk|tw|br|mx))")
AI_REFERRERS = {"chatgpt.com", "chat.openai.com", "perplexity.ai", "claude.ai", "gemini.google.com",
                "copilot.microsoft.com", "chat.deepseek.com", "chat.qwen.ai", "yuanbao.tencent.com",
                "kimi.com", "kimi.moonshot.cn", "doubao.com"}
SCHEMA = "portal-keyword-opportunities-v1"
INTENTS = {"analyst-views", "stock-outlook", "forecast-analysis", "research"}
SCOPE = ("Reviewed terms. On-site searches and search/AI-referrer landing sessions are distinct observations. "
         "Landing topics do not reveal external queries, impressions, or AI citations.")


def vocabulary():
    labels, hubs = {}, {}
    for definitions, prefix, path in ((INSTITUTION_HUBS, "institution", institution_hub_path),
                                      (TOPIC_HUBS, "topic", topic_hub_path)):
        for item in definitions:
            key = f"{prefix}:{item['slug']}"
            labels[key] = item["name_zh"] + "研报"
            hubs[key] = "/" + path(item)
    labels.update({f"company:{key}": aliases[-1] + "研报" for key, aliases in COMPANY_ALIASES.items()})
    labels.update({f"subject:{key}": label + "研报" for key, label in FINE_LABELS.items()})
    return labels, hubs


def research_keys(text):
    companies, fine = research_entities(text)
    subjects = set(fine)
    if re.search(r"\bgpus?\b|图形处理器|图形处理单元", text, re.I):
        subjects.add("gpu")
    if re.search(r"\bgold\b|黄金", text, re.I):
        subjects.add("gold")
    return {*(f"company:{k}" for k in companies), *(f"subject:{k}" for k in subjects if k in FINE_LABELS)}


def report_candidates(catalog):
    reports, documents = {}, defaultdict(list)
    blocked = retired_report_ids(catalog) | retirement_floor()
    for item in catalog["items"]:
        rid = item.get("id", "")
        if not isinstance(rid, str) or not REPORT_ID.fullmatch(rid) or rid in blocked or item.get("member_only"):
            continue
        keys = research_keys(" ".join(str(item.get(f) or "") for f in ("title", "title_zh")))
        for prefix, definition in (("institution", institution_hub_for_item(item)),
                                   ("topic", topic_hub_for_label(item_industry(item)))):
            if definition:
                keys.add(f"{prefix}:{definition['slug']}")
        path = f"/reports/{rid}.html"
        reports[rid] = keys
        for key in keys:
            documents[key].append((str(item.get("date_folder") or ""), path))
    return reports, documents


def referral_channel(session):
    # Count sessions with an observed search/AI referrer. UTM tags and paid
    # media alone do not establish a search-engine or AI-referred arrival.
    host = growth.normalize_host(session.referrer_host)
    if session.utm_medium.strip().lower() not in {"", "organic", "referral"}:
        return None
    if host in AI_REFERRERS:
        return "ai_referral_sessions"
    if host in SEARCH_REFERRERS or GOOGLE_SEARCH.fullmatch(host):
        return "search_referral_sessions"
    return None


def match_landing(session, reports, hub_keys):
    path = re.sub(r"^/[a-z]{2}(?:-[a-zA-Z]{2,4})?/(?=reports/|report\.html$)", "/", session.landing_path)
    hub = hub_keys.get(path.removesuffix("index.html").rstrip("/") + "/")
    if hub:
        return {hub}, ""
    match = re.fullmatch(r"/reports/([0-9a-f]{24})\.html", path)
    if match:
        rid = match[1]
    elif path == "/report.html" and len(session.landing_report_ids) == 1:
        rid = next(iter(session.landing_report_ids))
    else:
        return set(), ""
    return reports.get(rid, set()), f"/reports/{rid}.html" if rid in reports else ""


def live_page_check(origin):
    origin = normalize_site_url(origin)
    def verify(path):
        url = origin + path
        # Candidates come only from the trusted registry and catalog IDs.
        for attempt in range(3):
            try:
                response = HttpFetcher(timeout=9)(url, follow_redirects=False)
                if response.status in {404, 410, 301, 302, 307, 308}:
                    return False
                if response.status == 200 and not response.truncated and not is_challenge_response(response):
                    break
            except OSError:
                pass
            if attempt < 2:
                time.sleep(0.5 * 2 ** attempt)
        else:
            raise RuntimeError("Landing-page verification unavailable")
        parser = SeoHtmlParser()
        parser.feed(response.body.decode("utf-8", errors="replace"))
        return (not robots_has_noindex(parser.robots, response.headers.get("x-robots-tag", ""))
                and [canonical_identity(c) for c in parser.canonicals] == [canonical_identity(url)])
    return verify


def observed_path_allowed(path, hubs, reports):
    if path == "/" or path in {f"/{locale}/" for locale in LANGUAGES} or path in hubs.values():
        return True
    match = re.fullmatch(r"/reports/([a-f0-9]{24})\.html", path)
    return bool(match and match[1] in reports)


def gsc_signals(value, labels, hubs, reports):
    if value is None:
        return {}, None
    if value.get("schema") != "portal-gsc-keyword-signals-v1" or not isinstance(value.get("rows"), list):
        raise ValueError("Invalid Search Console aggregate")
    start, end = growth.parse_date(value.get("start_date")), growth.parse_date(value.get("end_date"))
    if not start or not end or start > end:
        raise ValueError("Invalid Search Console window")
    signals = defaultdict(lambda: {"clicks": 0, "impressions": 0, "pages": {}, "intents": defaultdict(Counter)})
    seen = set()
    for row in value["rows"]:
        key, path = row.get("key"), row.get("landing_path", "")
        if key not in labels or not isinstance(path, str):
            raise ValueError("Unapproved Search Console term or path")
        if (key, path) in seen:
            raise ValueError("Duplicate Search Console aggregate")
        seen.add((key, path))
        clicks, impressions = row.get("clicks"), row.get("impressions")
        if type(clicks) is not int or type(impressions) is not int or not 0 <= clicks <= impressions:
            raise ValueError("Invalid Search Console metrics")
        evidence = signals[key]
        evidence["clicks"] += clicks
        evidence["impressions"] += impressions
        if observed_path_allowed(path, hubs, reports):
            evidence["pages"][path] = {"clicks": clicks, "impressions": impressions}
        segment = row.get("intents", {})
        if not isinstance(segment, dict) or set(segment) - INTENTS:
            raise ValueError("Unsupported Search Console intent")
        for name, metrics in segment.items():
            n, m = metrics.get("clicks"), metrics.get("impressions")
            if type(n) is not int or type(m) is not int or not 0 <= n <= m:
                raise ValueError("Invalid intent totals")
            evidence["intents"][name].update(clicks=n, impressions=m)
        if sum(m["clicks"] for m in segment.values()) > clicks or sum(m["impressions"] for m in segment.values()) > impressions:
            raise ValueError("Intent totals exceed observed Search Console totals")
    source = value.get("source", "reviewed")
    reused = value.get("reused_archive", False)
    if source not in {"api", "reviewed"} or type(reused) is not bool:
        raise ValueError("Invalid Search Console acquisition status")
    return signals, {"start_date": start.isoformat(), "end_date": end.isoformat(), "source": source, "reused_archive": reused}


def build_opportunities(sessions, catalog, start, end, covered, verify, min_sessions=2, gsc=None, previous=None):
    sessions = list(sessions)
    labels, hubs = vocabulary()
    reports, documents = report_candidates(catalog)
    hub_keys = {path: key for key, path in hubs.items()}
    search_labels = {institution_display_name(d): f"institution:{d['slug']}" for d in INSTITUTION_HUBS}
    search_labels.update({d["label"]: f"topic:{d['slug']}" for d in TOPIC_HUBS})

    @lru_cache(maxsize=4096)
    def classify(text):
        controlled = growth.institution_demand_labels(text) + growth.topic_demand_labels(text)
        return research_keys(text) | {search_labels[k] for k in controlled}

    counts = defaultdict(Counter)
    detail_arrivals = Counter()
    for session in sessions:
        query_keys = set()
        for event in session.events:
            if event.get("type") == "search" and (text := growth.normalized_search_intent_query(event)):
                query_keys.update(classify(text))
        channel = referral_channel(session)
        landing_keys, detail = match_landing(session, reports, hub_keys) if channel else (set(), "")
        if detail:
            detail_arrivals[detail] += 1
        for key in query_keys | landing_keys:
            c = counts[key]
            c["signal_sessions"] += 1
            if key in query_keys:
                c["onsite_search_sessions"] += 1
            if key in landing_keys:
                c[channel] += 1

    search_console, gsc_window = gsc_signals(gsc, labels, hubs, reports)
    def priority(key):
        signals = counts[key]["signal_sessions"]
        g = search_console.get(key, {})
        return (-int(signals >= min_sessions and bool(g.get("impressions"))), -signals,
                -g.get("clicks", 0), -g.get("impressions", 0), key)
    ranked = sorted((key for key in counts.keys() | search_console.keys() if counts[key]["signal_sessions"] >= min_sessions or search_console.get(key, {}).get("impressions", 0) > 0),
                    key=priority)
    options = {}
    for key in ranked:
        if not documents.get(key):
            continue
        observed_pages = search_console.get(key, {}).get("pages", {})
        best = sorted(documents[key], key=lambda pair: (-detail_arrivals[pair[1]], -observed_pages.get(pair[1], {}).get("impressions", 0),
                      -int(pair[0]) if pair[0].isdigit() else 0, pair[1]))
        options[key] = ([hubs[key]] if key in hubs else []) + [path for _, path in best[:3]]
    verified = {}
    target = {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        for index in range(max((len(choices) for choices in options.values()), default=0)):
            paths = sorted({choices[index] for key, choices in options.items() if key not in target
                            and index < len(choices) and choices[index] not in verified})
            verified.update(zip(paths, pool.map(verify, paths)))
            for key, choices in options.items():
                if key not in target and index < len(choices) and verified[choices[index]]:
                    target[key] = choices[index]
    rows, gaps = [], []
    for key in ranked:
        c = counts[key]
        result = {"key": key, "keyword": labels[key], "landing_path": target.get(key), "public_reports": len(documents[key]),
                  **{field: c[field] for field in ("signal_sessions", "onsite_search_sessions",
                                                   "search_referral_sessions", "ai_referral_sessions")}}
        result["gsc"] = None
        if key in search_console:
            evidence = search_console[key]
            result["gsc"] = {k: evidence[k] for k in ("impressions", "clicks", "intents")}
            result["gsc"]["observed_landing_pages"] = [
                {"path": path, **metrics} for path, metrics in sorted(evidence["pages"].items(),
                    key=lambda p: (-p[1]["clicks"], -p[1]["impressions"], p[0]))[:10]]
        (rows if key in target else gaps).append(result)
    paths = {"/", *target.values()}
    for row in rows + gaps:
        if row["gsc"]:
            paths.update(item["path"] for item in row["gsc"]["observed_landing_pages"])
    def verify_discovered(path):
        return verified[path] if path in verified else verify(path)
    discovered = discover(catalog, reports, sessions, referral_channel, match_landing, verify_discovered)
    funnels = landing_funnel(sessions, previous, paths, start, end, set(covered), referral_channel, min_sessions)
    dates = {d.isoformat() for d in growth.date_range(start, end)}
    return {"schema": SCHEMA, "start_date": start.isoformat(), "end_date": end.isoformat(),
            "complete": dates.issubset(covered), "days_with_events": len(dates & set(covered)),
            "minimum_signal_sessions": min_sessions, "opportunities": rows, "unmatched": gaps, "gsc_window": gsc_window,
            "landing_funnel": funnels, "discovered_entities": discovered, "evidence_scope": SCOPE,
            "privacy": {"raw_queries_included": False, "account_identifiers_included": False}}



def valid_metrics(row):
    return type(row.get("clicks")) is int and type(row.get("impressions")) is int and 0 <= row["clicks"] <= row["impressions"]


def validate_report(report, catalog=None):
    growth.validate_aggregate_review(report)
    labels, hubs = vocabulary()
    if (set(report) - {"discovered_entities"} != {"schema", "start_date", "end_date", "complete", "days_with_events", "minimum_signal_sessions",
                        "opportunities", "unmatched", "gsc_window", "evidence_scope", "landing_funnel", "privacy"}
            or report["schema"] != SCHEMA or report["evidence_scope"] != SCOPE
            or report["privacy"] != {"raw_queries_included": False, "account_identifiers_included": False}):
        raise ValueError("Invalid keyword opportunity report")
    start, end = date.fromisoformat(report["start_date"]), date.fromisoformat(report["end_date"])
    days = (end - start).days + 1
    if (not 1 <= days <= 63 or end >= datetime.now(growth.BJT).date() or type(report["days_with_events"]) is not int
            or not 0 <= report["days_with_events"] <= days or report["complete"] is not (days == report["days_with_events"])
            or type(report["minimum_signal_sessions"]) is not int or report["minimum_signal_sessions"] < 2):
        raise ValueError("Invalid reporting window")
    window = report["gsc_window"]
    if window is not None and (set(window) != {"start_date","end_date", "source", "reused_archive"}
            or window["source"] not in {"api", "reviewed"} or type(window["reused_archive"]) is not bool
            or date.fromisoformat(window["start_date"]) > date.fromisoformat(window["end_date"])):
        raise ValueError("Invalid Search Console window")
    seen = set()
    for group in ("opportunities", "unmatched"):
        if not isinstance(report[group], list):
            raise ValueError("Invalid aggregate rows")
        for row in report[group]:
            key, path = row["key"], row["landing_path"]
            counts = {"public_reports", "signal_sessions", "onsite_search_sessions", "search_referral_sessions", "ai_referral_sessions"}
            if (set(row) != counts | {"key", "keyword", "landing_path", "gsc"}
                    or any(type(row[f]) is not int or row[f] < 0 for f in counts)
                    or key in seen or key not in labels or labels[key] != row["keyword"]):
                raise ValueError("Invalid approved term")
            if group == "opportunities":
                if not isinstance(path, str) or (hubs.get(key) != path and not re.fullmatch(r"/reports/[a-f0-9]{24}\.html", path)):
                    raise ValueError("Invalid verified page")
            elif path is not None:
                raise ValueError("Unmatched terms cannot declare verified pages")
            seen.add(key)
            data = row["gsc"]
            if data is None:
                continue
            if (window is None or set(data) != {"clicks", "impressions", "observed_landing_pages", "intents"}
                    or not valid_metrics(data) or not isinstance(data["intents"], dict) or set(data["intents"]) - INTENTS):
                raise ValueError("Invalid Search Console observation")
            for metrics in data["intents"].values():
                if set(metrics) != {"clicks", "impressions"} or not valid_metrics(metrics):
                    raise ValueError("Invalid Search Console intent")
            for page in data["observed_landing_pages"]:
                raw = page["path"]
                if (set(page) != {"path", "clicks", "impressions"} or not valid_metrics(page)
                        or not (re.fullmatch(r"/reports/[a-f0-9]{24}\.html", raw) or observed_path_allowed(raw, hubs, {}))):
                    raise ValueError("Invalid observed landing")
    funnel = report["landing_funnel"]
    if (set(funnel) - {"homepage_experience"} != {"previous_start", "previous_end", "previous_comparable", "rows"}
            or type(funnel["previous_comparable"]) is not bool
            or date.fromisoformat(funnel["previous_start"]) != start - timedelta(days=days)
            or date.fromisoformat(funnel["previous_end"]) != start - timedelta(days=1)):
        raise ValueError("Invalid comparison window")
    # Earlier private archives predate homepage placements and remain readable.
    if "homepage_experience" in funnel:
        validate_homepage_experience(funnel["homepage_experience"], start, end, report["minimum_signal_sessions"],
                                     report["days_with_events"], funnel["previous_comparable"])
    allowed_paths = {"/", *(r["landing_path"] for r in report["opportunities"])}
    for row in [*report["opportunities"], *report["unmatched"]]:
        if row["gsc"]:
            allowed_paths.update(p["path"] for p in row["gsc"]["observed_landing_pages"])
    for row in funnel["rows"]:
        if (set(row) != {"path", "source", "current", "previous", "change"}
                or row["source"] not in CHANNELS or row["path"] not in allowed_paths):
            raise ValueError("Invalid acquisition baseline")
        for field in ("current", "previous", "change"):
            metrics = row[field]
            if field == "previous" and metrics is None and not funnel["previous_comparable"]:
                continue
            if set(metrics) != set(MEASURES) or any(v is not None and type(v) is not int for v in metrics.values()):
                raise ValueError("Invalid acquisition metrics")
    validate_discovered(report.get("discovered_entities", []), catalog)
    return start, end


def put_snapshot(client, bucket, key, payload, latest=False):
    for _ in range(5):
        try:
            result = client.get_object(Bucket=bucket, Key=key)
            with result["Body"] as body:
                current = body.read(1024 * 1024 + 1)
            old = json.loads(current)
            if current == payload:
                return
            new = json.loads(payload)
            if latest and old["end_date"] > new["end_date"]:
                return
            if old["end_date"] == new["end_date"] and ((old.get("complete") and not new.get("complete"))
                    or (old.get("gsc_window") or {}).get("end_date", "") > (new.get("gsc_window") or {}).get("end_date", "")):
                return
            guard = {"IfMatch": result["ETag"]}
        except Exception as error:
            if str(getattr(error, "response", {}).get("Error", {}).get("Code")) not in {"404", "NoSuchKey", "NotFound"}:
                raise
            guard = {"IfNoneMatch": "*"}
        try:
            client.put_object(Bucket=bucket, Key=key, Body=payload, ContentType="application/json",
                              CacheControl="private, no-store", **guard)
            return
        except Exception as error:
            if str(getattr(error, "response", {}).get("Error", {}).get("Code")) not in {"409", "412", "PreconditionFailed", "ConditionalRequestConflict"}:
                raise
    raise RuntimeError("Keyword opportunity archive is busy")


def publish_report(report, client, bucket, catalog=None):
    start, end = validate_report(report, catalog)
    payload = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    if len(payload) > 1024 * 1024:
        raise ValueError("Keyword report exceeds maximum size")
    prefix = "_analytics/keyword-opportunities"
    put_snapshot(client, bucket, f"{prefix}/weekly/{start}_{end}.json", payload)
    if report["complete"] and end - start == timedelta(days=6):
        put_snapshot(client, bucket, f"{prefix}/latest.json", payload, latest=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--publish", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, help="Public catalog used to verify discovered company names and evidence")
    args = parser.parse_args()
    report = json.loads(args.publish.read_text(encoding="utf-8"))
    publish_report(report, growth.r2_client(), os.environ["R2_BUCKET"], json.loads(args.catalog.read_bytes()) if args.catalog else None)
    print(f"Verified keyword opportunities: {len(report['opportunities'])}. Complete window: {report['complete']}.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # SDK exception text can include private storage endpoints or object keys.
        raise SystemExit("Could not publish a complete validated keyword report.") from None
