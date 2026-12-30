"""Protect daily coverage, then use the available cadence with ten percent headroom."""
from datetime import timedelta
import json
import os
import re

import buffer_dispatch as queue
from buffer_articles import BRAND, END, _byline, _excerpt, _twitter_copy_weight, is_public, social_headline
import buffer_profile as calendar


def preferences():
    """Only preselected public terms are supplied; never log configuration or copy."""
    config = json.loads(os.environ.pop("QUEUE_AUDIENCE", "") or "{}")
    for name in ("publishers", "topics"):
        words = config.get(name, [])
        if (not isinstance(words, list) or len(words) > 40 or
                not all(isinstance(s, str) and re.fullmatch(r"[\w .-]{1,38}", s) for s in words)):
            raise ValueError("invalid ranking settings")
    if not re.fullmatch(r"[\w -]{0,20}", config.get("display", "")):
        raise ValueError("invalid display name")
    return config


def audience_order(pool, config, focus=(), alternate=False):
    """Prefer an attributed, timely answer to a reader question, then rotate."""
    publishers = config.get("publishers", [])
    topics = config.get("topics", [])
    def score(article):
        issuer, subject = _byline(article.title)
        context = subject + " " + article.paragraphs[0]
        evidence = bool(re.search(r"\d(?:%|万|亿|倍|个基点|美元)|指引|同比|环比|毛利率|库存", context))
        priority = next((len(publishers)-i for i, label in enumerate(publishers) if issuer == label), 0)
        topic = any(word.casefold() in context.casefold() for word in topics)
        local = any(word in subject for word in focus)
        return (int(article.slug[:8]), bool(issuer and article.report_key),
                4 * topic + 3 * local + 2 * evidence + min(priority, 4), priority)
    ranked = sorted((a for a in pool if not a.needs_review()), key=score, reverse=True)
    if alternate and len(ranked) > 1 and score(ranked[0])[:2] == score(ranked[1])[:2]:
        ranked[:2] = ranked[1::-1]
    return ranked


def evidence(article):
    """Prefer a self-contained complete sentence over a dateline."""
    issuer, subject = _byline(article.title)
    options = []
    for paragraph in article.paragraphs[:2]:
        offset = 0
        for end in END.finditer(paragraph):
            sentence = paragraph[offset:end.end()].strip()
            offset = end.end()
            if (not 20 <= len(sentence) <= 130 or _excerpt(sentence, len(sentence)) != sentence
                    or re.search(r"我们|本人|建议买|建议卖|详情见|如图|^但|^这|^其|^该|^因此|^对此|^上述", sentence)):
                continue
            numbers = re.findall(r"\d[\d,.]*(?:%|％|亿|万|倍|个基点|个百分点|元|天)", sentence)
            if not numbers:
                continue
            overlap = {subject[i:i+2] for i in range(len(subject)-1)
                       if re.fullmatch(r"[\u3400-\u9fff]{2}", subject[i:i+2]) and subject[i:i+2] in sentence}
            if not overlap:
                continue
            points = min(len(overlap), 6) + min(len(numbers), 3) + 2 * bool(issuer and issuer in sentence)
            options.append((points, sentence))
    return [s for _, s in sorted(options, key=lambda p: -p[0])]


def question(text):
    """Ask about a measure actually visible in this excerpt."""
    for marker, prompt in (
        ("佣金", "销售佣金分哪几档？"), ("流水", "研报给出的流水估算是多少？"),
        ("毛利率", "研报里的毛利率是多少？"), ("同比", "同比变化有多大？"),
        ("环比", "与上一期相比，变化有多大？"), ("资本开支", "资本开支有多大？"),
        ("库存", "库存变动幅度有多大？"),
    ):
        if marker == "佣金" and not re.search(r"佣金[^。！？]*[档級级][^。！？]*%", text):
            continue
        if marker == "流水" and not re.search(r"流水[^。！？]*(?:估计|预计|预期|测算)", text):
            continue
        if re.search(marker + r"[^。！？]{0,35}\d[\d,.]*(?:%|％|亿|万|倍|天|个基点|个百分点)", text):
            return prompt
    return ""


def reader_copy(article, text, mode, config):
    """Keep source sentences, the credit and the canonical destination intact."""
    display = config.get("display")
    if not display:
        return text
    # The original heading or excerpt stays first, including on shortened links.
    parts = text.split("\n\n")
    if mode == "twitter":
        heading = social_headline(article.title)
        url = text[text.rindex("https://"):]
        for sentence in evidence(article):
            for credit in (BRAND + " · " + display, BRAND):
                candidate = f"{heading}\n\n{sentence}\n\n{credit} "
                if _twitter_copy_weight(candidate) + 23 <= 280:
                    return candidate + url
    prompt = question(parts[1]) if len(parts) >= 3 else ""
    if mode in ("linkedin", "summary") and len(parts) >= 3 and prompt:
        if prompt[:-1] not in parts[0] and not parts[0].endswith(("?", "？")):
            parts.insert(1, prompt)
    if mode == "portrait":
        return text
    # Leave a compact post alone whenever the longer attribution would displace evidence.
    candidate = "\n\n".join(parts)
    old = "\n\n" + BRAND + " "
    if old not in candidate:
        return text
    copy = candidate.replace(old, "\n\n" + BRAND + " · " + display + " ", 1)
    if mode == "twitter" and _twitter_copy_weight(copy.rpartition("https://")[0]) + 23 > 280:
        return text
    if mode == "summary":
        copy = copy.replace(display + " · https://", display + " · 阅读研报解读 https://")
    if mode == "linkedin":
        copy = copy.replace(" · 阅读全文 https://", " · 阅读完整解读 https://")
    return copy


def activity(rows, day, now):
    """Separate a published receipt, a pending delivery and a terminal error."""
    sent = reserved = links = 0
    for item in rows:
        if not (item.get("sentAt") or item.get("dueAt")):
            continue
        at = queue.instant(item).astimezone(now.tzinfo)
        if at.date() != day:
            continue
        if item["status"] == "sent" and item.get("sentAt") and at <= now:
            sent += 1
            links += bool((item.get("externalLink") or "").strip())
        elif item["status"] in {"scheduled", "sending"} and item.get("schedulingType") == "automatic":
            reserved += 1
    return sent, links, reserved


def quota(limit):
    return max(1, limit * 9 // 10) if limit > 0 else 0


def opportunities(api, allowed, posts, routes, now, day, pool, added):
    names = list(api.channels)
    shift = ((day or now.date()).toordinal() + int(bool(routes))) % len(names)
    extra = []
    for service in names[shift:] + names[:shift]:
        if service not in allowed:
            continue
        channel = api.channels[service]
        rows = [p for p in posts if p["channelId"] == channel]
        if any(p["status"] in queue.ACTIVE and (not p.get("dueAt") or queue.instant(p) <= now)
               for p in rows):
            continue
        errors = {queue.instant(p).astimezone(now.tzinfo).date() for p in rows if
                  p["status"] == "error" and (p.get("dueAt") or p.get("sentAt"))}
        capacity = quota(api.capacity)
        free = capacity - sum(p["status"] in queue.ACTIVE for p in rows)
        weekly = api.weekly.get(channel)
        if weekly:
            weekly = dict(weekly, limit=quota(weekly["limit"]), scheduled=weekly["scheduled"] + added.get(service, 0))
            free = min(free, weekly["limit"] - weekly["scheduled"] - weekly["sent"])
        if free <= 0:
            continue
        if routes:
            openings = calendar.calendar(now, rows, routes[service], capacity, weekly)
        else:
            stock = sum(not a.needs_review() and not queue.used(a, rows) for a in pool) if not day else None
            openings = queue.slots(service, now, rows, stock=stock)
        choices = [at for at in openings if (not day or at.date() == day) and at.date() not in errors]
        if not day:
            extra.extend((service, at) for at in choices[:free])
            continue
        if not choices:
            continue
        preferred = next((at for at in choices if 8 <= at.hour < 21), None)
        if not routes and service != "youtube" and preferred is None and day > now.date():
            continue
        yield service, preferred or choices[0]
    yield from sorted(extra, key=lambda item: item[1])


def plan_item(api, pool, service, at, routes, config, posts, checks, verify):
    route = routes.get(service)
    rows = [p for p in posts if p["channelId"] == api.channels[service]]
    eligible = audience_order((a for a in pool if not queue.used(a, rows)), config,
                              (route or {}).get("focus", []), alternate=bool(routes))
    # Rotate stories across destinations where possible. Never recycle one on
    # the same destination within the lookback, even if its link was shortened.
    eligible.sort(key=lambda a: (int(a.slug[:8]) * -1, queue.used(a, posts)))
    if not route:
        chosen = queue.choose(eligible, 1, checks, verify, service=service)
        if chosen:
            article = chosen[0]
            return article, {"text": reader_copy(article, article.text(service), service, config)}
    else:
        # Use the existing media, length and excluded-term checks for the destination.
        for article, payload, _ in calendar.prepare(eligible, service, route, [at], rows, checks, verify):
            copy = reader_copy(article, payload["text"], route["format"], config)
            if not any(term in copy for term in route.get("exclude", [])):
                payload["text"] = copy
            return article, payload
    return None


def reconcile(api, now, pool, *, routes=None, apply=False, verify=is_public, video_gate=None,
              ledger=None, config=None):
    """A known restriction can fall through. An uncertain write must stop for readback."""
    config = preferences() if config is None else config
    routes = routes or {}
    api.query = queue.INSPECT_SNAPSHOT
    allowed, posts = api.snapshot(now)
    # Restrict only new openings. Existing media still counts towards
    # coverage, duplicate checks and any delivery alerts or readbacks.
    if os.environ.get("QUEUE_MEDIA_READY", "true") != "true":
        allowed = {name for name in allowed if name != "youtube"
                   and routes.get(name, {}).get("format") != "portrait"}
    names = list(api.channels)
    checks = {}
    errors = []
    for i, (name, cid) in enumerate(api.channels.items(), 1):
        rows = [r for r in posts if r["channelId"] == cid and
                (r["status"] in queue.ACTIVE or (r.get("sentAt") or r.get("dueAt")) and queue.instant(r) >= now - queue.DAY)]
        sent = [r for r in rows if r["status"] == "sent" and r.get("sentAt")]
        failed = [r for r in rows if r["status"] == "error"]
        errors.extend((name, r) for r in failed)
        linked = sum(bool((r.get("externalLink") or "").strip()) for r in sent)
        queued = sum(r["status"] == "scheduled" for r in rows)
        queue.log(f"Route {i}: queued {queued}, delivered {len(sent)}, linked {linked}, errors {len(failed)}")
    if not routes and queue.delivery_alerts(errors, ledger=ledger, apply=apply):
        queue.log("::warning::A recent automatic delivery failed. Checking daily coverage.")
    yesterday, links, _ = activity(posts, now.date() - queue.DAY, now)
    queue.log(f"Coverage yesterday: sent {yesterday}, public receipts {links}")
    if not yesterday:
        queue.log("::warning::No confirmed delivery on the previous calendar day.")
    posts = list(posts)
    pool = list(pool)
    added = {}
    blocked = set()
    created = {}
    gate_checked = False
    preview_spent = 0
    readback = getattr(api, "snapshot_pages", 1) + 1

    def can_spend(cost):
        room = getattr(api, "free_headroom", None)
        if room is None:
            # Older responses expose only a single remaining allowance.
            if api.remaining is None:
                return False
            room = max(0, api.remaining - min(3, len(names)) * 100)
        return room >= cost + readback + preview_spent

    def accept(service, at):
        nonlocal gate_checked, preview_spent
        if service in blocked:
            return False
        route_id = names.index(service) + 1
        media = service == "youtube" or routes.get(service, {}).get("format") == "portrait"
        cost = 1 + int(media)
        if not can_spend(cost):
            return False
        if service == "youtube" and video_gate and not gate_checked:
            gate_checked = True
            try:
                if video_gate(api):
                    queue.log(f"Route {route_id}: automatic delivery restricted, no upload or write")
                    blocked.add(service)
                    return False
            except queue.DistributionError:
                queue.log(f"Route {route_id}: automatic delivery unconfirmed, choosing another route")
                blocked.add(service)
                return False
            if not can_spend(cost):
                return False
        pick = plan_item(api, pool, service, at, routes, config, posts, checks, verify)
        if not pick:
            blocked.add(service)
            return False
        article, payload = pick
        if apply:
            if routes:
                new = calendar.enqueue(api, article, payload, at, routes[service])
            else:
                new = api.create(service, article, at, copy=payload["text"])
            if not new.get("id") or new["id"] in created or any(p.get("id") == new["id"] for p in posts):
                raise queue.DistributionError("unconfirmed scheduling identity")
            if new.get("text") and not queue.same_copy(payload["text"], new["text"]):
                raise queue.DistributionError("unexpected scheduling copy")
            created[new["id"]] = (service, at, article, payload["text"], media)
        else:
            preview_spent += cost
        posts.append(dict(channelId=api.channels[service], status="scheduled", dueAt=queue.stamp(at),
                          schedulingType="automatic", text=payload["text"]))
        added[service] = added.get(service, 0) + 1
        return True

    covered = True
    for offset in (0, 1):
        day = now.date() + offset * queue.DAY
        sent, links, scheduled = activity(posts, day, now)
        label = "today" if not offset else "tomorrow"
        queue.log(f"Coverage {label}: sent {sent}, public receipts {links}, pending {scheduled}")
        if sent or scheduled:
            continue
        choices = opportunities(api, allowed, posts, routes, now, day, pool, added)
        if not any(accept(service, at) for service, at in choices):
            queue.log(f"Coverage {label}: no confirmed opening")
            if not offset:
                covered = False
    # Start from the updated calendar. Existing coverage does not cap output.
    for service, at in opportunities(api, allowed, posts, routes, now, None, pool, added):
        if not can_spend(1):
            break
        accept(service, at)
    # A write timeout or an ambiguous receipt stops the run, without a replay.
    # A single full readback verifies the batch and preserves request headroom.
    if created:
        _, observed = api.snapshot(now)
        for new_id, (service, at, article, text, media) in created.items():
            matched = [p for p in observed if p.get("id") == new_id]
            if len(matched) != 1:
                raise queue.DistributionError("missing scheduled record")
            item = matched[0]
            if (item["status"] not in {"scheduled", "sending", "sent"} or item["channelId"] != api.channels[service]
                    or item.get("schedulingType") != "automatic" or not item.get("dueAt")
                    or abs(queue.instant(dict(item, sentAt=None)) - at) > timedelta(minutes=1)
                    or not queue.used(article, [item]) or not queue.same_copy(text, item.get("text"))):
                raise queue.DistributionError("calendar readback mismatch")
            if item["status"] == "scheduled" and media and not queue.video_attached(item):
                raise queue.DistributionError("scheduled attachment missing")
    for i, name in enumerate(names, 1):
        status = "verified additions" if apply else "preview openings"
        queue.log(f"Route {i}: {status} {added.get(name, 0)}")
    if not can_spend(1):
        queue.log("Queue requests remaining near reserve or unavailable, additional entries deferred")
    queue.log(f"Requests remaining {api.remaining}, sources checked {len(checks)}")
    return covered or bool(sum(activity(posts, now.date(), now)))
