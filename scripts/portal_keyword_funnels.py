"""Same-page, same-channel counts over adjacent, complete Beijing-date windows."""
from collections import defaultdict
from datetime import timedelta

import summarize_portal_growth_range as growth


CHANNELS = ("search_referral_sessions", "ai_referral_sessions")
MEASURES = ("sessions", "report_open_sessions", "ai_question_sessions", "report_request_sessions",
            "membership_or_access_application_sessions")


def landing_counts(sessions, paths, referral_channel, minimum):
    groups = defaultdict(list)
    for session in sessions:
        # Anonymous fallback grouping cannot reliably connect a first landing
        # and a later form/chat action to the same visit.
        if not session.key.startswith("session:"):
            continue
        path = session.landing_path.removesuffix("index.html")
        channel = referral_channel(session)
        if path in paths and channel:
            groups[(path, channel)].append(session)
    counts = {}
    for path in paths:
        for channel in CHANNELS:
            landed = groups[(path, channel)]
            metrics = dict.fromkeys(MEASURES)
            if not landed:
                metrics["sessions"] = 0
            elif len(landed) >= minimum:
                metrics.update(
                    sessions=len(landed),
                    report_open_sessions=sum(s.has("report_open") for s in landed),
                    ai_question_sessions=sum(any(e.get("type") == "report_chat_interaction" and e.get("action") == "submit"
                                                 for e in s.events) for s in landed),
                    report_request_sessions=sum(any(e.get("type") == "report_request" and e.get("action") in {"submitted", "deduplicated"}
                                                    for e in s.events) for s in landed),
                    membership_or_access_application_sessions=growth.membership_success_sessions(landed, {"membership", "access"}),
                )
            counts[(path, channel)] = metrics
    return counts


def landing_funnel(current, previous, paths, start, end, covered, referral_channel, minimum):
    length = end - start + timedelta(days=1)
    previous_start, previous_end = start - length, start - timedelta(days=1)
    dates = {d.isoformat() for d in growth.date_range(start, end)}
    previous_dates = {d.isoformat() for d in growth.date_range(previous_start, previous_end)}
    complete = dates.issubset(covered)
    comparable = complete and previous is not None and previous_dates.issubset(covered)
    now = landing_counts(current, paths, referral_channel, minimum)
    prior = landing_counts(previous, paths, referral_channel, minimum) if comparable else {}
    rows = []
    for key in sorted(now):
        before = prior.get(key)
        rows.append({"path": key[0], "source": key[1], "current": now[key], "previous": before,
                     "change": {k: now[key][k] - before[k] if before and before[k] is not None and now[key][k] is not None
                                else None for k in MEASURES}})
    return {"previous_start": previous_start.isoformat(), "previous_end": previous_end.isoformat(),
            "previous_comparable": comparable, "rows": rows}
