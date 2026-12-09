"""Collect optional Search Console Web query/page aggregates for the private growth review.

Use PORTAL_GSC_ACCESS_TOKEN or PORTAL_GSC_SERVICE_ACCOUNT_JSON (read-only
access to the URL-prefix property). A reviewed aggregate can instead be passed
with --aggregate-input or PORTAL_GSC_KEYWORD_SIGNALS_JSON. Raw queries and
unregistered paths never appear in the output. Counts reflect rows returned
by Search Analytics, which does not guarantee every low-volume query.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import requests

import portal_keyword_opportunities as kw

SCHEMA = "portal-gsc-keyword-signals-v1"
READ_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
ROW_LIMIT = 25000
CACHE_KEY = "_analytics/keyword-opportunities/search-console/latest.json"
MAX_BYTES = 1024 * 1024


def property_url(value):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.netloc != url.hostname
            or url.path not in {"", "/"} or url.query or url.fragment):
        raise ValueError("A clean HTTPS URL-prefix property is required")
    return f"https://{url.hostname}/"


def public_path(path, hubs):
    return (path in {"", "/"} or path in {f"/{locale}/" for locale in kw.LANGUAGES}
            or path in hubs.values() or bool(re.fullmatch(r"/reports/[0-9a-f]{24}\.html", path)))


def intent(query):
    patterns = (
        ("analyst-views", r"\bbullish\b|\bbearish\b|看多|看空|多空"),
        ("stock-outlook", r"\b(?:stock|share price) outlook\b|股价展望|股票展望"),
        ("forecast-analysis", r"\bforecast(?:s|ing)?\b|预测"),
        ("analyst-views", r"\banalyst (?:opinions?|views?|ratings?)\b|分析师观点|机构观点"),
    )
    return next((name for name, pattern in patterns if re.search(pattern, query, re.I)), "research")


def counts(obj):
    clicks, impressions = obj.get("clicks"), obj.get("impressions")
    if (type(clicks) not in {float, int} or type(impressions) not in {float, int}
            or not 0 <= clicks <= impressions <= 2**53
            or clicks != int(clicks) or impressions != int(impressions)):
        raise ValueError("Invalid Search Console count")
    return {"clicks": int(clicks), "impressions": int(impressions)}


def aggregate(rows, site, start, end):
    site = property_url(site)
    _, hubs = kw.vocabulary()
    controlled = {kw.institution_display_name(d): "institution:" + d["slug"] for d in kw.INSTITUTION_HUBS}
    controlled.update({d["label"]: "topic:" + d["slug"] for d in kw.TOPIC_HUBS})
    segments = defaultdict(lambda: defaultdict(Counter))
    for row in rows:
        keys = row.get("keys")
        if not isinstance(keys, list) or len(keys) != 2 or not all(isinstance(k, str) for k in keys):
            raise ValueError("Invalid Search Console query/page dimensions")
        query, page = keys
        url = urlsplit(page)
        if url.scheme != "https" or url.netloc != urlsplit(site).netloc:
            continue
        path = url.path if not (url.query or url.fragment) and public_path(url.path, hubs) else ""
        query = query.casefold()
        entities = kw.research_keys(query)
        labels = kw.growth.institution_demand_labels(query)
        # "Energy" in a company name alone does not establish a sector-level query.
        if not any(key.startswith("company:") for key in entities):
            labels += kw.growth.topic_demand_labels(query)
        entities.update(controlled[label] for label in labels)
        category = intent(query)
        metrics = counts(row)
        for key in entities:
            segments[key, path][category].update(metrics)
    result = []
    for (key, path), groups in sorted(segments.items()):
        totals = {m: sum(group[m] for group in groups.values()) for m in ("clicks", "impressions")}
        result.append(dict(key=key, landing_path=path, **totals, intents=dict(sorted(groups.items()))))
    return dict(schema=SCHEMA, start_date=start.isoformat(), end_date=end.isoformat(), rows=result)


def reviewed_input(doc):
    """Construct a new allowlisted payload even when the provider includes extra fields."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("rows"), list):
        raise ValueError("Invalid reviewed Search Console aggregate")
    start, end = (date.fromisoformat(doc[k]) for k in ("start_date", "end_date"))
    if end < start or end > datetime.now(ZoneInfo("America/Los_Angeles")).date():
        raise ValueError("Invalid reviewed date window")
    labels, hubs = kw.vocabulary()
    output, seen = [], set()
    for row in doc["rows"]:
        key, path = row["key"], row.get("landing_path", "")
        if key not in labels or not isinstance(path, str) or not public_path(path, hubs) or (key, path) in seen:
            raise ValueError("Unapproved or duplicate aggregate")
        seen.add((key, path))
        metrics = counts(row)
        segments = row.get("intents", {})
        if not isinstance(segments, dict) or set(segments) - kw.INTENTS:
            raise ValueError("Unapproved aggregate intent")
        groups = {name: counts(value) for name, value in segments.items()}
        if any(sum(group[m] for group in groups.values()) > total for m, total in metrics.items()):
            raise ValueError("Invalid aggregate segments")
        output.append(dict(key=key, landing_path=path, **metrics, intents=groups))
    return dict(schema=SCHEMA, start_date=start.isoformat(), end_date=end.isoformat(), rows=output)


def api_rows(site, start, end, token, post=requests.post, limit=ROW_LIMIT):
    endpoint = f"https://www.googleapis.com/webmasters/v3/sites/{quote(property_url(site), safe='')}/searchAnalytics/query"
    offset = 0
    while True:
        response = post(endpoint, headers={"Authorization": "Bearer " + token}, json={
            "startDate": start.isoformat(), "endDate": end.isoformat(),
            "dimensions": ["query", "page"], "type": "web", "dataState": "final",
            "rowLimit": limit, "startRow": offset,
        }, timeout=45, allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"Search Console returned HTTP {response.status_code}")
        rows = response.json().get("rows", [])
        if not isinstance(rows, list) or len(rows) > limit:
            raise ValueError("Invalid Search Console response")
        yield from rows
        if len(rows) < limit:
            return
        offset += limit


def service_token(raw):
    from google.auth.transport.requests import Request
    from google.oauth2.service_account import Credentials

    info = json.loads(raw)
    if info.get("type") != "service_account" or info.get("token_uri") != "https://oauth2.googleapis.com/token":
        raise ValueError("Invalid Google service account")
    credentials = Credentials.from_service_account_info(info, scopes=[READ_SCOPE])
    credentials.refresh(Request())
    return credentials.token


def private_snapshot(client, bucket, candidate, source):
    """Return the newest approved window. Concurrent puts use the ETag from this exact read."""
    def priority(doc, origin):
        return (doc["end_date"], origin == "API", -date.fromisoformat(doc["start_date"]).toordinal())

    for _ in range(5):
        try:
            result = client.get_object(Bucket=bucket, Key=CACHE_KEY)
        except Exception as error:
            code = str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))
            if code not in {"404", "NoSuchKey", "NotFound"}:
                raise
            if candidate is None:
                return None, ""
            guard = {"IfNoneMatch": "*"}
        else:
            with result["Body"] as body:
                raw = body.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("Search Console cache exceeds size limit")
            cached = json.loads(raw)
            previous, origin = reviewed_input(cached["aggregate"]), cached["source"]
            if origin not in {"reviewed aggregate", "API"}:
                raise ValueError("Invalid Search Console cache origin")
            if candidate == previous and source == origin:
                return previous, source
            if candidate is None or priority(previous, origin) > priority(candidate, source):
                return previous, "private archive (" + origin + ")"
            guard = {"IfMatch": result["ETag"]}
        payload = json.dumps({"aggregate": candidate, "source": source},
                             ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > MAX_BYTES:
            raise ValueError("Search Console aggregate exceeds size limit")
        try:
            client.put_object(Bucket=bucket, Key=CACHE_KEY, Body=payload,
                              ContentType="application/json", CacheControl="private, no-store", **guard)
            return candidate, source
        except Exception as error:
            code = str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))
            if code not in {"409", "412", "ConditionalRequestConflict", "PreconditionFailed"}:
                raise
    raise RuntimeError("Search Console cache changed repeatedly")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", default=os.getenv("PORTAL_SITE_URL", ""))
    parser.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--end-date", type=date.fromisoformat)
    parser.add_argument("--aggregate-input", type=Path)
    parser.add_argument("--r2-cache", action="store_true", help="Read/update the private latest aggregate using the runner's R2 credentials.")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if bool(args.start_date) != bool(args.end_date) or args.start_date and args.end_date < args.start_date:
        parser.error("Provide both dates in chronological order")

    token = os.getenv("PORTAL_GSC_ACCESS_TOKEN", "")
    sa = os.getenv("PORTAL_GSC_SERVICE_ACCOUNT_JSON", "")
    fallback = os.getenv("PORTAL_GSC_KEYWORD_SIGNALS_JSON", "")
    output, source = None, ""
    if token or sa:
        end = args.end_date or datetime.now(ZoneInfo("America/Los_Angeles")).date() - timedelta(days=3)
        start = args.start_date or end - timedelta(days=89)
        try:
            site = property_url(args.site)
            output = aggregate(api_rows(site, start, end, token or service_token(sa)), site, start, end)
            source = "API"
        except Exception as error:
            # Error bodies can contain query values and credentials. Emit only an error type or HTTP status.
            reason = type(error).__name__
            if type(error) is RuntimeError and re.fullmatch(r"Search Console returned HTTP \d{3}", str(error)):
                reason = str(error)
            print(f"Search Console API unavailable ({reason}).", file=sys.stderr)
            if not (args.aggregate_input or fallback or args.r2_cache):
                return 1
    if output is None and (args.aggregate_input or fallback):
        try:
            raw = args.aggregate_input.read_text(encoding="utf-8") if args.aggregate_input else fallback
            output = reviewed_input(json.loads(raw))
            source = "reviewed aggregate"
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            print("Reviewed Search Console aggregate could not be validated.", file=sys.stderr)
            return 1
    if args.r2_cache:
        try:
            bucket = os.environ["R2_BUCKET"]
            if not bucket:
                raise ValueError("Missing R2 bucket")
            output, source = private_snapshot(kw.growth.r2_client(), bucket, output, source)
        except Exception as error:
            print(f"Private Search Console archive unavailable ({type(error).__name__}).", file=sys.stderr)
            return 1
    if output is None:
        if args.output.exists():
            print("An output already exists without a configured input.", file=sys.stderr)
            return 1
        if token or sa:
            print("No cached Search Console aggregate is available. Continuing with other sources.", file=sys.stderr)
        else:
            print("Search Console is not configured. Continuing with other sources.")
        return 0
    output = dict(output, source="api" if source in {"API", "private archive (API)"} else "reviewed",
                  reused_archive=source.startswith("private archive"))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent, delete=False) as temp:
        json.dump(output, temp, ensure_ascii=False, separators=(",", ":"))
        temp.write("\n")
    Path(temp.name).replace(args.output)
    print(f"Search Console {source}: {len(output['rows'])} entity/page aggregates for {output['start_date']} to {output['end_date']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
