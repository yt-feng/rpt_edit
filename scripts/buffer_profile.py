"""Apply private, per-channel calendar settings to a separate Buffer account."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import re
import tempfile
from zoneinfo import ZoneInfo

from buffer_articles import BRAND, _excerpt, candidates, is_public, social_headline
from buffer_dispatch import (
    ACTIVE, DAY, LOOKBACK, SHANGHAI, Buffer, DistributionError, edit_scheduled, instant,
    INSPECT_SNAPSHOT, log, same_copy, stamp, used, video_attached,
)

MINUTE = timedelta(minutes=1)


def settings(raw):
    config = json.loads(raw)
    routes = config["routes"]
    if not 1 <= len(routes) <= 3:
        raise ValueError("invalid route count")
    for service, route in routes.items():
        if not re.fullmatch("[a-z]+", service) or not route["id"]:
            raise ValueError("invalid channel")
        if route["format"] not in {"summary", "note", "portrait"}:
            raise ValueError("unknown format")
        if "label" in route and not re.fullmatch(r"[a-z0-9]{1,10}", route["label"]):
            raise ValueError("invalid display label")
        times = route["times"]
        if not 1 <= len(times) <= 4 or times != sorted(set(times)):
            raise ValueError("invalid calendar")
        for clock in times:
            if time.fromisoformat(clock).isoformat(timespec="minutes") != clock:
                raise ValueError("invalid time")
        if not 1 <= route["dailyLimit"] or not 3 <= route["lead"] <= 30:
            raise ValueError("invalid bounds")
    return config


def calendar(now, rows, route, capacity, weekly):
    """Reserve the daily opening one day ahead. Later slots prefer fresh material."""
    active = [p for p in rows if p["status"] in ACTIVE]
    free = capacity - len(active)
    if free <= 0 or any(not p.get("dueAt") or instant(p) <= now for p in active):
        return []
    zone = now.tzinfo
    def local(p):
        return instant(p).astimezone(zone)

    dated = [p for p in rows if p.get("sentAt") or p.get("dueAt")]
    occupied = [local(p) for p in dated if p["status"] != "error"]
    attempts = [local(p) for p in dated]
    week_left = free
    if weekly is not None:
        week_left = weekly["limit"] - weekly["scheduled"] - weekly["sent"]
    start = now.replace(second=0, microsecond=0) + route["lead"] * MINUTE
    times = [time.fromisoformat(t) for t in route["times"]]
    gap = DAY / (2 * len(times))
    result = []
    for day in (now.date(), now.date() + DAY):
        for index, clock in enumerate(times):
            at = datetime.combine(day, clock, tzinfo=zone)
            if at < start:
                # Recover one missed opening, never replay a backlog on restart.
                if index or start.date() != day or any(t.date() == day for t in occupied):
                    continue
                if any(start <= datetime.combine(day, other, tzinfo=zone) < start + gap for other in times[1:]):
                    continue
                at = start
            if at > now + (DAY if index == 0 else DAY / 2):
                continue
            if sum(t.date() == day for t in occupied) >= len(times):
                continue
            if any(abs(t - at) < gap for t in occupied):
                continue
            if any(abs(t - at) < 60 * MINUTE for t in attempts):
                continue
            if len(result) >= free or week_left <= 0:
                return result
            # Bound every rolling window including manual items on either side.
            if any(sum(end - DAY < t <= end for t in attempts) >= route["dailyLimit"]
                   for end in [at, *(t for t in attempts if at < t < at + DAY)]):
                continue
            result.append(at)
            occupied.append(at)
            attempts.append(at)
            week_left -= 1
    return result


def compose(article, service, route, at):
    """Use complete published sentences, with a stable first line after link shortening."""
    if article.needs_review():
        raise ValueError("review needed")
    mode = route["format"]
    heading = social_headline(article.title)
    label = route.get("label", BRAND)
    lead = _excerpt(article.paragraphs[0], {"summary": 260, "note": 185, "portrait": 120}[mode])
    if len(lead) < 20 or "我们" in lead:
        raise ValueError("incomplete excerpt")
    meta = dict(route.get("metadata", {}))
    if mode == "portrait":
        blocks = [heading, lead, route.get("footer", "")]
    else:
        link = f"{article.url}?utm_source={service}&utm_medium=social&utm_campaign=buffer"
        blocks = ([heading, lead, f"{label} · {link}"] if mode == "summary"
                  else [lead, f"{label} · {heading}", link])
        if route.get("card"):
            meta["linkAttachment"] = {"url": link}
    text = "\n\n".join(b for b in blocks if b)
    if any(term in text for term in route.get("exclude", [])):
        raise ValueError("excluded text")
    payload = {"channelId": route["id"], "text": text, "mode": "customScheduled",
               "schedulingType": "automatic", "dueAt": stamp(at)}
    if meta:
        payload["metadata"] = {service: meta}
    return payload


def prepare(pool, service, route, due, rows, checks, verify):
    if not due:
        return
    focus = route.get("focus", [])

    def rank(a):
        priority = next((i for i, topic in enumerate(focus) if topic in a.title), len(focus))
        return -int(a.slug[:8]), priority

    missing = Counter()
    for article in sorted(pool, key=rank):
        if not due:
            return
        if article.needs_review() or used(article, rows):
            continue
        try:
            payload = compose(article, service, route, due[0])
        except ValueError:
            continue
        if route["format"] == "portrait":
            from buffer_short import _pages, can_render_short
            if not can_render_short(article.title, article.paragraphs):
                continue
            captions = "".join(_pages(article.paragraphs))
            if "我们" in captions or any(term in captions for term in route.get("exclude", [])):
                continue
        day = article.slug[:8]
        if article.slug not in checks:
            if missing[day] >= 4:
                continue
            checks[article.slug] = verify(article)
        if not checks[article.slug]:
            missing[day] += 1
            continue
        yield article, payload, due.pop(0)


def enqueue(api, article, payload, at, route, *, existing=None):
    if route["format"] == "portrait":
        from buffer_short import render_short
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "clip.mp4"
            render_short(article.title, article.paragraphs, path, label=route.get("label", BRAND))
            asset = api.upload(path)
        payload["assets"] = [{"video": {"id": asset}}]
    if existing is None:
        return api.submit(payload, at)
    return edit_scheduled(api, existing, payload, at)


def revisions(rows, pool, route, service, now, checks, verify):
    """Opt-in, exact slot and prior template match. Never change sent or manual copy."""
    old = route.get("relabel")
    if not old:
        return
    for row in rows:
        if (row["status"] != "scheduled" or not row.get("dueAt")
                or row.get("schedulingType") != "automatic" or row.get("sentAt")):
            continue
        at = instant(row).astimezone(now.tzinfo)
        if at.strftime("%Y-%m-%dT%H:%M") not in old["slots"] or at <= now + 5 * MINUTE:
            continue
        for article in pool:
            if not used(article, [row]) or article.needs_review():
                continue
            try:
                previous = compose(article, service, {**route, **old}, at)
                current = compose(article, service, route, at)
            except ValueError:
                continue
            if same_copy(current["text"], row.get("text")):
                break
            if not same_copy(previous["text"], row.get("text")):
                continue
            if article.slug not in checks:
                checks[article.slug] = verify(article)
            if not checks[article.slug]:
                raise DistributionError("source unavailable for edit")
            yield row, article, current, at
            break


def refill(api, routes, now, pool, *, apply=False, verify=is_public):
    allowed, posts = api.snapshot(now)
    checks, receipts, failures = {}, {}, set()
    for i, (service, route) in enumerate(routes.items(), 1):
        channel = route["id"]
        if service not in allowed or channel != api.channels[service]:
            failures.add(i)
            log(f"Route {i}: unavailable or paused")
            continue
        rows = [p for p in posts if p["channelId"] == channel]
        try:
            changes = list(revisions(rows, pool, route, service, now, checks, verify))
            for row, article, payload, at in changes:
                if apply:
                    post = enqueue(api, article, payload, at, route, existing=row)
                    receipts[post["id"]] = (i, channel, article, at, payload["text"])
            if changes:
                log(f"Route {i}: {'revised' if apply else 'would revise'} {len(changes)}")
            weekly = api.weekly.get(channel)
            if weekly and weekly["sent"] + weekly["scheduled"] >= weekly["limit"]:
                log(f"Route {i}: weekly limit reached")
            if any(p["status"] in ACTIVE and (not p.get("dueAt") or instant(p) <= now) for p in rows):
                log(f"Route {i}: pending delivery")
            due = calendar(now, rows, route, api.capacity, weekly)
            # On a thin inventory give the first opening on each date priority.
            if len(due) > 1:
                opening = {at.date(): at for at in reversed(due)}
                due.sort(key=lambda at: (at != opening[at.date()], at))
            selected = 0
            for article, payload, at in prepare(pool, service, route, due, rows, checks, verify):
                if apply:
                    post = enqueue(api, article, payload, at, route)
                    receipts[post["id"]] = (i, channel, article, at, payload["text"])
                rows.append(payload)
                selected += 1
            if due and not selected and not any(p.get("status") in ACTIVE for p in rows):
                failures.add(i)
                log(f"Route {i}: no verified candidate")
            log(f"Route {i}: {'submitted' if apply else 'preview'} {selected}")
        except Exception as exc:
            # Neither remote errors nor media tools may echo inputs into job logs.
            reason = str(exc) if isinstance(exc, DistributionError) else type(exc).__name__
            log(f"Route {i}: {reason}")
            failures.add(i)
    if apply and (receipts or failures):
        _, posts = api.snapshot(datetime.now(now.tzinfo))
        by_id = {p["id"]: p for p in posts}
        for pid, (i, channel, article, at, expected) in receipts.items():
            p = by_id.get(pid)
            if (not p or p["channelId"] != channel or p["schedulingType"] != "automatic"
                    or p["status"] not in {"scheduled", "sending", "sent"} or not used(article, [p])
                    or not same_copy(expected, p.get("text"))
                    or not p.get("dueAt") or abs(instant(dict(p, sentAt=None)) - at) > MINUTE):
                failures.add(i)
                log(f"Route {i}: invalid readback")
    for i, (service, channel) in enumerate(api.channels.items(), 1):
        route = routes.get(service, {})
        if route.get("label"):
            marker = ("#" + route["label"] if route["format"] == "portrait"
                      else route["label"] + " · ")
            matched = sum(p["channelId"] == channel and p["status"] == "scheduled"
                          and marker in (p.get("text") or "") for p in posts)
            log(f"Route {i}: current label in queue {matched}")
            if not apply and getattr(api, "query", None) == INSPECT_SNAPSHOT:
                credited = [p for p in posts if p["channelId"] == channel and marker in (p.get("text") or "")
                            and p.get("schedulingType") == "automatic"]
                live = sum(p["status"] == "sent" and bool(p.get("externalLink")) and instant(p) >= now - DAY
                           for p in credited)
                verified = 0
                for p in credited:
                    if p["status"] != "scheduled" or not p.get("dueAt"):
                        continue
                    if route["format"] == "portrait" and not video_attached(p):
                        continue
                    for article in pool:
                        if not used(article, [p]) or article.needs_review():
                            continue
                        try:
                            text = compose(article, service, route, instant(p))["text"]
                        except ValueError:
                            continue
                        if not same_copy(text, p.get("text")):
                            continue
                        if article.slug not in checks:
                            checks[article.slug] = verify(article)
                        verified += int(checks[article.slug])
                        break
                log(f"Route {i}: verified copy and source {verified}, recent public receipts {live}")
        recent = Counter(p["status"] for p in posts if p["channelId"] == channel
                         and (p["status"] in ACTIVE or instant(p) >= now - DAY))
        if recent["error"]:
            failures.add(i)
        log(f"Route {i}: queued {recent['scheduled']}, delivered {recent['sent']}, errors {recent['error']}")
    log(f"Queue bound {api.capacity}, API remaining {api.remaining}, failed routes {len(failures)}")
    return not failures


def main(*, key=None, raw=None):
    if key is None:
        key = os.environ.pop("BUFFER_AUX_API_KEY")
    if raw is None:
        raw = os.environ.pop("BUFFER_AUX_CONFIG")
    config = settings(raw)
    routes = config["routes"]
    ids = {service: route["id"] for service, route in routes.items()}
    api = Buffer(key, {**ids, "organizationId": config.get("organizationId")}, services=routes)
    now = datetime.now(ZoneInfo(config.get("timezone", SHANGHAI.key)))
    pool = candidates(now.astimezone(SHANGHAI).date(), LOOKBACK)
    apply = os.environ.get("PUBLISH") == "true"
    if not apply:
        api.query = INSPECT_SNAPSHOT
    return refill(api, routes, now, pool, apply=apply)


if __name__ == "__main__":
    try:
        raise SystemExit(0 if main() else 1)
    except Exception as error:
        log(str(error) if isinstance(error, DistributionError) else type(error).__name__)
        raise SystemExit(1)
