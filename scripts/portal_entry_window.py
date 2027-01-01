"""Compare bounded entry windows without writing to closed-day reports.

The observer runs only on demand. Account creations and retained requests
are independent counts. No account, email or request is joined to a visit.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

import portal_formal_members as members
import summarize_membership_request_snapshots as requests
import summarize_portal_growth_range as growth

DAY = timedelta(days=1)
ZONE = growth.BJT
STEPS = ("requested_same_record", "ready_same_record", "ready_then_registration",
         "inline_seen", "inline_click", "inline_started", "action_without_detail",
         "other_detail_only", "registered", "new_application", "registered_or_applied")
TRIAL = ("rendered", "choice_visible", "original_visible", "detail_click", *STEPS)


def bounds(start, stop, now):
    def stamp(text):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", text):
            raise ValueError("Local timestamps required")
        return datetime.fromisoformat(text).replace(tzinfo=ZONE)
    a, b = stamp(start), stamp(stop)
    if not (now - 14 * DAY <= a < b <= now - timedelta(minutes=10) and b-a <= 2 * DAY):
        raise ValueError("Unsupported interval")
    return a, b


def request_rows(client, bucket):
    """Reuse the controlled snapshot projection. Fail closed on partial scans."""
    names = set()
    for row in growth.list_entries(client, bucket, requests.PREFIX):
        name = row["Key"]
        if not requests.OBJECT_PATTERN.fullmatch(name) or name in names or len(names) >= 5000:
            raise ValueError("Unconfirmed request listing")
        names.add(name)
    def project(key):
        return requests.read_projection(client, bucket, key)
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(project, sorted(names)))


def forms(rows, a, b):
    result = {}
    for kind in ("membership", "access"):
        relevant = [r for r in rows if r[0] == kind]
        new = [r for r in relevant if a <= r[2] < b]
        def sent(row):
            return row[1] == "sent" and a <= row[4] < b
        result[kind] = {
            "created": len(new),
            "created_sent": sum(sent(r) for r in new),
            "earlier_created_sent": sum(sent(r) and r[2] < a for r in relevant),
        }
    return result


def totals(rows):
    if len(rows) < 2:
        return None
    return dict(sessions=len(rows), registered=sum(s.successful_registration() for s in rows),
                registration_error=sum(any(e.get("type") == "account_auth" and e.get("action") == "register"
                                            and e.get("status") in ("failed", "error", "failure")
                                            for e in s.events) for s in rows),
                new_application=sum(any(e.get("measurement_version") == growth.MEMBERSHIP_MEASUREMENT_VERSION
                                        and e.get("action") == "submitted" and e.get("status") == "success"
                                        for e in growth.membership_events(s, {"membership"})) for s in rows))


def trial_counts(sessions, hosts, first, last):
    counts = []
    for row in growth.reader_entry_results(sessions, hosts, first, last, 2, choice=True):
        if row["scope"] not in ("discovery", "chatgpt") or row["arm"] not in ("choice", "current"):
            raise ValueError("Unexpected group")
        nums = {k: row[k] for k in TRIAL}
        n = nums["rendered"]
        if (not all(type(v) is int and 0 <= v <= n for v in nums.values()) or n < 2
                or nums["ready_then_registration"] > min(nums["ready_same_record"], nums["registered"])
                or not max(nums["registered"], nums["new_application"]) <= nums["registered_or_applied"]
                <= nums["registered"] + nums["new_application"]):
            raise ValueError("Invalid totals")
        counts.append(dict(scope=row["scope"], arm=row["arm"], **nums))
    return counts


def window(events, hosts, accounts, snapshots, a, b, *, trial):
    first = a.date()
    last = (b - timedelta(microseconds=1)).date()
    # Use server receipt times for the cutoff. Exclude visits already in
    # progress on entry. The established attribution and trial rules also
    # check client-side ordering within the explicit session.
    def in_interval(e):
        time = growth.parse_instant(e.get("ts"))
        started = growth.parse_instant(e.get("session_started_at")) or time
        return time and a <= time < b and a <= started < b
    rows, _ = growth.deduplicate_events(e for e in events if in_interval(e))
    visits, _ = growth.build_sessions(rows, first, last)
    sessions = list(visits.values())
    discovery, source = [], []
    steps = Counter()
    for s in sessions:
        channel = growth.channel_for_session(s, hosts)
        if channel not in ("organic_search", "ai_referral"):
            continue
        discovery.append(s)
        provider, _ = growth.ai_entry(s.utm_source.strip().lower(), growth.normalize_host(s.referrer_host), hosts)
        if channel != "ai_referral" or provider != "chatgpt":
            continue
        source.append(s)
        record = re.fullmatch(r"/reports/([a-f0-9]{24})\.html", s.landing_path)
        if record:
            metrics = growth.edition_steps(s.events, s.landing_path, record[1])
            steps.update({k: metrics[k] for k in ("sessions", *STEPS)})
            steps["no_observed_next"] += int(not growth.observed_report_followup(s.events, s.landing_path))
    return {
        "start": a.isoformat(), "stop_exclusive": b.isoformat(),
        "created_accounts": len(members.registered(accounts, a, b)),
        "requests": forms(snapshots, a, b),
        "site": totals(sessions), "discovery": totals(discovery), "chatgpt": totals(source),
        "chatgpt_home": totals([s for s in source if s.landing_path in ("/", "/index.html")]),
        "chatgpt_records": dict(steps) if steps["sessions"] >= 5 else None,
        "trial": trial_counts(sessions, hosts, first, last) if trial else [],
    }


def load(a, b):
    start, end = a.date(), (b - timedelta(microseconds=1)).date()
    events, covered = growth.load_r2_range_events(start, end)
    if [d.isoformat() for d in growth.date_range(start, end)] != covered:
        raise ValueError("Missing archive day")
    return events


def compare(a, b, hosts, accounts, snapshots, read=load):
    def segment(events, start, stop, active):
        return window(events, hosts, accounts, snapshots, start, stop, trial=active)
    last_week = segment(read(a - 7 * DAY, b - 7 * DAY), a - 7 * DAY, b - 7 * DAY, False)
    events = read(a, b)
    last_start = (b - timedelta(microseconds=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    # Four complete weeks ending at the start of the last observed day.
    # A retry can update the last sent timestamp without a new creation.
    day = a.replace(hour=0, minute=0, second=0, microsecond=0)
    def directory(start, stop):
        return dict(start=start.isoformat(), stop_exclusive=stop.isoformat(),
                    created_accounts=len(members.registered(accounts, start, stop)),
                    requests=forms(snapshots, start, stop))
    return {
        "schema": "entry-window-v1", "prior_week": last_week,
        "current": segment(events, a, b, True),
        "last_day": segment(events, last_start, b, False) if last_start > a else None,
        "before_start": directory(day, a) if day < a else None,
        "complete_weeks": [directory(last_start - i * 7 * DAY, last_start - (i-1) * 7 * DAY)
                           for i in (4, 3, 2, 1)],
    }


def publish(client, bucket, run, attempt, report):
    if not all(re.fullmatch("[1-9][0-9]{0,19}", n) for n in (run, attempt)):
        raise ValueError("Expected run identifier")
    # Only fixed aggregate labels, validated dates and counts may leave the runner.
    keys = {"schema", "current", "prior_week", "last_day", "complete_weeks", "before_start",
            "start", "stop_exclusive", "created_accounts", "requests", "membership", "access",
            "created", "created_sent", "earlier_created_sent", "site", "discovery", "chatgpt",
            "chatgpt_home", "chatgpt_records", "sessions", "registration_error", "no_observed_next",
            "trial", "scope", "arm", *TRIAL}
    def verify(value):
        if isinstance(value, dict):
            for k, v in value.items():
                if k not in keys or k in growth.AGGREGATE_PRIVATE_KEYS:
                    raise ValueError("Private field")
                verify(v)
        elif isinstance(value, list):
            for v in value:
                verify(v)
        elif value is not None and not (type(value) is int and value >= 0):
            labels = ("entry-window-v1", "discovery", "chatgpt", "choice", "current")
            if value not in labels and not (isinstance(value, str) and
                    re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00", value)):
                raise ValueError("Unexpected value")
    verify(report)
    key = f"_analytics/reviews/window/v1/{run}/{attempt}.json"
    body = json.dumps(report, separators=(",", ":"), sort_keys=True).encode()
    if len(body) > 16384:
        raise ValueError("Unbounded output")
    client.put_object(Bucket=bucket, Key=key, ContentType="application/json", CacheControl="private, no-store",
                      Body=body, IfNoneMatch="*")
    if client.get_object(Bucket=bucket, Key=key)["Body"].read(len(body)+1) != body:
        raise ValueError("Readback mismatch")


def main():
    global phase
    phase = "interval"
    a, b = bounds(os.environ["START_DATE"], os.environ["END_DATE"], datetime.now(ZONE))
    parsed = urlsplit(os.environ["PORTAL_SITE_URL"])
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Expected public site")
    host = growth.normalize_host(parsed.hostname)
    phase = "account directory"
    snapshot = json.loads(Path("private-input/current-users.json").read_bytes())
    accounts = members.accounts(snapshot)
    if members.instant(snapshot["generated_at"]) < b:
        raise ValueError("Account snapshot predates cutoff")
    client, bucket = growth.r2_client(), os.environ["R2_BUCKET"]
    phase = "request inventory"
    snapshots = request_rows(client, bucket)
    if not snapshots:
        raise ValueError("No request history to corroborate the source")
    phase = "event windows"
    results = compare(a, b, {host, "www." + host}, accounts, snapshots)
    phase = "aggregate readback"
    publish(client, bucket, os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"], results)


if __name__ == "__main__":
    phase = "startup"
    try:
        main()
    except Exception:
        print(f"Private entry verification was incomplete during {phase}.", file=sys.stderr)
        sys.exit(1)
