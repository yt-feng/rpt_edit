"""Same-page, same-channel counts over adjacent, complete Beijing-date windows."""
from collections import defaultdict
from datetime import timedelta
import re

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


HOME_MODES = ("home_research", "home_hero", "legacy_unclassified")
HOME_MEASURES = ("verified_signed_in_at_entry_sessions", "research_start_sessions", "research_submit_sessions", "report_open_sessions",
                 "registration_success_sessions", "membership_or_access_application_sessions")
APPLICATION = "membership_or_access_application_sessions"
REPORT_STAGES = ("cta_impression", "cta_click", "form_open", "form_start", "form_submit", "application_accepted")
REPORT_FUNNEL_SCOPE = ("Explicit report-entry sessions with membership-v1 report_landing observations. "
                       "All stages are membership events on the exact static report page where the session landed. "
                       "Client time and, for ties, unambiguous client sequence determine order. Acceptance includes successful deduplication. "
                       "Missing stage observations, ambiguous order and small counts have no rate.")
REPORT_ENTRY = re.compile(r"/(?:[a-z]{2,3}(?:-[a-zA-Z]{2,4})?/)?(?:(?P<static>reports/[a-f0-9]{16,64}\.html)|report\.html|doc\.html)")
HOME_SCOPE = "All referral sources; explicit sessions entering the Chinese root with an observed root page_view. Classify the first view by placement; signed-in requires a server-authenticated account on that same view. Missing authentication and membership are unclassified."
HOME_RATES = "Observed action sessions divided by landing sessions in that group and window. Count each session once per action. Research starts at composer_start or prompt_selected; submits require submit. Rates are session associations, not sequential or causal conversion."
HOME_PRIVACY = "Counts from 1 through the minimum minus one and their rates are withheld. No observed members of a group and unavailable application instrumentation have no outcome rate."


def home_page_view(session):
    # A catalog URL or generic 'home' session attribute alone cannot identify
    # a layout. Exclude sessions without an actual view of the root document.
    if session.landing_path not in {"/", "/index.html"}:
        return None
    for event in session.events:
        if event.get("type") == "page_view" and event.get("path") and growth.normalize_path(event["path"]) in {"/", "/index.html"}:
            return event
    return None


def observed_actions(sessions, home, signed_in):
    counts = {APPLICATION: growth.membership_success_sessions(sessions, {"membership", "access"})}
    if home:
        counts.update(verified_signed_in_at_entry_sessions=signed_in, research_start_sessions=0, research_submit_sessions=0, report_open_sessions=0,
                      registration_success_sessions=0)
        for session in sessions:
            chat = {event.get("action") for event in session.events if event.get("type") == "report_chat_interaction"}
            counts["research_start_sessions"] += bool(chat & {"composer_start", "prompt_selected"})
            counts["research_submit_sessions"] += "submit" in chat
            counts["report_open_sessions"] += session.has("report_open")
            counts["registration_success_sessions"] += session.successful_registration()
    return counts


def experience_group(sessions, minimum, home, signed_in=0):
    size = len(sessions)
    labels = HOME_MEASURES if home else (APPLICATION,)
    retained = size >= minimum
    result = {"state": "observed" if retained else "suppressed" if size else "no_observed_sessions",
              "sessions": size if retained or not size else None}
    counts = observed_actions(sessions, home, signed_in) if retained else {}
    result["counts"] = {}
    for label in labels:
        count = counts.get(label)
        result["counts"][label] = count if count == 0 or count is not None and count >= minimum else None
    result["rates"] = {label: growth.safe_rate(value, size) for label, value in result["counts"].items()}
    return result


def report_stage_depth(times, *, allow_uncertain):
    previous = None
    for index, stage in enumerate(REPORT_STAGES):
        stamps = times.get(stage, [])
        if allow_uncertain and None in stamps:
            continue
        valid = [stamp for stamp in stamps if stamp is not None and
                 (previous is None or stamp > previous or allow_uncertain and stamp == previous)]
        if not valid:
            return index
        previous = min(valid)
    return len(REPORT_STAGES)


def report_landing_application(sessions, minimum):
    observed = set()
    definite = [0] * len(REPORT_STAGES)
    possible = [0] * len(REPORT_STAGES)
    for session in sessions:
        match = REPORT_ENTRY.fullmatch(session.landing_path)
        if not match or not match["static"]:
            continue
        by_time = defaultdict(set)
        for event in growth.membership_events(session, {"membership"}):
            if (event.get("placement") != "report_landing" or event.get("measurement_version") != growth.MEMBERSHIP_MEASUREMENT_VERSION
                    or growth.normalize_path(event.get("path")) != session.landing_path):
                continue
            action = event.get("action")
            if action in growth.MEMBERSHIP_SUCCESS_ACTIONS and event.get("status") == "success":
                action = "application_accepted"
            elif action not in REPORT_STAGES[:-1]:
                continue
            observed.add(action)
            seq = event.get("journey_sequence")
            if type(seq) is not int or not 1 <= seq <= 1_000_000:
                seq = None
            by_time[growth.parse_instant(event.get("client_ts"))].add((action, seq))
        times = defaultdict(list)
        for stamp, events in by_time.items():
            sequences = {seq for _, seq in events}
            ordered = None not in sequences and len(sequences) == len(events)
            for action, seq in events:
                times[action].append((stamp, seq if ordered else 0) if stamp is not None else None)
        for counts, uncertain in ((definite, False), (possible, True)):
            depth = report_stage_depth(times, allow_uncertain=uncertain)
            for index in range(depth):
                counts[index] += 1
    counts = {}
    rates = {}
    previous = None
    coverage = len(sessions) >= minimum
    for index, stage in enumerate(REPORT_STAGES):
        coverage = coverage and stage in observed
        value = definite[index]
        counts[stage] = value if coverage and value == possible[index] and (value == 0 or value >= minimum) else None
        rates[stage] = growth.safe_rate(counts[stage], previous)
        previous = counts[stage]
    return {"scope": REPORT_FUNNEL_SCOPE, "counts": counts, "rates_from_previous": rates}


def experience_window(sessions, start, end, covered, minimum):
    dates = {day.isoformat() for day in growth.date_range(start, end)}
    groups = defaultdict(list)
    signed_in = defaultdict(int)
    seen = set()
    for session in sessions:
        if not session.key.startswith("session:") or session.key in seen:
            continue
        seen.add(session.key)
        view = home_page_view(session)
        if view:
            placement = view.get("placement")
            mode = placement if placement in HOME_MODES[:2] else "legacy_unclassified"
            groups[mode].append(session)
            account = view.get("user")
            if isinstance(account, dict) and account.get("id"):
                signed_in[mode] += 1
        elif REPORT_ENTRY.fullmatch(session.landing_path):
            groups["report_detail_entry"].append(session)
    return {"start_date": start.isoformat(), "end_date": end.isoformat(), "days_with_events": len(dates & covered),
            "complete": dates.issubset(covered),
            "layouts": {layout: experience_group(groups[layout], minimum, True, signed_in[layout]) for layout in HOME_MODES},
            "report_detail_entry": experience_group(groups["report_detail_entry"], minimum, False),
            "report_landing_application": report_landing_application(groups["report_detail_entry"], minimum)}


def validate_homepage_experience(value, start, end, minimum, current_days, comparable):
    if (not isinstance(value, dict) or set(value) != {"scope", "rate_definition", "privacy_rule", "current", "previous"}
            or (value["scope"], value["rate_definition"], value["privacy_rule"]) != (HOME_SCOPE, HOME_RATES, HOME_PRIVACY)):
        raise ValueError("Invalid homepage experience scope")
    length = (end - start).days + 1
    for period in ("current", "previous"):
        window = value[period]
        if period == "previous" and window is None:
            if comparable:
                raise ValueError("Missing comparable homepage window")
            continue
        offset = timedelta(days=length if period == "previous" else 0)
        if (not isinstance(window, dict) or set(window) - {"report_landing_application"} != {"start_date", "end_date", "days_with_events", "complete", "layouts", "report_detail_entry"}
                or (window["start_date"], window["end_date"]) != ((start-offset).isoformat(), (end-offset).isoformat())
                or type(window["days_with_events"]) is not int or not 0 <= window["days_with_events"] <= length
                or window["complete"] is not (window["days_with_events"] == length) or set(window["layouts"]) != set(HOME_MODES)
                or period == "current" and window["days_with_events"] != current_days
                or period == "previous" and comparable is not (window["complete"] and current_days == length)):
            raise ValueError("Invalid homepage experience coverage")
        rows = [(group, HOME_MEASURES) for group in window["layouts"].values()]
        rows.append((window["report_detail_entry"], (APPLICATION,)))
        for group, labels in rows:
            if not isinstance(group, dict) or set(group) != {"state", "sessions", "counts", "rates"}:
                raise ValueError("Invalid homepage aggregate")
            n = group["sessions"]
            if n is not None and (type(n) is not int or n != 0 and n < minimum):
                raise ValueError("Invalid homepage session denominator")
            state = "suppressed" if n is None else "no_observed_sessions" if n == 0 else "observed"
            if group["state"] != state or set(group["counts"]) != set(labels) or set(group["rates"]) != set(labels):
                raise ValueError("Invalid homepage measurements")
            for label, count in group["counts"].items():
                if count is not None and (type(count) is not int or not n or not 0 <= count <= n or 0 < count < minimum):
                    raise ValueError("Invalid homepage outcome count")
                if group["rates"][label] != growth.safe_rate(count, n):
                    raise ValueError("Invalid homepage outcome rate")
        if "report_landing_application" in window:
            funnel = window["report_landing_application"]
            if (not isinstance(funnel, dict) or set(funnel) != {"scope", "counts", "rates_from_previous"}
                    or funnel["scope"] != REPORT_FUNNEL_SCOPE
                    or any(not isinstance(funnel[key], dict) or set(funnel[key]) != set(REPORT_STAGES)
                           for key in ("counts", "rates_from_previous"))):
                raise ValueError("Invalid report entry stage measurements")
            limit = window["report_detail_entry"]["sessions"]
            denominator = limit
            previous = None
            for stage in REPORT_STAGES:
                count = funnel["counts"][stage]
                if count is not None:
                    if type(count) is not int or not denominator or not 0 <= count <= limit or 0 < count < minimum:
                        raise ValueError("Invalid report entry stage count")
                    limit = count
                if funnel["rates_from_previous"][stage] != growth.safe_rate(count, previous):
                    raise ValueError("Invalid report entry stage rate")
                previous = count


def landing_funnel(current, previous, paths, start, end, covered, referral_channel, minimum):
    current = list(current)
    previous = list(previous) if previous is not None else None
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
            "previous_comparable": comparable, "rows": rows, "homepage_experience": {
                "scope": HOME_SCOPE, "rate_definition": HOME_RATES, "privacy_rule": HOME_PRIVACY,
                "current": experience_window(current, start, end, covered, minimum),
                "previous": experience_window(previous, previous_start, previous_end, covered, minimum) if previous is not None else None}}
