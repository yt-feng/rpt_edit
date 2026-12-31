#!/usr/bin/env python3
"""Build a privacy-preserving portal growth review from private R2 analytics.

The report is intentionally aggregate-only. Raw visitor/session identifiers, IP
hashes, email addresses, full referrer URLs, user agents, and search text stay
inside the private R2 archive and the analysis process. Product metrics exclude
known bots and administrative events.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from portal_analytics_day_cache import list_entries, load_day
from portal_analytics_records import read_analytics_records
from portal_entry_evidence import AI_DOMAINS, PAID, SOCIAL_TAGS, ai_entry, entry_language
from build_portal_suite_site import (
    INSTITUTION_HUBS,
    TOPIC_HUBS,
    normalized_alias_matches,
)


BJT = timezone(timedelta(hours=8))
BOT_HINTS = {"verified_bot", "likely_bot", "user_agent_bot"}
BOT_RE = re.compile(
    r"(?:lightpanda|meta-webindexer|meta-externalagent|bot|spider|crawler|headless|lighthouse|python|curl|wget|scrapy|httpclient|preview|monitor)",
    re.IGNORECASE,
)
ADMIN_EVENT_TYPES = {
    "admin_hot_report_upload",
    "admin_text_only_pdf_upload",
    "admin_user_update",
    "daily_file_download",
    "delivery_link_generate",
}
SERVER_AUDIT_EVENT_TYPES = {"report_chat", "form_confirmation"}
MEMBERSHIP_MEASUREMENT_VERSION = "membership-v1"
MEMBERSHIP_REQUEST_KINDS = {"membership", "access", "support", "privacy", "refund"}
MEMBERSHIP_ACTIONS = {
    "form_impression", "form_open", "form_start", "form_submit", "submitted",
    "deduplicated", "form_error", "form_abandon",
}
MEMBERSHIP_SUCCESS_ACTIONS = {"submitted", "deduplicated"}
POST_DOWNLOAD_ACTIONS = {
    "post_download_shown", "post_download_viewed", "post_download_signup_click",
    "post_download_registered", "post_download_dismiss", "post_download_continue_reading",
    "post_download_discussion", "post_download_research", "post_download_related_open",
}
POST_DOWNLOAD_CONTINUATIONS = {
    "post_download_continue_reading", "post_download_discussion",
    "post_download_research", "post_download_related_open",
}
POST_DOWNLOAD_ACCESS_ACTIONS = {"password_download", "account_download", "account_or_password_download"}
REPORT_LOADING_ACTIONS = {"detail_load_start", "detail_load_fallback", "detail_load_ready", "access_check_error"}
JOURNEY_FEATURE_ACTIONS = {
    "report_entry": {"standard_render", "shortcut_render", "standard_click", "shortcut_click"},
    "course_full": {"access_start", "access_result", "directory_start", "directory_result", "login_click", "verify_click", "request_submit", "request_result"},
    "feedback": {"open", "form_start", "submit", "result"},
    "report_discussion": {"load_result", "login_click", "form_start", "comment_submit", "comment_result", "delete_result"},
    "english_commentary": {"read_click", "login_required", "read_request", "read_success", "read_error", "read_resume"},
}
JOURNEY_INTENTIONAL_ACTIONS = {
    "report_entry": {"standard_click", "shortcut_click"},
    "course_full": {"login_click", "verify_click", "request_submit"},
    "feedback": {"open", "form_start", "submit"},
    "report_discussion": {"login_click", "form_start", "comment_submit", "delete_result"},
    "english_commentary": {"read_click"},
}
JOURNEY_ERROR_CATEGORIES = {"auth", "quota", "forbidden", "network", "timeout", "server", "validation", "unavailable", "unknown"}
FORM_CONFIRMATION_KINDS = {"registration", "report", "course", "membership", "research", "newsfeed", "feedback", "unknown"}
FORM_CONFIRMATION_STATUSES = {"provider_accepted", "failed", "outcome_unknown", "unavailable", "no_email"}
JOURNEY_ACTIONS: dict[str, set[str]] = {
    "membership_request": MEMBERSHIP_ACTIONS | {"cta_impression", "cta_click"},
    "account_auth": {
        "cta_impression", "cta_click", "modal_open", "mode_selected", "form_start",
        "form_submit", "form_abandon", "modal_close", "intent_resumed", "register",
        "login", "login_recovered", "logout", "password_change",
    } | (POST_DOWNLOAD_ACTIONS - {"post_download_related_open"}),
    "report_open": {"post_download_related_open"} | REPORT_LOADING_ACTIONS,
    "journey_interaction": set().union(*JOURNEY_FEATURE_ACTIONS.values()),
    "form_confirmation": {"provider_result"},
    "report_chat_interaction": {
        "entry_impression", "entry_click", "composer_impression", "composer_start",
        "prompt_selected", "auth_prompt", "auth_resume", "submit", "success", "error",
        "timeout", "cancel", "limit_reached", "popular_impression", "popular_click",
        "popular_success", "popular_error", "export_docx_started", "export_docx_ready",
        "export_docx_error", "export_pdf_started", "export_pdf_ready", "export_pdf_error",
        "export_pdf_print_opened", "limit_request_cancel", "limit_request_error",
        "limit_request_submit", "limit_request_success", "limit_request_timeout",
    },
    "reward_checkin": {"daily", "impression", "click", "error", "goal_impression", "goal_click"},
    "reward_claim": {"daily", "points"},
    "report_chat": {"answer", "limit", "request", "popular_list", "popular_read"},
}
JOURNEY_STATUSES = {
    "success", "ok", "completed", "error", "failure", "failed", "limit", "sent",
    "login", "register", "validation", "request_failed", "list_unavailable",
    "already_claimed_today", "already_owned", "anonymous", "authenticated",
    "guest", "signed_in", "pending", "abandoned",
    "interactive", "recovered", "not_found", "timeout", "denied", "deduplicated",
    "provider_accepted", "outcome_unknown", "unavailable", "no_email",
}
JOURNEY_PLACEMENTS = {
    "navigation", "home_hero", "research_intro", "research_limit", "report_detail",
    "earnings_guide_it", "earnings_guide_de", "earnings_guide_fr",
    "daily_goal", "account_modal", "research_tab", "home_research", "blog_article", "public_cache",
    "guest", "registered", "member", "admin", "free", "paid", "premium",
    "account", "membership", "access", "support", "privacy", "refund", "deep_link", "post_download",
    "course_full", "feedback", "report_discussion", "english_commentary", "report_landing", "research_result", "report_entry",
}
JOURNEY_CONTEXTS = {"report", "course"}
ENGAGEMENT_EVENT_TYPES = {
    "search",
    "report_open",
    "report_text_view",
    "download_attempt",
    "download_success",
    "report_request",
    "report_chat_interaction",
    "newsfeed_interaction",
    "course_material_request",
}
INTENTIONAL_CHAT_ACTIONS = {
    "entry_click", "composer_start", "prompt_selected", "submit", "success",
    "popular_click", "popular_success", "export_docx_started", "export_pdf_started",
    "limit_request_submit", "limit_request_success",
}
INTENTIONAL_NEWSFEED_ACTIONS = {
    "category_select", "topic_suggestion_select", "topic_open", "topic_pin", "article_open",
    "topic_create", "topic_request", "email_subscription", "preferences_save", "email_test",
    "email_send", "briefing_toggle",
}
SEARCH_HOST_RE = re.compile(
    r"(?:^|\.)(?:google|bing|baidu|yandex|yahoo|duckduckgo|naver|seznam|sogou|so|sm|brave|mojeek|qwant)\.",
    re.IGNORECASE,
)
SOCIAL_HOST_RE = re.compile(
    r"(?:^|\.)(?:weixin|wechat|linkedin|facebook|instagram|reddit|twitter|x|zhihu|xiaohongshu|t)\.",
    re.IGNORECASE,
)
EXTERNAL_CHANNELS = {"organic_search", "ai_referral", "referral", "social", "email", "campaign"}

# These aliases only classify aggregate on-site search demand.  The output uses
# the canonical TOPIC_HUBS labels and never carries the matched search text into
# the generated review.  Latin abbreviations are matched through
# normalized_alias_matches(), which requires short codes such as AI / EV / ESG
# to be complete tokens.
TOPIC_DEMAND_ALIASES: dict[str, tuple[str, ...]] = {
    "macro-fx-rates": (
        "macro", "macroeconomics", "fx", "forex", "foreign exchange", "rates",
        "fixed income", "bond", "bonds", "宏观", "外汇", "汇率", "利率", "债券", "固收",
    ),
    "equity-strategy": (
        "equity strategy", "equities", "equity", "stock strategy", "asset allocation",
        "valuation", "股票策略", "权益策略", "股票", "权益", "资产配置", "估值",
    ),
    "tech-ai-semis": (
        "technology", "tech", "ai", "artificial intelligence", "semis", "semiconductor",
        "semiconductors", "chip", "chips", "科技", "人工智能", "半导体", "芯片",
    ),
    "internet-media": (
        "internet", "media", "ecommerce", "e commerce", "gaming", "games",
        "互联网", "媒体", "电商", "游戏",
    ),
    "autos-ev-batteries": (
        "autos", "auto", "automotive", "automobile", "ev", "electric vehicle",
        "electric vehicles", "battery", "batteries", "汽车", "电动车", "新能源汽车", "电池",
    ),
    "energy-utilities": (
        "energy", "utilities", "utility", "oil", "crude", "natural gas", "power",
        "能源", "公用事业", "原油", "石油", "天然气", "电力",
    ),
    "metals-mining": (
        "metals", "metal", "mining", "copper", "gold", "金属", "矿业", "铜", "黄金",
    ),
    "healthcare-biotech": (
        "healthcare", "health care", "biotech", "biotechnology", "pharma",
        "pharmaceutical", "医疗", "医药", "生物科技", "制药",
    ),
    "consumer-retail": (
        "consumer", "retail", "brand", "brands", "消费", "零售", "品牌",
    ),
    "banks-financials": (
        "banks", "bank", "banking", "financials", "insurance", "broker", "brokers",
        "银行", "金融", "保险", "券商",
    ),
    "real-estate": (
        "real estate", "property", "housing", "房地产", "房产", "住房", "物业",
    ),
    "industrials-capex": (
        "industrials", "industrial", "manufacturing", "capex", "capital expenditure",
        "工业", "制造业", "资本开支",
    ),
    "policy-geopolitics": (
        "policy", "geopolitics", "geopolitical", "tariff", "tariffs",
        "政策", "地缘政治", "关税",
    ),
    "esg-climate": (
        "esg", "climate", "carbon", "sustainability", "sustainable", "decarbonization",
        "环境社会治理", "气候", "碳中和", "可持续",
    ),
}


def clean_text(value: Any, limit: int = 240) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", "", str(value or "")).strip()[:limit]


def parse_date(value: Any) -> date | None:
    text = clean_text(value, 40)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def parse_instant(value: Any) -> datetime | None:
    text = clean_text(value, 64)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def bjt_date(value: Any, fallback: Any = "") -> date | None:
    parsed = parse_instant(value)
    if parsed:
        return parsed.astimezone(BJT).date()
    return parse_date(fallback)


def date_range(start: date, end: date) -> list[date]:
    if end < start:
        raise ValueError("end date must not precede start date")
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def normalize_path(value: Any) -> str:
    text = clean_text(value, 1000)
    if not text:
        return "/"
    try:
        parsed = urlsplit(text)
        path = parsed.path or "/"
    except ValueError:
        path = text.split("?", 1)[0].split("#", 1)[0] or "/"
    if not path.startswith("/"):
        path = f"/{path}"
    return re.sub(r"/{2,}", "/", path)[:300]


def normalize_host(value: Any) -> str:
    text = clean_text(value, 500).lower().rstrip(".")
    if not text or text in {"direct", "(direct)", "invalid"}:
        return ""
    try:
        host = (urlsplit(text).hostname or "").lower().rstrip(".")
    except ValueError:
        host = ""
    if not host and re.fullmatch(r"[a-z0-9.-]+", text):
        host = text
    return host[4:] if host.startswith("www.") else host


def is_bot_event(event: dict[str, Any]) -> bool:
    hint = clean_text(event.get("bot_hint"), 40).lower()
    device = clean_text(event.get("device_type"), 40).lower()
    return bool(
        event.get("verified_bot")
        or hint in BOT_HINTS
        or device == "bot"
        or BOT_RE.search(clean_text(event.get("user_agent"), 1000))
    )


def visitor_key(event: dict[str, Any]) -> str:
    visitor = clean_text(event.get("visitor_id"), 160)
    if visitor:
        return f"visitor:{visitor}"
    ip_hash = clean_text(event.get("ip_hash"), 160)
    return f"ip:{ip_hash}" if ip_hash else ""


def event_date(event: dict[str, Any]) -> date | None:
    return bjt_date(event.get("ts"), event.get("date"))


def event_fingerprint(event: dict[str, Any]) -> str:
    event_id = clean_text(event.get("id"), 200)
    if event_id:
        return f"id:{event_id}"
    fields = (
        event.get("ts"),
        event.get("client_ts"),
        event.get("type"),
        event.get("session_id"),
        event.get("visitor_id"),
        event.get("path"),
        event.get("report_id"),
        event.get("query"),
        event.get("institution"),
        event.get("placement"),
        event.get("target"),
        event.get("action"),
        event.get("status"),
        event.get("outcome"),
        event.get("request_kind"),
        event.get("measurement_version"),
        event.get("access_state"),
    )
    return "fallback:" + "\u001f".join(clean_text(value, 240) for value in fields)


def deduplicate_events(events: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    unique: dict[str, dict[str, Any]] = {}
    duplicates = 0
    for event in events:
        if not isinstance(event, dict):
            continue
        key = event_fingerprint(event)
        if key in unique:
            duplicates += 1
            continue
        unique[key] = event
    rows = list(unique.values())
    rows.sort(key=lambda item: clean_text(item.get("ts"), 64))
    return rows, duplicates


def page_family(path: str) -> str:
    if path in {"/cn", "/cn/", "/cn/index.html"}:
        return "cn_catalog"
    if entry_language(path) not in {"default", "unknown", "cn"}:
        path = "/" + path.split("/", 2)[-1] if path.count("/") > 1 else "/"
    if path in {"/", "/index.html"}:
        return "home"
    if path in {"/reports", "/reports/"}:
        return "report_index"
    if path in {"/reports/latest", "/reports/latest/"}:
        return "latest"
    if path in {"/reports/recent", "/reports/recent/"}:
        return "recent"
    if path.startswith("/reports/topics/"):
        return "topic_hub"
    if path.startswith("/reports/institutions/"):
        return "institution_hub"
    if re.fullmatch(r"/reports/[a-z0-9_-]+\.html", path, re.IGNORECASE):
        return "public_report"
    if path == "/report.html":
        return "dynamic_report"
    if path in {"/blog", "/blog/"}:
        return "blog_index"
    if path.startswith("/blog/"):
        return "blog_article"
    if path in {"/charts", "/charts.html"}:
        return "charts"
    if path in {"/courses", "/courses.html"}:
        return "courses"
    if path.startswith("/newsfeed"):
        return "newsfeed"
    return "other"


def channel_for_session(session: "Session", site_hosts: set[str]) -> str:
    source = clean_text(session.utm_source, 120).lower()
    medium = clean_text(session.utm_medium, 120).lower()
    host = normalize_host(session.referrer_host)
    if medium in PAID:
        return "campaign"
    if medium in {"email", "newsletter"} or source in {"email", "newsletter"}:
        return "email"
    if ai_entry(source, host, site_hosts)[0]:
        return "ai_referral"
    if source:
        if source in SOCIAL_TAGS:
            return "social"
        if re.search(r"(?:google|bing|baidu|yandex|duckduckgo|naver|sogou|brave)", source):
            return "organic_search"
        if re.search(r"(?:wechat|weixin|linkedin|facebook|reddit|twitter|xiaohongshu|zhihu)", source):
            return "social"
        return "campaign"
    if not host or host in site_hosts:
        return "direct"
    if SEARCH_HOST_RE.search(host):
        return "organic_search"
    if SOCIAL_HOST_RE.search(host):
        return "social"
    return "referral"


def safe_rate(numerator: int | float | None, denominator: int | float) -> float | None:
    if numerator is None or not denominator:
        return None
    return round(float(numerator) / float(denominator), 4)


def percent_change(before: int | float, after: int | float) -> float | None:
    if not before:
        return None
    return round((float(after) - float(before)) / float(before), 4)


@dataclass
class Session:
    key: str
    visitor: str
    date: date
    landing_path: str
    referrer_host: str = ""
    utm_source: str = ""
    utm_medium: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    landing_institutions: set[str] = field(default_factory=set)
    landing_report_ids: set[str] = field(default_factory=set)
    utm_campaign: str = ""

    def event_types(self) -> Counter[str]:
        return Counter(clean_text(event.get("type"), 80).lower() for event in self.events if not is_report_loading_event(event))

    def is_engaged(self) -> bool:
        types = self.event_types()
        return (
            types.get("page_view", 0) >= 2
            or any(types.get(name, 0) for name in ENGAGEMENT_EVENT_TYPES)
            or any(
                event.get("type") == "membership_request"
                and event.get("action") in {"form_start", "form_submit", "submitted", "deduplicated"}
                for event in self.events
            )
        )

    def has(self, event_type: str) -> bool:
        return any(clean_text(event.get("type"), 80).lower() == event_type and not is_report_loading_event(event) for event in self.events)

    def is_intentionally_engaged(self) -> bool:
        """Require a controlled active action; exposure and auto-rendering do not qualify."""
        for event in self.events:
            if is_report_loading_event(event):
                continue
            event_type = clean_text(event.get("type"), 80).lower()
            action = clean_text(event.get("action"), 80).lower()
            success = clean_text(event.get("status"), 80).lower() in {"success", "ok", "completed"}
            if event_type == "search" and clean_text(event.get("query"), 240):
                return True
            if event_type in {"report_open", "download_attempt", "download_success"}:
                return True
            if event_type == "account_auth" and action in {"register", "login", "login_recovered"} and success:
                return True
            if event_type == "reward_checkin" and (action in {"click", "goal_click"} or action == "daily" and success):
                return True
            if event_type == "reward_claim" and action in {"daily", "points"} and success:
                return True
            if event_type == "report_chat_interaction" and action in INTENTIONAL_CHAT_ACTIONS:
                return True
            if event_type == "newsfeed_interaction" and action in INTENTIONAL_NEWSFEED_ACTIONS:
                return True
            if event_type == "journey_interaction" and action in JOURNEY_INTENTIONAL_ACTIONS.get(clean_text(event.get("placement"), 80).lower(), set()):
                return True
            if event_type == "membership_request" and action in {"form_start", "form_submit", "submitted", "deduplicated"}:
                return True
            if event_type == "report_request" and action in {"submitted", "deduplicated"}:
                return True
            if event_type == "course_material_request" and action in {"submitted", "deduplicated"}:
                return True
            if event_type == "report_text_view" and action in {"open", "load_more"}:
                return True
        return False

    def successful_registration(self) -> bool:
        return any(is_registration_success(event) for event in self.events)


def is_registration_success(event: dict[str, Any]) -> bool:
    return (
        clean_text(event.get("type"), 80).lower() == "account_auth"
        and clean_text(event.get("action"), 80).lower() == "register"
        and clean_text(event.get("status"), 80).lower() in {"success", "ok", "completed"}
    )


def is_report_loading_event(event: dict[str, Any]) -> bool:
    return (clean_text(event.get("type"), 80).lower() == "report_open"
            and clean_text(event.get("action"), 80).lower() in REPORT_LOADING_ACTIONS)


def session_key(event: dict[str, Any], fallback_index: int) -> str:
    session = clean_text(event.get("session_id"), 160)
    if session:
        return f"session:{session}"
    identity = visitor_key(event)
    day = event_date(event)
    landing = normalize_path(event.get("landing_path") or event.get("path"))
    started = parse_instant(event.get("session_started_at"))
    if identity and started:
        return f"fallback:{identity}:{started.isoformat()}"
    if identity and day:
        return f"fallback:{identity}:{day.isoformat()}:{landing}"
    return f"anonymous:{fallback_index}:{event_fingerprint(event)}"


def is_product_event(event: dict[str, Any]) -> bool:
    event_type = clean_text(event.get("type"), 80).lower()
    return bool(
        not is_bot_event(event)
        and event_type not in ADMIN_EVENT_TYPES
        and event_type not in SERVER_AUDIT_EVENT_TYPES
        and not event_type.startswith("admin_")
    )


def has_session_identity(event: dict[str, Any]) -> bool:
    return bool(clean_text(event.get("session_id"), 160) or visitor_key(event))


def build_sessions(
    events: Iterable[dict[str, Any]],
    start: date,
    end: date,
) -> tuple[dict[str, Session], dict[str, Any]]:
    sessions: dict[str, Session] = {}
    bot_events = 0
    admin_events = 0
    missing_identity_events = 0
    server_audit_events = 0
    for index, event in enumerate(events):
        day = event_date(event)
        if not day or not start <= day <= end:
            continue
        if is_bot_event(event):
            bot_events += 1
            continue
        event_type = clean_text(event.get("type"), 80).lower()
        if event_type in SERVER_AUDIT_EVENT_TYPES:
            server_audit_events += 1
            continue
        if event_type in ADMIN_EVENT_TYPES or event_type.startswith("admin_"):
            admin_events += 1
            continue
        identity = visitor_key(event)
        if not has_session_identity(event):
            missing_identity_events += 1
            continue
        key = session_key(event, index)
        started = bjt_date(event.get("session_started_at"), day.isoformat()) or day
        if not start <= started <= end:
            continue
        landing = normalize_path(event.get("landing_path") or event.get("path"))
        session = sessions.get(key)
        if session is None:
            session = Session(
                key=key,
                visitor=identity,
                date=started,
                landing_path=landing,
                referrer_host=clean_text(event.get("referrer_host"), 200)
                or normalize_host(event.get("referrer")),
                utm_source=clean_text(event.get("utm_source"), 160),
                utm_medium=clean_text(event.get("utm_medium"), 160),
                utm_campaign=clean_text(event.get("utm_campaign"), 180),
            )
            sessions[key] = session
        session.events.append(event)
        if event_type == "page_view" and normalize_path(event.get("path")) == session.landing_path:
            institution = clean_text(event.get("institution"), 160).lower()
            if institution:
                session.landing_institutions.add(institution)
            report_id = clean_text(event.get("report_id"), 160).lower()
            if report_id:
                session.landing_report_ids.add(report_id)
    return sessions, {
        "known_bot_events_excluded": bot_events,
        "administrative_events_excluded": admin_events,
        "non_bot_events_without_session_identity_excluded": missing_identity_events,
        "server_audit_events_excluded_from_sessions": server_audit_events,
    }


def controlled_journey_value(value: Any, allowed: set[str]) -> str:
    text = clean_text(value, 80).lower()
    return text if text in allowed else ("other" if text else "unspecified")


def registration_error_category(value: Any) -> str:
    """Map private free-text errors to a small public diagnostic vocabulary."""
    text = clean_text(value, 600).lower()
    if not text:
        return "unspecified"
    for label, pattern in (
        ("captcha", r"captcha|验证码|驗證碼"),
        ("existing_account", r"already.*(?:exist|register)|duplicate|已存在|已注册|已被使用|已被注册"),
        ("email_validation", r"email|e-mail|邮箱|郵箱"),
        ("password_validation", r"password|密码|密碼"),
        ("username_validation", r"username|用户名|用戶名"),
        ("rate_limited", r"rate.limit|too many|频繁|頻繁|429"),
        ("service_unavailable", r"503|502|504|unavailable|timeout|timed out|failed to fetch|network|超时|暂时不可用"),
    ):
        if re.search(pattern, text):
            return label
    return "other"


def public_journey_diagnostics(events: Iterable[dict[str, Any]], start: date, end: date) -> dict[str, Any]:
    """Count observed client actions separately from server audit records.

    Only literal session_id values are used, in memory, for client session
    counts. Feature-hashed visitor IDs and server IP-derived identities cannot
    safely be joined. Unknown dimension values are collapsed, never echoed.
    Counts are action occurrence rates, not an ordered or causal funnel.
    """
    grouped: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    daily: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    registration_errors: dict[str, list[dict[str, Any]]] = defaultdict(list)
    daily_registration_errors: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    feature_events: dict[str, list[dict[str, Any]]] = defaultdict(list)
    feature_errors: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    form_confirmations: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        day = event_date(event)
        event_type = clean_text(event.get("type"), 80).lower()
        if not day or not start <= day <= end or is_bot_event(event) or event_type not in JOURNEY_ACTIONS:
            continue
        status = controlled_journey_value(event.get("status"), JOURNEY_STATUSES)
        placement = controlled_journey_value(event.get("placement"), JOURNEY_PLACEMENTS)
        allowed_actions = JOURNEY_FEATURE_ACTIONS.get(placement, set()) if event_type == "journey_interaction" else JOURNEY_ACTIONS[event_type]
        action = controlled_journey_value(event.get("action"), allowed_actions)
        context = controlled_journey_value(event.get("context"), JOURNEY_CONTEXTS)
        grouped[(event_type, action, status, placement, context)].append(event)
        daily[(day.isoformat(), event_type, action)].append(event)
        if event_type == "account_auth" and action == "register" and status in {"error", "failure", "failed"}:
            category = registration_error_category(event.get("error"))
            registration_errors[category].append(event)
            daily_registration_errors[(day.isoformat(), category)].append(event)
        if event_type == "journey_interaction":
            if placement in JOURNEY_FEATURE_ACTIONS and event.get("measurement_version") == "journey-v1" and action in allowed_actions:
                feature_events[placement].append(event)
            category = controlled_journey_value(event.get("error"), JOURNEY_ERROR_CATEGORIES)
            if status in {"error", "failure", "failed", "timeout"} or status == "denied" and category in JOURNEY_ERROR_CATEGORIES:
                feature_errors[(placement, action, category)].append(event)
        if event_type == "form_confirmation" and action == "provider_result":
            kind = controlled_journey_value(event.get("request_kind"), FORM_CONFIRMATION_KINDS)
            result = controlled_journey_value(event.get("status"), FORM_CONFIRMATION_STATUSES)
            form_confirmations[(kind, result)].append(event)

    def counts(rows: list[dict[str, Any]], server: bool) -> dict[str, int | None]:
        session_ids = {clean_text(row.get("session_id"), 160) for row in rows if clean_text(row.get("session_id"), 160)}
        return {
            "events": len(rows),
            "client_sessions": None if server else len(session_ids),
            "events_without_client_session": sum(not clean_text(row.get("session_id"), 160) for row in rows),
        }

    client_rows, server_rows = [], []
    for (event_type, action, status, placement, context), rows in sorted(grouped.items()):
        server = event_type in SERVER_AUDIT_EVENT_TYPES
        item = {
            "event_type": event_type, "action": action, "status": status,
            "placement": placement, "context": context, **counts(rows, server),
        }
        numeric_metrics = {}
        for field_name in ("source_count", "chart_count", "question_length", "remaining", "current_streak", "result_count", "count", "duration_ms"):
            values = [
                float(row[field_name]) for row in rows
                if isinstance(row.get(field_name), (int, float))
                and not isinstance(row.get(field_name), bool)
                and 0 <= row[field_name] <= 1_000_000
                # Older generic numeric fields were defaulted to zero by the
                # Worker. Only the new contract can establish observations.
                and (field_name not in {"result_count", "count", "duration_ms"}
                     or event_type == "journey_interaction" and row.get("measurement_version") == "journey-v1"
                     or field_name == "duration_ms" and event_type == "report_open" and action in {"detail_load_fallback", "detail_load_ready"})
            ]
            numeric_metrics[field_name] = {
                "observed_events": len(values), "missing_events": len(rows) - len(values),
                "zero_events": sum(value == 0 for value in values),
                "positive_events": sum(value > 0 for value in values),
            }
            if field_name == "duration_ms":
                values.sort()
                numeric_metrics[field_name].update({
                    "mean": round(sum(values) / len(values), 2) if values else None,
                    "p95": values[(95 * len(values) + 99) // 100 - 1] if values else None,
                    "maximum": values[-1] if values else None,
                })
        item["numeric_metric_coverage"] = numeric_metrics
        (server_rows if server else client_rows).append(item)
    return {
        "schema": "portal-journey-diagnostics-v1",
        "client_actions": client_rows,
        "server_audit_actions": server_rows,
        "feature_measurement_coverage": [
            {
                "placement": placement, "measurement_version": "journey-v1",
                "coverage": "observed" if rows else "unavailable",
                "first_observed_date": min(event_date(row).isoformat() for row in rows) if rows else None,
                "events": len(rows) if rows else None,
                "observed_actions": sorted({controlled_journey_value(row.get("action"), JOURNEY_FEATURE_ACTIONS[placement]) for row in rows}),
            }
            for placement in sorted(JOURNEY_FEATURE_ACTIONS)
            for rows in [feature_events[placement]]
        ],
        "interaction_error_categories": [
            {"placement": placement, "action": action, "category": category, **counts(rows, False)}
            for (placement, action, category), rows in sorted(feature_errors.items())
        ],
        "form_confirmation_results": [
            {"request_kind": kind, "status": status, **counts(rows, True)}
            for (kind, status), rows in sorted(form_confirmations.items())
        ],
        "registration_error_categories": [
            {"category": category, **counts(rows, False)}
            for category, rows in sorted(registration_errors.items())
        ],
        "daily_registration_error_categories": [
            {"date": day, "category": category, **counts(rows, False)}
            for (day, category), rows in sorted(daily_registration_errors.items())
        ],
        "daily_actions": [
            {"date": day, "event_type": event_type, "action": action,
             **counts(rows, event_type in SERVER_AUDIT_EVENT_TYPES)}
            for (day, event_type, action), rows in sorted(daily.items())
        ],
        "notes": [
            "Missing exposure actions mean exposure is unmeasured, not that nobody saw the feature.",
            "Historical popular_impression records list rendering, not viewport exposure.",
            "Client session counts use explicit session_id only; server audit records never become visitor sessions.",
            "Do not sum dimension-level sessions: the same session may contain multiple actions or placements.",
            "Actions are observed occurrences, not a verified sequential funnel or unique registered-account count.",
            "Feature-hashed visitor IDs prevent reliable cross-feature visitor and retention joins; use session counts for journey analysis.",
            "Historical missing context, source_count, chart_count and current_streak cannot be reconstructed from client events.",
            "Admin account activity on ordinary product surfaces and internal QA are not excluded automatically.",
            "export_pdf_print_opened confirms a print dialog only, not a rendered PDF download.",
            "journey-v1 coverage begins with observed versioned events; absent features or actions are unmeasured, not zero conversions.",
            "Provider acceptance is an email-provider acknowledgement, not inbox delivery; form confirmations never become client sessions or registrations.",
            "Report detail loading and access-check diagnostics are excluded from report-open conversion and intentional engagement.",
            "Latency statistics use valid observed milliseconds only; historical default-zero numeric fields are not reconstructed as measurements.",
        ],
    }


def public_post_download_diagnostics(events: Iterable[dict[str, Any]], start: date, end: date) -> dict[str, Any]:
    """Observe sequences without joining feature-hashed visitors or server times.

    A missing action is unavailable, including in historical windows. Equal
    client timestamps permit a possible sequence, but never prove its order.
    """
    observations: list[dict[str, Any]] = []
    for event in events:
        day = event_date(event)
        if not day or not start <= day <= end or not is_product_event(event):
            continue
        event_type = clean_text(event.get("type"), 80).lower()
        action = clean_text(event.get("action"), 80).lower()
        placement = clean_text(event.get("placement"), 80).lower()
        kind = "download_success" if event_type == "download_success" else ""
        if placement == "post_download":
            if action in POST_DOWNLOAD_ACTIONS and event_type == ("report_open" if action == "post_download_related_open" else "account_auth"):
                kind = action
            elif event_type == "account_auth" and action == "register" and event.get("status") == "success":
                kind = "registration_success"
        if not kind:
            continue
        state = clean_text(event.get("access_state"), 80).lower()
        observations.append({
            "kind": kind, "day": day.isoformat(),
            "state": state if state in {"guest", "signed_in"} else "unknown",
            "download_access": action if kind == "download_success" and action in POST_DOWNLOAD_ACCESS_ACTIONS else "unknown",
            "session": clean_text(event.get("session_id"), 160),
            "time": parse_instant(event.get("client_ts")),
        })
    post_rows = [row for row in observations if row["kind"] != "download_success"]
    observed_post_sessions = {row["session"] for row in post_rows if row["session"]}
    # A window can straddle rollout. Older downloads without invitation
    # telemetry must not become a fabricated zero-exposure denominator.
    observations = [row for row in observations if row["kind"] != "download_success"
                    or post_rows and (not row["session"] or row["session"] in observed_post_sessions)]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    timed_sessions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in observations:
        if row["kind"] != "download_success":
            grouped[(row["kind"], row["state"])].append(row)
        if row["session"] and row["time"] is not None:
            timed_sessions[row["session"]].append(row)
    for rows in timed_sessions.values():
        rows.sort(key=lambda row: row["time"])

    def matches(row: dict[str, Any], stage: tuple[set[str], str | None], download_access: str | None = None) -> bool:
        kinds, state = stage
        return (row["kind"] in kinds and (state is None or row["state"] == state)
                and (download_access is None or row["kind"] != "download_success" or row["download_access"] == download_access))

    def sequence_sessions(stages: list[tuple[set[str], str | None]], *, allow_ties: bool, download_access: str | None = None) -> int:
        count = 0
        for rows in timed_sessions.values():
            previous = None
            for stage in stages:
                found = next((row for row in rows if matches(row, stage, download_access)
                              and (previous is None or row["time"] > previous
                                   or allow_ties and row["time"] == previous)), None)
                if found is None:
                    break
                previous = found["time"]
            else:
                count += 1
        return count

    def measure(stages: list[tuple[set[str], str | None]], download_access: str | None = None) -> dict[str, Any]:
        stage_rows = [[row for row in observations if matches(row, stage, download_access)] for stage in stages]
        coverage = "observed"
        if any(not rows for rows in stage_rows):
            coverage = "unavailable"
        elif any(not any(row["session"] and row["time"] is not None for row in rows) for rows in stage_rows):
            coverage = "insufficient_client_context"
        if coverage != "observed":
            return {"coverage": coverage, "sessions": None, "ambiguous_timestamp_sessions": None}
        ordered = sequence_sessions(stages, allow_ties=False, download_access=download_access)
        return {"coverage": coverage, "sessions": ordered,
                "ambiguous_timestamp_sessions": sequence_sessions(stages, allow_ties=True, download_access=download_access) - ordered}

    download = ({"download_success"}, None)
    viewed = ({"post_download_viewed"}, None)
    click = ({"post_download_signup_click"}, None)
    registered = ({"registration_success"}, None)
    def signup_stages(download_access: str | None = None) -> list[dict[str, Any]]:
        stages = []
        path: list[tuple[set[str], str | None]] = []
        previous_count = None
        previous_ambiguous = None
        for name, stage in (("download_success", download), ("viewed_after_download", viewed),
                            ("signup_click_after_view", click), ("registration_after_signup_click", registered)):
            path.append(stage)
            measured = measure(path, download_access)
            count = measured["sessions"]
            ambiguous = measured["ambiguous_timestamp_sessions"]
            has_ambiguous_order = bool(ambiguous or previous_ambiguous)
            stages.append({"step": name, **measured,
                           "rate_from_previous_observed_stage": safe_rate(count, previous_count) if previous_count is not None and not has_ambiguous_order else None,
                           "rate_unavailable_reason": "ambiguous_client_timestamps" if has_ambiguous_order else ("unavailable_stage_or_denominator" if count is None or not previous_count else None)})
            previous_count = count
            previous_ambiguous = ambiguous
        return stages
    state_paths = []
    for state, outcome in (("guest", "registration"), ("signed_in", "continuation"),
                           ("unknown", "registration"), ("unknown", "continuation")):
        path = [download, ({"post_download_viewed"}, state)]
        if outcome == "registration":
            path.extend([({"post_download_signup_click"}, state), registered])
        else:
            path.append((POST_DOWNLOAD_CONTINUATIONS, state))
        state_paths.append({"access_state": state, "outcome": outcome, **measure(path)})
    return {
        "schema": "portal-post-download-diagnostics-v1",
        "coverage": "unavailable" if not post_rows else ("viewport_observations" if any(row["kind"] == "post_download_viewed" for row in post_rows) else "partial_observations"),
        "first_observed_date": min((row["day"] for row in post_rows), default=None),
        "denominator_scope": "explicit_sessions_with_observed_post_download_events",
        "events_without_explicit_session": sum(not row["session"] for row in observations),
        "events_without_valid_client_time": sum(row["time"] is None for row in observations),
        "observed_actions": [
            {"action": action, "access_state": state, "events": len(rows),
             "client_sessions": len({row["session"] for row in rows if row["session"]}),
             "timestamped_client_sessions": len({row["session"] for row in rows if row["session"] and row["time"] is not None})}
            for (action, state), rows in sorted(grouped.items())
        ],
        "ordered_signup_stages": signup_stages(),
        "by_download_access": [
            {"download_access": access, "ordered_signup_stages": signup_stages(access)}
            for access in ("password_download", "account_download", "account_or_password_download", "unknown")
        ],
        "state_paths": state_paths,
        "notes": [
            "shown records rendering; only viewed records viewport exposure or a direct interaction establishing visibility.",
            "Missing actions remain unavailable/null; historical exposure and conversion cannot be reconstructed as zero.",
            "Download denominators include only explicit sessions with observed post-download events, never all historical downloads in a mixed rollout window.",
            "Sequences require explicit session_id and strictly increasing client_ts; server arrival time and visitor identity are never substitutes.",
            "Equal-time possible paths are reported separately as ambiguous_timestamp_sessions and excluded from ordered counts.",
            "Registration requires account_auth/register/success at post_download; the registered UI marker alone is not registration.",
            "Access state comes only from explicit guest/signed_in values at exposure and action; absent state remains unknown.",
            "Download access uses only the controlled download_success action; combined/unknown access stays separate and is never inferred from URLs.",
            "Counts are observed sessions, not unique accounts, causal uplift, paid members or revenue; state paths may overlap within a session.",
        ],
    }


def membership_events(session: Session, kinds: set[str] | None = None) -> list[dict[str, Any]]:
    return [
        event for event in session.events
        if clean_text(event.get("type"), 80).lower() == "membership_request"
        and clean_text(event.get("session_id"), 160)
        and (kinds is None or clean_text(event.get("request_kind"), 80).lower() in kinds)
    ]


def membership_success_sessions(sessions: Iterable[Session], kinds: set[str]) -> int | None:
    """Do not turn historically rejected/uninstrumented events into zero leads."""
    groups = [membership_events(session, kinds) for session in sessions]
    successes = sum(any(event.get("action") in MEMBERSHIP_SUCCESS_ACTIONS for event in rows) for rows in groups)
    instrumented = any(
        event.get("measurement_version") == MEMBERSHIP_MEASUREMENT_VERSION
        for rows in groups for event in rows
    )
    return successes if successes or instrumented else None


def membership_version_metrics(sessions: Iterable[Session], kinds: set[str]) -> dict[str, Any]:
    groups = [
        [event for event in membership_events(session, kinds)
         if event.get("measurement_version") == MEMBERSHIP_MEASUREMENT_VERSION]
        for session in sessions
    ]
    observed = sum(bool(events) for events in groups)
    successes = sum(any(event.get("action") in MEMBERSHIP_SUCCESS_ACTIONS for event in events) for events in groups)
    return {
        "observed_version_sessions": observed,
        "observed_version_success_sessions": successes if observed else None,
        "observed_version_success_rate": safe_rate(successes, observed),
    }


def public_membership_diagnostics(sessions: Iterable[Session]) -> dict[str, Any]:
    rows = list(sessions)
    all_events = [event for session in rows for event in membership_events(session)]
    stages = [
        "form_impression", "form_open", "form_start", "form_submit",
        "submitted", "deduplicated", "form_error", "form_abandon",
    ]

    def summarize(events: list[dict[str, Any]]) -> dict[str, Any]:
        marked = [event for event in events if event.get("measurement_version") == MEMBERSHIP_MEASUREMENT_VERSION]
        dates = sorted({day.isoformat() for event in events if (day := event_date(event))})
        marked_dates = sorted({day.isoformat() for event in marked if (day := event_date(event))})
        explicit_sessions = {event["session_id"] for event in events}
        version_sessions = {event["session_id"] for event in marked}
        version_success_sessions = {event["session_id"] for event in marked if event.get("action") in MEMBERSHIP_SUCCESS_ACTIONS}
        stage_rows = []
        for action in stages:
            observed = [event for event in events if event.get("action") == action]
            count = len({event["session_id"] for event in observed}) if observed or marked else None
            versioned_count = len({event["session_id"] for event in marked if event.get("action") == action}) if marked else None
            stage_rows.append({
                "action": action,
                "observed_events": len(observed),
                "sessions": count,
                "coverage": "observed" if observed else ("instrumented_no_event" if marked else "unavailable"),
                "observed_version_sessions": versioned_count,
                "rate_from_observed_version_sessions": safe_rate(versioned_count, len(version_sessions)),
            })
        return {
            "observed_sessions": len(explicit_sessions),
            "observed_version_sessions": len(version_sessions),
            "observed_version_success_sessions": len(version_success_sessions) if marked else None,
            "observed_version_success_rate": safe_rate(len(version_success_sessions), len(version_sessions)),
            "coverage": "versioned_observations" if marked else ("legacy_observations_only" if events else "unavailable"),
            "first_observed_date": dates[0] if dates else None,
            "last_observed_date": dates[-1] if dates else None,
            "first_versioned_observed_date": marked_dates[0] if marked_dates else None,
            "stages": stage_rows,
        }

    kinds = sorted(MEMBERSHIP_REQUEST_KINDS)
    kind_events: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in all_events:
        kind = controlled_journey_value(event.get("request_kind"), MEMBERSHIP_REQUEST_KINDS)
        kind_events[kind].append(event)
    kinds.extend(kind for kind in ("unspecified", "other") if kind_events.get(kind))
    return {
        "measurement_version": MEMBERSHIP_MEASUREMENT_VERSION,
        **summarize(all_events),
        "membership_or_access_measurement": membership_version_metrics(rows, {"membership", "access"}),
        "by_request_kind": [{"request_kind": kind, **summarize(kind_events[kind])} for kind in kinds],
        "notes": [
            "Unavailable actions have null sessions/rates, not zero conversion; historical membership_request events were not accepted by the analytics endpoint.",
            "Versioned observations establish coverage only for observed request sessions, not all traffic or the entire review window.",
            "Stage rates use only membership-v1 observed request sessions; historical/all-traffic conversion rates are unavailable.",
            "Versioned rates are occurrence rates, not an ordered conversion funnel.",
            "Membership and access applications are reported separately; support, privacy, refund and unspecified requests are not membership conversions.",
            "Submitted and deduplicated confirm an accepted request response, not payment or membership activation.",
            "Only explicit client sessions are counted; raw contact details and free-text notes are never included.",
        ],
    }


def download_error_category(event: dict[str, Any]) -> str:
    status = clean_text(event.get("status"), 80).lower()
    if status in {"401", "403", "404", "409", "429"}:
        return status
    if re.fullmatch(r"5\d\d", status):
        return "server_error"
    if status == "exception":
        return "client_exception"
    if status == "network":
        return "network_failure"
    if status == "body":
        return "body_read_failure"
    return "other" if status else "unspecified"


def public_download_diagnostics(sessions: Iterable[Session]) -> dict[str, Any]:
    rows = list(sessions)
    attempts = [session for session in rows if session.has("download_attempt")]
    error_groups: dict[str, list[Session]] = defaultdict(list)
    controlled_errors: dict[tuple[str, str], set[int]] = defaultdict(set)
    for session_index, session in enumerate(rows):
        categories = {
            download_error_category(event) for event in session.events
            if clean_text(event.get("type"), 80).lower() == "download_error"
        }
        for category in categories:
            error_groups[category].append(session)
        for event in session.events:
            if event.get("type") != "download_error":
                continue
            action = clean_text(event.get("action"), 80).lower()
            access = action if action in POST_DOWNLOAD_ACCESS_ACTIONS else "unknown"
            status = clean_text(event.get("status"), 80)
            message = clean_text(event.get("error"), 200).lower()
            reason = "other_or_unclassified"
            if status == "401":
                reason = "authentication_unspecified"
                if re.search(r"password.*incorrect|incorrect.*password|密码.*(?:错误|不正确|不匹配)", message):
                    reason = "report_password_mismatch"
                elif re.search(r"session.*(?:expired|invalid)|please.*log.?in|请.*(?:重新登录|先登录)|登录.*(?:失效|过期)", message):
                    reason = "login_required_or_expired"
            controlled_errors[(access, reason)].add(session_index)
    return {
        "attempt_sessions": len(attempts),
        "attempt_and_success_sessions": sum(session.has("download_success") for session in attempts),
        "attempt_and_error_sessions": sum(session.has("download_error") for session in attempts),
        "attempt_and_pending_sessions": sum(session.has("download_pending") for session in attempts),
        "attempt_without_observed_success_sessions": sum(not session.has("download_success") for session in attempts),
        "success_without_observed_attempt_sessions": sum(session.has("download_success") and not session.has("download_attempt") for session in rows),
        "attempt_with_observed_success_rate": safe_rate(sum(session.has("download_success") for session in attempts), len(attempts)),
        "error_categories": [{"category": category, "sessions": len(group)} for category, group in sorted(error_groups.items())],
        "error_access_and_reason": [{"download_access": access, "reason": reason, "sessions": len(group)}
                                    for (access, reason), group in sorted(controlled_errors.items())],
        "notes": [
            "Attempt/outcome intersections describe the same session, not a matched report or verified action order.",
            "Pending, error and success can coexist in a session; do not sum them as mutually exclusive outcomes.",
            "A missing success may be unobserved completion, abandonment or failure; it is not a confirmed failed download.",
            "Download success means the file was handed to the browser save flow, not verified disk persistence.",
            "HTTP 401 alone does not distinguish a report-password mismatch from an expired login; controlled reason categories require explicit evidence.",
        ],
    }


def public_session_segments(sessions: Iterable[Session], site_hosts: set[str], min_count: int) -> dict[str, Any]:
    grouped: dict[str, dict[str, list[Session]]] = {"device": defaultdict(list), "visitor_status": defaultdict(list)}
    for session in sessions:
        first = session.events[0] if session.events else {}
        device = clean_text(first.get("device_type"), 40).lower()
        device = device if device in {"desktop", "mobile", "tablet"} else "unknown"
        returning = first.get("is_returning")
        # The Worker historically coerced an absent is_returning to false.
        # A valid first-seen marker distinguishes instrumented browser state
        # from that legacy/default false value.
        first_seen = parse_instant(first.get("first_seen_at"))
        status = ("returning" if returning is True else "new") if first_seen and isinstance(returning, bool) else "unknown"
        grouped["device"][device].append(session)
        grouped["visitor_status"][status].append(session)
    result: dict[str, Any] = {}
    for dimension, groups in grouped.items():
        result[dimension] = []
        for label, rows in sorted(groups.items()):
            if len(rows) < min_count:
                continue
            metrics = session_metrics(rows, site_hosts)
            result[dimension].append({
                "segment": label, **metrics,
                "report_open_rate": safe_rate(metrics["report_open_sessions"], metrics["sessions"]),
                "download_success_rate": safe_rate(metrics["download_success_sessions"], metrics["sessions"]),
                "membership_or_access_application_rate": None,
                "membership_or_access_measurement": membership_version_metrics(rows, {"membership", "access"}),
            })
    result["notes"] = [
        "Each session uses its first observed product event; missing device, valid first_seen_at or boolean returning state stays unknown.",
        "Historical ingestion defaulted missing is_returning to false; an unverified false is not evidence of a new visitor.",
        "New/returning describes browser storage state, not verified people or account tenure.",
        "Segments below the minimum session threshold are omitted; omitted segments are not zero.",
        "All-traffic application rates are unavailable; membership_or_access_measurement uses only versioned request sessions as its denominator.",
    ]
    return result


def session_metrics(sessions: Iterable[Session], site_hosts: set[str]) -> dict[str, int | None]:
    rows = list(sessions)
    visitors = {session.visitor for session in rows if session.visitor}
    return {
        "visitors": len(visitors),
        "sessions": len(rows),
        "engaged_sessions": sum(session.is_engaged() for session in rows),
        "intentional_engaged_sessions": sum(session.is_intentionally_engaged() for session in rows),
        "organic_search_sessions": sum(channel_for_session(session, site_hosts) == "organic_search" for session in rows),
        "ai_referral_sessions": sum(channel_for_session(session, site_hosts) == "ai_referral" for session in rows),
        "report_open_sessions": sum(session.has("report_open") for session in rows),
        "download_attempt_sessions": sum(session.has("download_attempt") for session in rows),
        "download_success_sessions": sum(session.has("download_success") for session in rows),
        "download_error_sessions": sum(session.has("download_error") for session in rows),
        "download_pending_sessions": sum(session.has("download_pending") for session in rows),
        "membership_application_sessions": membership_success_sessions(rows, {"membership"}),
        "access_application_sessions": membership_success_sessions(rows, {"access"}),
        "membership_or_access_application_sessions": membership_success_sessions(rows, {"membership", "access"}),
        "report_request_sessions": sum(session.has("report_request") for session in rows),
        "registration_sessions": sum(session.successful_registration() for session in rows),
    }


def public_channel_rows(sessions: Iterable[Session], site_hosts: set[str]) -> list[dict[str, Any]]:
    grouped: dict[str, list[Session]] = defaultdict(list)
    for session in sessions:
        grouped[channel_for_session(session, site_hosts)].append(session)
    result = []
    total = sum(len(rows) for rows in grouped.values())
    for channel, rows in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0])):
        metrics = session_metrics(rows, site_hosts)
        result.append({
            "channel": channel,
            **metrics,
            "session_share": safe_rate(metrics["sessions"], total),
            "engagement_rate": safe_rate(metrics["engaged_sessions"], metrics["sessions"]),
            "intentional_engagement_rate": safe_rate(metrics["intentional_engaged_sessions"], metrics["sessions"]),
            "download_success_rate": safe_rate(metrics["download_success_sessions"], metrics["sessions"]),
        })
    return result


def reading_list_sessions(sessions: Iterable[Session], site_hosts: set[str], min_count: int) -> list[dict[str, Any]]:
    """Count controlled clicks on the two list pages, not clicks anywhere in a session."""
    paths = {
        "/reports/latest/": ("latest_report_open", "latest_archive_open"),
        "/reports/recent/": ("recent_guide_open",),
    }
    groups = {path: [] for path in paths}
    for session in sessions:
        path = session.landing_path
        if path not in paths or not session.key.startswith("session:"):
            continue
        viewed = False
        actions = set()
        for event in session.events:
            if normalize_path(event.get("path")) != path:
                continue
            if event.get("type") == "page_view":
                viewed = True
            action = event.get("action")
            if event.get("type") != "report_open" or action not in paths[path]:
                continue
            recent = action == "recent_guide_open"
            pattern = r"hot:[a-f0-9]{16}" if recent else r"[a-f0-9]{24}"
            if (event.get("source") == ("hot" if recent else "catalog")
                    and re.fullmatch(pattern, str(event.get("report_id") or ""))):
                actions.add(action)
        if viewed:
            groups[path].append((session, actions))
    output = []
    for path, rows in groups.items():
        if len(rows) < max(min_count, 2):
            continue
        # Missing instrumentation in older windows cannot prove a zero.
        observed = {key: sum(key in actions for _, actions in rows) or None for key in paths[path]}
        output.append({
            "path": path, "landing_sessions": len(rows),
            "organic_search_sessions": sum(channel_for_session(s, site_hosts) == "organic_search" for s, _ in rows),
            "ai_referral_sessions": sum(channel_for_session(s, site_hosts) == "ai_referral" for s, _ in rows),
            "primary_click_sessions": observed[paths[path][0]],
            "archive_click_sessions": observed.get("latest_archive_open"),
            "both_click_sessions": (sum(len(a) == 2 for _, a in rows)
                                    if len(observed) == 2 and all(observed.values()) else None),
            "download_success_sessions": sum(s.has("download_success") for s, _ in rows),
            "registration_sessions": sum(s.successful_registration() for s, _ in rows),
        })
    return output


def discovery_decisions(events: list[dict[str, Any]], landing: str) -> dict[str, bool]:
    """Only explicit sessions. A request receipt is not a subscription.

    Ordered paths use distinct client times. Never reconstruct an order from
    network arrival, visitor keys or timestamps on different sessions.
    """
    active = [e for e in events if clean_text(e.get("session_id"), 160)]
    if len({clean_text(e.get("session_id"), 160) for e in active}) > 1:
        raise ValueError("Mixed explicit sessions")
    stamps: dict[str, list[datetime]] = defaultdict(list)
    seen: set[str] = set()
    for event in active:
        event_type = event.get("type")
        action = event.get("action")
        status = event.get("status")
        step = ""
        if event_type == "membership_request" and event.get("measurement_version") == MEMBERSHIP_MEASUREMENT_VERSION:
            kind = event.get("request_kind")
            if kind in ("access", "membership"):
                seen.add(kind + "_measured")
                accepted = action in MEMBERSHIP_SUCCESS_ACTIONS and status == "success"
                if accepted:
                    seen.add(kind + "_accepted")
                if (kind == "membership" and event.get("placement") == "report_landing"
                        and re.fullmatch(r"/(?:[a-z]{2,3}(?:-[a-zA-Z]{2,4})?/)?reports/[a-f0-9]{16,64}\.html", landing)
                        and normalize_path(event.get("path")) == landing):
                    seen.add("inline_measured")
                    if action in ("cta_impression", "cta_click", "form_start"):
                        seen.add("inline_" + action)
                    if accepted:
                        seen.add("inline_accepted")
        if event_type == "report_open" and action == "detail_load_ready" and status == "success":
            step = "ready"
        elif event_type == "account_auth" and action == "form_start" and status == "register":
            step = "start"
        elif is_registration_success(event):
            step = "registered"
        elif event_type == "download_success":
            step = "download"
        if step:
            seen.add(step)
            instant = parse_instant(event.get("client_ts"))
            if instant is not None:
                stamps[step].append(instant)

    def ordered(*steps: str) -> bool:
        prior = None
        for step in steps:
            prior = min((stamp for stamp in stamps.get(step, ()) if prior is None or stamp > prior), default=None)
            if prior is None:
                return False
        return True

    return {
        **{key: key in seen for key in (
            "membership_measured", "membership_accepted", "access_measured", "access_accepted",
            "inline_measured", "inline_cta_impression", "inline_cta_click", "inline_form_start", "inline_accepted",
        )},
        "explicit_session": bool(active),
        "membership_without_registration": "membership_accepted" in seen and "registered" not in seen,
        "inline_without_registration": "inline_accepted" in seen and "registered" not in seen,
        "registration_or_membership": bool({"registered", "membership_accepted"} & seen),
        "ready_before_start": ordered("ready", "start"),
        "ready_before_registration": ordered("ready", "registered"),
        "ready_start_registration": ordered("ready", "start", "registered"),
        "registration_before_download": ordered("registered", "download"),
        "download_before_registration": ordered("download", "registered"),
    }


def comparison_reading(events: list[dict[str, Any]], landing: str) -> tuple[str, dict[str, bool]] | None:
    """Count a document view only after a matching outbound click in the same explicit session."""
    entries = [e for e in events if e.get("type") == "page_view" and e.get("page") == "research_comparison"
               and normalize_path(e.get("path")) == landing and clean_text(e.get("session_id"), 160)]
    codes = {clean_text(e.get("source"), 80) for e in entries}
    if len(codes) != 1:
        return None
    label = codes.pop()
    if not re.fullmatch(r"reading_[0-9]{2}_(?:zh|hant|en)", label):
        return None
    sid = entries[0]["session_id"]
    actions = set()
    clicks: dict[str, list[datetime]] = defaultdict(list)
    views: dict[str, list[datetime]] = defaultdict(list)
    for e in events:
        if e.get("session_id") != sid:
            continue
        stamp = parse_instant(e.get("client_ts"))
        path = normalize_path(e.get("path"))
        if e.get("type") == "report_text_view" and e.get("page") == "research_comparison" and path == landing:
            action = clean_text(e.get("action"), 80)
            if action in {"compare_record", "compare_calculate", "compare_source", "compare_article", "compare_draft"}:
                actions.add(action)
            rid = clean_text(e.get("report_id"), 80)
            if action == "compare_record" and re.fullmatch(r"[a-f0-9]{24}", rid) and stamp:
                clicks[rid].append(stamp)
        elif e.get("type") == "page_view" and stamp:
            match = re.fullmatch(r"/reports/([a-f0-9]{24})\.html", path)
            if match:
                views[match[1]].append(stamp)
    return label, {
        **{key: key in actions for key in ("compare_record", "compare_calculate", "compare_source",
                                          "compare_article", "compare_draft")},
        "compare_record_view": any(min(clicks[k]) < max(views[k]) for k in clicks.keys() & views.keys()),
    }


def catalog_first_days(path: Path | None) -> dict[str, date]:
    """Use declared local admission dates from the public projection, never mtime."""
    if not path:
        return {}
    from portal_report_visibility import retired_report_ids, retirement_floor
    catalog = json.loads(path.read_bytes())
    if isinstance(catalog, list):
        catalog = {"items": catalog}
    if not isinstance(catalog.get("items"), list) or catalog.get("item_count", len(catalog["items"])) != len(catalog["items"]):
        raise ValueError("Incomplete public projection")
    blocked = retired_report_ids(catalog) | retirement_floor()
    seen, result = set(), {}
    for item in catalog["items"]:
        key = clean_text(item.get("id"), 160)
        if not re.fullmatch(r"[0-9a-f]{24}", key) or key in blocked:
            continue
        if key in seen:
            result.pop(key, None)
            continue
        seen.add(key)
        day = parse_date(str(item.get("first_seen_at_bjt") or "")[:10])
        if day:
            result[key] = day
    return result


def intake_results(sessions, site_hosts, start, end, first_days, min_count, *, closed_week=False):
    """Separate exposure of the full intake, landing age and ordered outcomes.

    A row is never a unique visitor or payment. No record identifiers leave
    this function. The denominator includes records with zero observed visits.
    """
    if not first_days:
        return []
    days = (end - start).days + 1
    # A scheduled 14-day extraction contains seven fully matured intake
    # dates for each horizon. Splitting it in half would leave just one
    # eligible start date per weekly 7-day measure.
    if closed_week and days != 14:
        return []
    span = days // 2 if not closed_week and days % 14 == 0 else days
    ranges = [(start + timedelta(days=i), start + timedelta(days=i + span - 1))
              for i in range(0, days, span)]
    result = []
    for first, last in ranges:
        counts = defaultdict(Counter)
        touched = defaultdict(Counter)
        by_record = defaultdict(lambda: defaultdict(Counter))
        converted = defaultdict(set)
        received = {rid: d for rid, d in first_days.items() if first <= d <= last}
        # A cohort includes a fixed number of local calendar dates. The last
        # incomplete intakes stay visible but are never counted as failures.
        closed = {length: last - timedelta(days=length-1) for length in (2, 7) if span >= length}
        begins = {length: stop - timedelta(days=6) if closed_week else first
                  for length, stop in closed.items()}
        windows = {length: {rid for rid, d in received.items() if begins[length] <= d <= stop}
                   for length, stop in closed.items()}
        for session in sessions:
            if not first <= session.date <= last:
                continue
            match = re.fullmatch(r"/reports/([a-f0-9]{24})\.html", session.landing_path)
            if not match:
                continue
            channel = channel_for_session(session, site_hosts)
            if channel not in {"ai_referral", "organic_search"}:
                continue
            sources = ["combined", channel]
            if channel == "ai_referral":
                provider, proof = ai_entry(session.utm_source, normalize_host(session.referrer_host), site_hosts)
                if provider in AI_DOMAINS and proof in {"tag_only", "tag_self", "both", "referrer"}:
                    # Subsets of the original channel, never separate acquisitions.
                    evidence = "external" if proof in {"both", "referrer"} else "tagged"
                    sources.extend([f"provider/{provider}/all", f"provider/{provider}/{evidence}"])
            rid = match[1]
            admitted = first_days.get(rid)
            age = (session.date-admitted).days if admitted else -1
            band = ("unverified" if age < 0 else "d0_1" if age <= 1 else "d2_6" if age <= 6
                    else "d7_13" if age <= 13 else "d14_27" if age <= 27 else "d28_plus")
            events = [e for e in session.events if (d := event_date(e)) and first <= d <= last]
            if not events:
                continue
            groups = [("landing", "all", events), ("age", band, events)]
            for length, eligible in windows.items():
                if rid in eligible and 0 <= age < length:
                    stop = admitted + timedelta(days=length)
                    groups.append(("cohort", str(length), [e for e in events if admitted <= event_date(e) < stop]))
                    if length == 7 and age < 2:
                        # The latest complete two-day cohort starts on different dates.
                        # Clip this week's own early events, including midnight crossings.
                        early_stop = admitted + timedelta(days=2)
                        groups.append(("week_start", "2", [e for e in events if admitted <= event_date(e) < early_stop]))
            for scope, bucket, items in groups:
                if not items:
                    continue
                registered = any(is_registration_success(e) for e in items)
                decisions = discovery_decisions(items, session.landing_path)
                same = [e for e in items if clean_text(e.get("report_id"), 160) == rid]
                ready = [e for e in same if e.get("type") == "report_open"
                         and e.get("action") == "detail_load_ready" and e.get("status") == "success"]
                # Registration is account-level. Require the same session and
                # an earlier ready event on the particular landing document.
                completed = any(a < b for r in ready
                                if clean_text(r.get("session_id"), 160) and (a := parse_instant(r.get("client_ts")))
                                for e in items if e.get("session_id") == r.get("session_id")
                                and is_registration_success(e) and (b := parse_instant(e.get("client_ts"))))
                # The inline form intentionally strips document IDs. Credit
                # an explicit receipt on the exact original page; never infer
                # that a request for general membership grants document access.
                origin_requests = [
                    e for e in items if e.get("type") == "membership_request"
                    and (clean_text(e.get("report_id"), 160) in ("", rid)
                         and normalize_path(e.get("path")) == session.landing_path
                         if e.get("placement") == "report_landing"
                         else clean_text(e.get("report_id"), 160) == rid)]
                same_request = discovery_decisions(origin_requests, session.landing_path)["membership_accepted"]
                measures = dict(sessions=1, explicit_session=decisions["explicit_session"],
                                start_same_record=any(e.get("type") == "report_open"
                                                      and e.get("action") == "detail_load_start" for e in same),
                                ready_same_record=bool(ready), ready_then_registration=completed,
                                registered=registered, membership_accepted=decisions["membership_accepted"],
                                membership_same_record=same_request,
                                registration_or_membership=decisions["registration_or_membership"])
                for source in sources:
                    key = (scope, bucket, source)
                    counts[key].update(measures)
                    touched[key][rid] += 1
                    by_record[key][rid].update(measures)
                    if decisions["registration_or_membership"]:
                        converted[key].add(rid)
        def aggregate(key):
            counter = counts[key]
            top, size = touched[key].most_common(1)[0]
            remainder = {}
            if (list(touched[key].values()).count(size) == 1 and size >= max(2, min_count)
                    and counter["sessions"] - size >= max(2, min_count)):
                remainder = {k: counter[k] - by_record[key][top][k] for k in counter}
            return dict(records_reached=len(touched[key]), largest_record_sessions=size,
                        records_with_outcome=len(converted[key]), excluding_largest=remainder, **counter)

        rows, provider_rows = [], []
        floor = max(2, min_count)
        for key, counter in sorted(counts.items()):
            scope, bucket, channel = key
            if scope == "week_start" or counter["sessions"] < floor:
                continue
            row = dict(scope=scope, bucket=bucket, **aggregate(key))
            if channel.startswith("provider/"):
                _, name, evidence = channel.split("/")
                if evidence != "all":
                    other = "external" if evidence == "tagged" else "tagged"
                    sibling = counts.get((scope, bucket, f"provider/{name}/{other}"))
                    if sibling and sibling["sessions"] < floor:
                        continue
                row.update(provider=name, evidence=evidence)
            else:
                row["channel"] = channel
            if (scope, bucket) == ("cohort", "7"):
                early = ("week_start", "2", channel)
                n = counts.get(early, {}).get("sessions", 0)
                later = counter["sessions"] - n
                if n >= floor and (later == 0 or later >= floor):
                    row["first_two_days"] = aggregate(early)
            (provider_rows if "provider" in row else rows).append(row)
        result.append(dict(start=first.isoformat(), end=last.isoformat(), first_seen=len(received),
                           observation_dates={str(k):[begins[k].isoformat(), closed[k].isoformat()] for k in windows},
                           complete_intakes={str(days):len(v) for days, v in windows.items()}, rows=rows,
                           provider_rows=provider_rows))
    return result


def edition_steps(events, landing, record):
    """Match one record inside an explicit session. A resubmission is not a new application."""
    active = [e for e in events if e.get("session_id")]
    decisions = discovery_decisions(active, landing)
    detail = [e for e in active if e.get("type") == "report_open" and e.get("report_id") == record]
    ready = [e for e in detail if e.get("action") == "detail_load_ready" and e.get("status") == "success"]
    signup = [e for e in active if is_registration_success(e)]
    def times(rows):
        return [t for e in rows if (t := parse_instant(e.get("client_ts")))]
    opened, registered = times(ready), times(signup)
    applications = [e for e in active if e.get("type") == "membership_request"
                    and e.get("measurement_version") == MEMBERSHIP_MEASUREMENT_VERSION
                    and e.get("request_kind") == "membership"
                    and e.get("action") == "submitted" and e.get("status") == "success"]
    inline = any(e.get("placement") == "report_landing" and normalize_path(e.get("path")) == landing
                 and e.get("report_id") in ("", None, record) for e in applications)
    return dict(
        sessions=1, requested_same_record=any(e.get("action") == "detail_load_start" for e in detail),
        ready_same_record=bool(ready), ready_then_registration=bool(opened and registered and min(opened) < max(registered)),
        registered=bool(signup), new_application=bool(applications), new_application_only=bool(applications and not signup),
        inline_new=inline, registered_or_applied=bool(signup or applications),
        inline_accepted=decisions["inline_accepted"], inline_seen=decisions["inline_cta_impression"],
        inline_click=decisions["inline_cta_click"], inline_started=decisions["inline_form_start"],
        other_detail_only=not ready and any(e.get("type") == "report_open" and e.get("action") == "detail_load_ready"
                                           and e.get("status") == "success" and e.get("report_id") for e in active),
        action_without_detail=not ready and (decisions["inline_cta_click"] or decisions["inline_form_start"]),
        download_after_registration=decisions["registration_before_download"])


def report_decisions(sessions, site_hosts, start, end, first_days, min_count):
    """Compare the same editions, excluding the same overall peak in both windows.

    Match weights are the smaller of the two visit counts for each common
    record. No record key, date of first visit or individual trail leaves here.
    """
    days = (end - start).days + 1
    span = days // 2 if days % 14 == 0 else days
    periods = [(start + timedelta(days=i), start + timedelta(days=i + span - 1)) for i in range(0, days, span)]
    rows = [[] for _ in periods]
    totals = Counter()
    for session in sessions:
        match = re.fullmatch(r"/reports/([a-f0-9]{24})\.html", session.landing_path)
        if not match or not start <= session.date <= end:
            continue
        channel = channel_for_session(session, site_hosts)
        if channel not in ("organic_search", "ai_referral"):
            continue
        index = (session.date - start).days // span
        since, through = periods[index]
        events = [e for e in session.events if (day := event_date(e)) and since <= day <= through]
        if not events:
            continue
        rid = match[1]
        steps = edition_steps(events, session.landing_path, rid)
        provider, proof = ai_entry(session.utm_source.strip().lower(), normalize_host(session.referrer_host), site_hosts)
        named = channel == "ai_referral" and provider == "chatgpt"
        labels = ["search" if channel == "organic_search" else "other_ai"]
        if named:
            totals[rid] += 1
            landing = [e for e in events if e.get("type") == "page_view"
                       and normalize_path(e.get("path")) == session.landing_path]
            flags = {e.get("is_returning") for e in landing if isinstance(e.get("is_returning"),bool)
                     and parse_instant(e.get("first_seen_at"))}
            audience = "first" if flags == {False} else "returning" if flags == {True} else "unknown_visit"
            device = controlled_journey_value(events[0].get("device_type"), {"mobile","tablet","desktop"})
            admitted = (first_days or {}).get(rid)
            age = (session.date - admitted).days if admitted else -1
            labels = ["all", audience, device, "evidenced" if proof in {"both","referrer"} else "tagged_only",
                      "unknown_age" if age < 0 else "first_week" if age < 7 else "older"]
            if audience == "first" and device in {"desktop","mobile"}:
                labels.append("first_" + device)
            steps["no_observed_next"] = not observed_report_followup(events, session.landing_path)
        rows[index].append((session.date.isoformat(), rid, steps, labels, named))
    ranking = totals.most_common(2)
    peak = ranking[0][0] if ranking and (len(ranking) == 1 or ranking[0][1] > ranking[1][1]) else None
    threshold = max(5, min_count)
    output, by_record = [], []
    for (since, through), window in zip(periods, rows):
        groups, records = defaultdict(Counter), defaultdict(set)
        per_id = defaultdict(Counter)
        for day, rid, measures, labels, named in window:
            if named:
                per_id[rid].update(measures)
                labels.append("day/" + day)
                if peak and rid != peak:
                    labels.extend(["outside_peak", "rest/" + day])
                    if "first" in labels:
                        labels.append("first_outside_peak")
            for label in labels:
                groups[label].update(measures)
                records[label].add(rid)
        def visible(kind):
            return {k[len(kind):]: dict(records=len(records[k]), **v) for k,v in sorted(groups.items())
                    if v["sessions"] >= threshold and (k.startswith(kind) if kind else "/" not in k)}
        output.append(dict(start=since.isoformat(), end=through.isoformat(), segments=visible(""),
                           days=visible("day/"), days_outside_peak=visible("rest/")))
        by_record.append(per_id)
    if len(output) == 2:
        common = set(by_record[0]) & set(by_record[1])
        for label in ("matched", "matched_outside_peak"):
            if label == "matched_outside_peak" and not peak:
                continue
            keys = common if label == "matched" else common - {peak}
            weights = {key:min(side[key]["sessions"] for side in by_record) for key in sorted(keys)}
            denominator = sum(weights.values())
            if denominator < threshold or len(keys) < 2:
                continue
            for side, table in zip(by_record, output):
                pooled = Counter()
                for key in keys:
                    pooled.update(side[key])
                expected = sum(n * side[k]["ready_same_record"] / side[k]["sessions"] for k,n in weights.items())
                table["segments"][label] = dict(pooled, records=len(keys), paired_weight=denominator,
                                                 paired_rate=safe_rate(expected,denominator))
    return output


def observed_report_followup(events, landing):
    """Observed follow-up only. Passive impressions and dwell are not inferred actions."""
    return any((e.get("type") == "page_view" and normalize_path(e.get("path")) not in ("", landing))
               or e.get("type") in {"account_auth", "search", "download_attempt", "download_success", "report_open"}
               or (e.get("type") == "membership_request" and e.get("action") in
                   {"form_open","cta_click","form_start","form_submit","submitted","deduplicated"})
               or (e.get("type") == "journey_interaction" and str(e.get("action", "")).endswith("_click"))
               for e in events)


def reader_entry_results(sessions, site_hosts, start, end, min_count, *, choice=False):
    """First eligible organic landing per pseudonymous visitor within the range.

    Count both placements at render, not only successful clicks. Identity
    and report keys are used in memory only. Never join account records.
    """
    first, mixed = {}, set()
    placement = "report_choice" if choice else "report_entry"
    arms = ("current", "choice") if choice else ("standard", "shortcut")
    for session in sessions:
        match = re.fullmatch(r"/reports/([a-f0-9]{24})\.html", session.landing_path)
        if (not match or not start <= session.date <= end
                or channel_for_session(session, site_hosts) not in {"ai_referral", "organic_search"}):
            continue
        for event in session.events:
            if (event.get("type") != "journey_interaction" or event.get("measurement_version") != "journey-v1"
                    or event.get("placement") != placement or event.get("status") != "guest"
                    or (choice and event.get("is_returning") is not False)
                    or event.get("action") not in (arms[0] + "_render", arms[1] + "_render")
                    or not event.get("session_id") or normalize_path(event.get("path")) != session.landing_path
                    or not (day := event_date(event)) or not start <= day <= end):
                continue
            visitor = clean_text(event.get("visitor_id"), 96).lower()
            stamp = parse_instant(event.get("client_ts"))
            if not stamp or not re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", visitor):
                continue
            arm = arms[1] if int(visitor[-1],16) < (12 if choice else 8) else arms[0]
            if event["action"] != arm + "_render":
                mixed.add(visitor)
            elif visitor not in first or stamp < first[visitor][0]:
                first[visitor] = stamp, arm, session, event["session_id"], match[1]
    totals = defaultdict(Counter)
    for visitor, (stamp, arm, session, sid, rid) in first.items():
        if visitor in mixed:
            continue
        later = [e for e in session.events if e.get("session_id") == sid
                 and clean_text(e.get("visitor_id"), 96).lower() == visitor
                 and (day := event_date(e)) and start <= day <= end
                 and (when := parse_instant(e.get("client_ts"))) and stamp < when]
        clicks = {e.get("action") for e in later if e.get("type") == "journey_interaction"
                  and e.get("placement") == placement and e.get("status") == "guest"
                  and e.get("measurement_version") == "journey-v1"
                  and normalize_path(e.get("path")) == session.landing_path}
        if choice:
            observations = edition_steps(later, session.landing_path, rid)
            observations.pop("sessions")
            observations.update(rendered=1, detail_click="original_click" in clicks or (arm=="choice" and "choice_click" in clicks),
                                original_visible="original_visible" in clicks,
                                choice_visible=arm=="choice" and "choice_visible" in clicks)
            totals["discovery",arm].update(observations)
            source, _ = ai_entry(session.utm_source.strip().lower(),normalize_host(session.referrer_host),site_hosts)
            if source == "chatgpt" and channel_for_session(session,site_hosts) == "ai_referral":
                totals["chatgpt",arm].update(observations)
            continue
        ready = [parse_instant(e.get("client_ts")) for e in later if e.get("type") == "report_open"
                 and e.get("action") == "detail_load_ready" and e.get("status") == "success" and e.get("report_id") == rid]
        registration = [parse_instant(e.get("client_ts")) for e in later if is_registration_success(e)]
        actions = discovery_decisions(later, session.landing_path)
        totals[arm].update(dict(
            rendered=1, detail_click=bool(clicks & {"standard_click", "shortcut_click"}),
            shortcut_click="shortcut_click" in clicks, ready_same_record=bool(ready),
            ready_then_registration=bool(ready and registration and min(ready) < max(registration)),
            registered=bool(registration), inline_accepted=actions["inline_accepted"],
            registration_or_membership=actions["registration_or_membership"]))
    if choice:
        return [dict(scope=scope,arm=arm,**totals[scope,arm]) for scope in ("discovery","chatgpt")
                for arm in arms if totals[scope,arm]["rendered"] >= max(2,min_count)]
    return [dict(arm=arm, **totals[arm]) for arm in arms
            if totals[arm]["rendered"] >= max(2, min_count)]


def navigation_signals(events):
    """Deduplicate each entry phase even when a second jump carries different evidence."""
    by_signal = {}
    for e in events:
        if e.get("type") != "page_view" or not e.get("session_id"):
            continue
        marker = clean_text(e.get("target"), 120).split("/")
        if len(marker) != 4 or marker[0] != "entry-v1":
            continue
        _, phase, provider, proof = marker
        if (phase not in {"first", "return"} or provider not in {*AI_DOMAINS, "conflict"}
                or proof not in {"referrer", "tag_only", "tag_self", "both", "conflict"}
                or (provider == "conflict") != (proof == "conflict")):
            continue
        stamp = parse_instant(e.get("client_ts"))
        if stamp:
            for key in (("navigation", "/".join(marker[1:])), ("navigation_phase", phase + "/" + provider)):
                by_signal[key] = min(stamp, by_signal.get(key, stamp))
    for (dimension, label), stamp in by_signal.items():
        after = [e for e in events if e.get("session_id") and
                 (ts := parse_instant(e.get("client_ts"))) and ts > stamp]
        yield dimension, label, {
            "sessions": 1,
            "later_detail_ready": any(e.get("type") == "report_open" and
                                      e.get("action") == "detail_load_ready" and
                                      e.get("status") == "success" for e in after),
            "later_registration": any(is_registration_success(e) for e in after),
            "later_download": any(e.get("type") == "download_success" for e in after),
        }


def discovery_outcomes(
    sessions: Iterable[Session], site_hosts: set[str], start: date, end: date, min_count: int,
) -> list[dict[str, Any]]:
    """Cross-tabulate session occurrences. Never join an account, a query or two different sessions."""
    days = (end - start).days + 1
    # Compare whole weeks with the same weekday mix. Clip activity at the
    # boundary just as two independent reports would, including midnight.
    span = days // 2 if days % 14 == 0 else days
    cuts = [(start + timedelta(days=i), start + timedelta(days=i + span - 1))
            for i in range(0, days, span)]
    counts = [defaultdict(Counter) for _ in cuts]
    for session in sessions:
        channel = channel_for_session(session, site_hosts)
        path = session.landing_path
        locale = entry_language(path)
        localized = locale not in {"default", "unknown"}
        discovery = channel in {"ai_referral", "organic_search"}
        social = channel == "social" and session.utm_campaign.lower() == "buffer" and session.utm_medium.lower() == "social"
        if not start <= session.date <= end:
            continue
        period = (session.date - start).days // span
        first, last = cuts[period]
        events = [e for e in session.events if (day := event_date(e)) and first <= day <= last]
        if not events:
            continue
        for dimension, label, outcomes in navigation_signals(events):
            counts[period][("observed_entry", dimension, label)].update(outcomes)
        if not (discovery or localized or social):
            continue
        # Keep the session's original channel independent from a subsequent navigation.
        host = normalize_host(session.referrer_host)
        tag = session.utm_source.strip().lower()
        provider, proof = ai_entry(tag, host, site_hosts)
        if social:
            provider = tag if tag in SOCIAL_TAGS else "other"
        elif channel != "ai_referral":
            provider = "tagged" if tag else next(
                (name for name in ("bing", "google", "baidu", "yandex", "sogou")
                 if f".{name}." in f".{host}"), "other")
        device = controlled_journey_value(events[0].get("device_type"), {"mobile", "tablet", "desktop"})
        family = page_family(path)
        groups = []
        if social:
            channel = "buffer_social"
        if discovery or social:
            groups += [(channel, "total", "all"), (channel, "family", family),
                       (channel, "provider_family", provider + "/" + family),
                       (channel, "provider_language", provider + "/" + locale),
                       (channel, "provider_day", provider + "/" + session.date.isoformat()),
                       (channel, "provider", provider), (channel, "device", device),
                       (channel, "day", session.date.isoformat())]
            if channel == "ai_referral":
                groups.append((channel, "provider_signal", provider + "/" + proof))
                groups.append((channel, "provider_signal_family", provider + "/" + proof + "/" + family))
                # Count the denominator directly. Suppressed evidence rows cannot be added back.
                # A generic or disputed AI tag is still a tagged link, but never a named tag.
                if tag:
                    groups.append((channel, "tagged_ai", "all"))
                    if provider in AI_DOMAINS and proof in {"both", "tag_only", "tag_self"}:
                        groups.append((channel, "tagged_ai", provider))
            if family in {"home", "public_report", "cn_catalog", "blog_article"}:
                groups.append((channel, "family_day", family + "/" + session.date.isoformat()))
            if re.fullmatch(r"/reports/[0-9a-f]{24}\.html", path):
                groups.append((channel, "public_document", path))
                if channel == "ai_referral" and provider in AI_DOMAINS:
                    groups.append((channel, "provider_document", provider + path))
        if localized:
            groups.append((channel if discovery else "other", "language", locale))
        actions = {(clean_text(e.get("type"), 80).lower(), clean_text(e.get("action"), 80).lower(),
                    clean_text(e.get("status"), 80).lower()) for e in events}
        registrations = [e for e in events if is_registration_success(e)]
        submitted = ("account_auth", "form_submit", "register") in actions
        started = ("account_auth", "form_start", "register") in actions
        ready = ("report_open", "detail_load_ready", "success") in actions
        downloaded = any(kind == "download_success" for kind, _, _ in actions)
        measurements = {
            "sessions": 1,
            "detail_page": any(e.get("type") == "page_view" and normalize_path(e.get("path")) == "/report.html" for e in events),
            "detail_load": any(kind == "report_open" and act == "detail_load_start" for kind, act, _ in actions),
            "detail_ready": ready,
            "registration_start": started,
            "registration_submit": submitted,
            "registration_error": ("account_auth", "register", "error") in actions,
            "registration_sessions": bool(registrations),
            "registration_from_detail": any(e.get("placement") == "report_detail" for e in registrations),
            "ready_with_registration": ready and bool(registrations),
            "start_with_registration": started and bool(registrations),
            "submit_with_registration": submitted and bool(registrations),
            "download_success": downloaded,
            "download_with_registration": downloaded and bool(registrations),
            "login_success": ("account_auth", "login", "success") in actions,
            **discovery_decisions(events, path),
        }
        for key in groups:
            counts[period][key].update(measurements)
        if discovery and (reading := comparison_reading(events, path)):
            code, extra = reading
            counts[period][(channel, "comparison", code)].update({**measurements, **extra})
    output = []
    for (first, last), bins in zip(cuts, counts):
        visible = []
        for (channel, dimension, label), measures in sorted(bins.items()):
            threshold = max(5 if dimension in {"public_document", "provider_document", "provider_family",
                                               "provider_signal_family", "family_day"} else 2, min_count)
            if measures["sessions"] >= threshold:
                visible.append({"channel": channel, "dimension": dimension, "label": label, **measures})
        output.append({"start": first.isoformat(), "end": last.isoformat(), "rows": visible})
    return output


def public_landing_family_rows(sessions: Iterable[Session], site_hosts: set[str]) -> list[dict[str, Any]]:
    grouped: dict[str, list[Session]] = defaultdict(list)
    for session in sessions:
        grouped[page_family(session.landing_path)].append(session)
    return [
        {"family": family, **session_metrics(rows, site_hosts)}
        for family, rows in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0]))
    ]


def public_landing_rows(
    sessions: Iterable[Session],
    site_hosts: set[str],
    min_count: int,
    limit: int = 30,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[Session]] = defaultdict(list)
    for session in sessions:
        grouped[session.landing_path].append(session)
    rows = []
    for path, path_sessions in grouped.items():
        if len(path_sessions) < min_count:
            continue
        channels = Counter(channel_for_session(session, site_hosts) for session in path_sessions)
        metrics = session_metrics(path_sessions, site_hosts)
        rows.append({
            "path": path,
            "family": page_family(path),
            **metrics,
            "channels": [
                {"channel": channel, "sessions": count}
                for channel, count in channels.most_common(6)
            ],
        })
    rows.sort(key=lambda row: (-row["sessions"], row["path"]))
    return rows[:limit]


def normalized_search_intent_query(event: dict[str, Any]) -> str:
    return re.sub(r"\s+", " ", clean_text(event.get("query"), 240).lower())


def search_intent_time_bucket(event: dict[str, Any]) -> str:
    instant = parse_instant(event.get("ts"))
    return str(int(instant.timestamp() // 60)) if instant else clean_text(event.get("ts"), 16)


def search_intent_count(events: Iterable[dict[str, Any]]) -> int:
    intents: set[tuple[str, str, str]] = set()
    for event in events:
        if clean_text(event.get("type"), 80).lower() != "search":
            continue
        if is_bot_event(event):
            continue
        session = clean_text(event.get("session_id"), 160) or visitor_key(event)
        query = normalized_search_intent_query(event)
        bucket = search_intent_time_bucket(event)
        intents.add((session, query, bucket))
    return len(intents)


def institution_demand_labels(query: str) -> tuple[str, ...]:
    labels = []
    for definition in INSTITUTION_HUBS:
        if any(normalized_alias_matches(query, str(alias)) for alias in definition["aliases"]):
            labels.append(f"{definition['name']} · {definition['name_zh']}")
    return tuple(labels)


def topic_demand_labels(query: str) -> tuple[str, ...]:
    labels = []
    for definition in TOPIC_HUBS:
        aliases = (
            str(definition["label"]),
            str(definition["name_zh"]),
            *(part.strip() for part in str(definition["keywords"]).split(",") if part.strip()),
            *TOPIC_DEMAND_ALIASES.get(str(definition["slug"]), ()),
        )
        if any(normalized_alias_matches(query, alias) for alias in aliases):
            labels.append(str(definition["label"]))
    return tuple(labels)


def public_search_demand(
    sessions: Iterable[Session],
    min_count: int = 2,
) -> dict[str, Any]:
    """Aggregate on-site searches without returning search or identity text."""
    session_rows = {session.key: session for session in sessions}
    unique_intents: dict[tuple[str, str, str], tuple[str, str]] = {}
    for session in session_rows.values():
        for event in session.events:
            if clean_text(event.get("type"), 80).lower() != "search":
                continue
            query = normalized_search_intent_query(event)
            bucket = search_intent_time_bucket(event)
            unique_intents[(session.key, query, bucket)] = (session.key, query)

    institutions: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    topics: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    uncategorized = 0
    for intent_key, (_, query) in unique_intents.items():
        institution_labels = institution_demand_labels(query)
        topic_labels = topic_demand_labels(query)
        if not institution_labels and not topic_labels:
            uncategorized += 1
        for label in institution_labels:
            institutions[label].add(intent_key)
        for label in topic_labels:
            topics[label].add(intent_key)

    def rows_for(grouped: dict[str, set[tuple[str, str, str]]]) -> list[dict[str, Any]]:
        rows = []
        for label, intent_keys in grouped.items():
            if len(intent_keys) < min_count:
                continue
            searching_session_keys = {intent_key[0] for intent_key in intent_keys}
            searching_sessions = [session_rows[key] for key in searching_session_keys if key in session_rows]
            rows.append({
                "label": label,
                "intent_count": len(intent_keys),
                "searching_sessions": len(searching_sessions),
                "report_open_sessions": sum(session.has("report_open") for session in searching_sessions),
                "download_success_sessions": sum(session.has("download_success") for session in searching_sessions),
                "registration_sessions": sum(session.successful_registration() for session in searching_sessions),
            })
        rows.sort(key=lambda row: (-row["intent_count"], row["label"]))
        return rows

    return {
        "minimum_intent_count": min_count,
        "total_deduplicated_intents": len(unique_intents),
        "uncategorized_intents": uncategorized,
        "institutions": rows_for(institutions),
        "topics": rows_for(topics),
    }


def daily_rows(
    sessions: Iterable[Session],
    events: Iterable[dict[str, Any]],
    start: date,
    end: date,
    site_hosts: set[str],
) -> list[dict[str, Any]]:
    by_day_sessions: dict[date, list[Session]] = defaultdict(list)
    by_day_events: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for session in sessions:
        by_day_sessions[session.date].append(session)
    for event in events:
        day = event_date(event)
        if day and start <= day <= end and is_product_event(event) and has_session_identity(event):
            by_day_events[day].append(event)
    result = []
    for day in date_range(start, end):
        day_sessions = by_day_sessions.get(day, [])
        metrics = session_metrics(day_sessions, site_hosts)
        result.append({
            "date": day.isoformat(),
            **metrics,
            "page_views": sum(
                clean_text(event.get("type"), 80).lower() == "page_view"
                for event in by_day_events.get(day, [])
            ),
            "search_intents": search_intent_count(by_day_events.get(day, [])),
        })
    return result


def retention_rows(sessions: Iterable[Session], start: date, end: date) -> list[dict[str, Any]]:
    active_days: dict[str, set[date]] = defaultdict(set)
    new_visitors: set[str] = set()
    for session in sessions:
        if not session.visitor:
            continue
        active_days[session.visitor].add(session.date)
        if any(event.get("is_returning") is False for event in session.events):
            new_visitors.add(session.visitor)
    rows = []
    for offset in (1, 7):
        eligible = 0
        retained = 0
        for visitor in new_visitors:
            first = min(active_days[visitor])
            if first + timedelta(days=offset) > end:
                continue
            eligible += 1
            if first + timedelta(days=offset) in active_days[visitor]:
                retained += 1
        rows.append({
            "metric": f"d{offset}",
            "eligible_new_visitors": eligible,
            "retained_visitors": retained,
            "retention_rate": safe_rate(retained, eligible),
        })
    return rows


def session_catalog_institutions(
    session: Session,
    catalog_institutions: dict[str, set[str]],
) -> set[str]:
    values = set(session.landing_institutions)
    for report_id in session.landing_report_ids:
        values.update(catalog_institutions.get(report_id, set()))
    return values


def action_matches(
    session: Session,
    action: dict[str, Any],
    catalog_institutions: dict[str, set[str]],
) -> bool:
    prefixes = [normalize_path(value) for value in action.get("landing_path_prefixes", []) if value]
    institutions = {clean_text(value, 160).lower() for value in action.get("institutions", []) if value}
    return bool(
        any(session.landing_path.startswith(prefix) for prefix in prefixes)
        or (institutions and session_catalog_institutions(session, catalog_institutions).intersection(institutions))
    )


def action_window(action: dict[str, Any]) -> dict[str, date] | None:
    deployed = parse_instant(action.get("effective_at"))
    if not deployed:
        return None
    action_day = deployed.astimezone(BJT).date()
    pre_days = max(1, int(action.get("pre_days") or 7))
    post_days = max(1, int(action.get("post_days") or 7))
    washout_days = max(0, int(action.get("washout_days") or 0))
    pre_start = action_day - timedelta(days=pre_days)
    pre_end = action_day - timedelta(days=1)
    washout_start = action_day
    washout_end = action_day + timedelta(days=washout_days)
    post_start = washout_end + timedelta(days=1)
    post_end = post_start + timedelta(days=post_days - 1)
    return {
        "action_day": action_day,
        "pre_start": pre_start,
        "pre_end": pre_end,
        "washout_start": washout_start,
        "washout_end": washout_end,
        "post_start": post_start,
        "post_end": post_end,
    }


def resolve_review_window(
    start_text: str,
    end_text: str,
    actions: Iterable[dict[str, Any]],
    *,
    auto_days: int = 14,
    today: date | None = None,
) -> tuple[date, date]:
    start = parse_date(start_text)
    end = parse_date(end_text)
    if bool(start_text) != bool(end_text):
        raise ValueError("--start-date and --end-date must be provided together")
    if start_text and (not start or not end):
        raise ValueError("dates must use YYYY-MM-DD")
    if start and end:
        if end < start:
            raise ValueError("end date must not precede start date")
        return start, end
    if not 1 <= auto_days <= 62:
        raise ValueError("--auto-days must be between 1 and 62")
    last_complete_day = (today or datetime.now(tz=BJT).date()) - timedelta(days=1)
    start = last_complete_day - timedelta(days=auto_days - 1)
    end = last_complete_day
    for action in actions:
        window = action_window(action)
        if not window:
            continue
        action_start = window["pre_start"]
        action_end = window["post_end"]
        if action_start <= end and action_end >= start:
            start = min(start, action_start)
    if (end - start).days > 62:
        raise ValueError("resolved review range must contain at most 63 days")
    return start, end


def is_external_session(session: Session, site_hosts: set[str]) -> bool:
    return channel_for_session(session, site_hosts) in EXTERNAL_CHANNELS


def date_set(start: date, end: date) -> set[date]:
    return set(date_range(start, end))


def action_impact_rows(
    sessions: Iterable[Session],
    actions: Iterable[dict[str, Any]],
    report_start: date,
    report_end: date,
    site_hosts: set[str],
    catalog_institutions: dict[str, set[str]],
    covered_dates: set[date] | None = None,
) -> list[dict[str, Any]]:
    all_sessions = list(sessions)
    rows = []
    for action in actions:
        deployed = parse_instant(action.get("effective_at"))
        window = action_window(action)
        if not deployed or not window:
            continue
        pre_start = window["pre_start"]
        pre_end = window["pre_end"]
        washout_start = window["washout_start"]
        washout_end = window["washout_end"]
        post_start = window["post_start"]
        post_end = window["post_end"]
        required_dates = date_set(pre_start, pre_end) | date_set(post_start, post_end)
        complete = pre_start >= report_start and post_end <= report_end
        if covered_dates is not None:
            complete = complete and required_dates.issubset(covered_dates)
        pre_sessions = [session for session in all_sessions if pre_start <= session.date <= pre_end]
        post_sessions = [session for session in all_sessions if post_start <= session.date <= post_end]
        pre_metrics = session_metrics(pre_sessions, site_hosts)
        post_metrics = session_metrics(post_sessions, site_hosts)
        pre_external = [session for session in pre_sessions if is_external_session(session, site_hosts)]
        post_external = [session for session in post_sessions if is_external_session(session, site_hosts)]
        pre_target = [
            session for session in pre_external
            if action_matches(session, action, catalog_institutions)
        ]
        post_target = [
            session for session in post_external
            if action_matches(session, action, catalog_institutions)
        ]
        control_families = {
            clean_text(value, 80) for value in action.get("control_page_families", ["public_report"]) if value
        }
        pre_control = [
            session for session in pre_external
            if page_family(session.landing_path) in control_families
            and not action_matches(session, action, catalog_institutions)
        ]
        post_control = [
            session for session in post_external
            if page_family(session.landing_path) in control_families
            and not action_matches(session, action, catalog_institutions)
        ]
        target_total = len(pre_target) + len(post_target)
        pre_share = safe_rate(len(pre_target), len(pre_target) + len(pre_control))
        post_share = safe_rate(len(post_target), len(post_target) + len(post_control))
        target_change = percent_change(len(pre_target), len(post_target))
        control_change = percent_change(len(pre_control), len(post_control))
        relative_did = (
            round(target_change - control_change, 4)
            if target_change is not None and control_change is not None
            else None
        )
        share_point_change = (
            round(post_share - pre_share, 4)
            if pre_share is not None and post_share is not None
            else None
        )
        if not complete:
            signal = "incomplete_window"
        elif target_total < int(action.get("minimum_target_sessions") or 5):
            signal = "insufficient_target_sample"
        elif not pre_control or not post_control:
            signal = "insufficient_control_sample"
        elif share_point_change is not None and share_point_change > 0:
            signal = "positive_directional_signal"
        elif share_point_change is not None and share_point_change < 0:
            signal = "negative_directional_signal"
        else:
            signal = "flat_directional_signal"
        rows.append({
            "id": clean_text(action.get("id"), 100),
            "name": clean_text(action.get("name"), 240),
            "effective_at": deployed.isoformat(),
            "hypothesis": clean_text(action.get("hypothesis"), 500),
            "status": signal,
            "complete_window": complete,
            "pre_window": {"start": pre_start.isoformat(), "end": pre_end.isoformat()},
            "washout_window": {"start": washout_start.isoformat(), "end": washout_end.isoformat()},
            "post_window": {"start": post_start.isoformat(), "end": post_end.isoformat()},
            "pre": {
                **pre_metrics,
                "external_sessions": len(pre_external),
                "target_external_landing_sessions": len(pre_target),
                "control_external_report_landing_sessions": len(pre_control),
                "target_share_of_treatment_and_control": pre_share,
            },
            "post": {
                **post_metrics,
                "external_sessions": len(post_external),
                "target_external_landing_sessions": len(post_target),
                "control_external_report_landing_sessions": len(post_control),
                "target_share_of_treatment_and_control": post_share,
            },
            "change": {
                "sessions": percent_change(pre_metrics["sessions"], post_metrics["sessions"]),
                "organic_search_sessions": percent_change(
                    pre_metrics["organic_search_sessions"], post_metrics["organic_search_sessions"]
                ),
                "ai_referral_sessions": percent_change(
                    pre_metrics["ai_referral_sessions"], post_metrics["ai_referral_sessions"]
                ),
                "target_external_landing_sessions": target_change,
                "control_external_report_landing_sessions": control_change,
                "difference_in_relative_changes": relative_did,
                "target_share_point_change": share_point_change,
            },
            "interpretation": "Observational difference-in-differences signal only; concurrent releases and acquisition mix may confound causality.",
        })
    return rows


def daily_session_concentration(sessions: Iterable[Session]) -> dict[str, Any]:
    counts = Counter(session.date.isoformat() for session in sessions)
    total = sum(counts.values())
    ranked = sorted(counts.items(), key=lambda row: (-row[1], row[0]))
    top_days = [
        {"date": day, "sessions": count, "share_of_all_sessions": safe_rate(count, total)}
        for day, count in ranked[:2]
    ]
    return {
        "total_sessions": total,
        "top_day": top_days[0] if top_days else None,
        "top_two_days": top_days,
        "top_two_sessions": sum(row["sessions"] for row in top_days),
        "top_two_share": safe_rate(sum(row["sessions"] for row in top_days), total),
        "automatically_excluded_dates": [],
        "notes": [
            "Dates are ranked by observed session start date in the full review window; concentration does not prove automation.",
            "No dates are automatically removed. Inspect concentrated dates separately before interpreting full-window rates.",
        ],
    }


def build_growth_review(
    events: Iterable[dict[str, Any]],
    start_date: str,
    end_date: str,
    actions: Iterable[dict[str, Any]] = (),
    *,
    site_host: str = "portal.example.invalid",
    min_count: int = 2,
    expected_dates: Iterable[str] = (),
    covered_dates: Iterable[str] | None = None,
    catalog_institutions: dict[str, set[str]] | None = None,
    first_days: dict[str, date] | None = None,
) -> dict[str, Any]:
    start = parse_date(start_date)
    end = parse_date(end_date)
    if not start or not end:
        raise ValueError("start_date and end_date must use YYYY-MM-DD")
    rows, duplicate_count = deduplicate_events(events)
    sessions, exclusions = build_sessions(rows, start, end)
    session_rows = list(sessions.values())
    normalized_site_host = normalize_host(site_host)
    site_hosts = {normalized_site_host, f"www.{normalized_site_host}"} if normalized_site_host else set()
    totals = session_metrics(session_rows, site_hosts)
    included_events = [
        event
        for event in rows
        if (day := event_date(event)) and start <= day <= end
        and is_product_event(event)
        and has_session_identity(event)
    ]
    totals.update({
        "page_views": sum(clean_text(event.get("type"), 80).lower() == "page_view" for event in included_events),
        "search_intents": search_intent_count(included_events),
    })
    channels = public_channel_rows(session_rows, site_hosts)
    review = {
        "schema": "portal-growth-review-v1",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "generated_at": datetime.now(tz=BJT).isoformat(timespec="seconds"),
        "totals": totals,
        "funnel": [
            {"step": "landing_sessions", "sessions": totals["sessions"], "rate_from_landing": 1.0},
            {"step": "engaged_sessions", "sessions": totals["engaged_sessions"], "rate_from_landing": safe_rate(totals["engaged_sessions"], totals["sessions"])},
            {"step": "intentional_engaged_sessions", "sessions": totals["intentional_engaged_sessions"], "rate_from_landing": safe_rate(totals["intentional_engaged_sessions"], totals["sessions"])},
            {"step": "report_open_sessions", "sessions": totals["report_open_sessions"], "rate_from_landing": safe_rate(totals["report_open_sessions"], totals["sessions"])},
            {"step": "download_attempt_sessions", "sessions": totals["download_attempt_sessions"], "rate_from_landing": safe_rate(totals["download_attempt_sessions"], totals["sessions"])},
            {"step": "download_success_sessions", "sessions": totals["download_success_sessions"], "rate_from_landing": safe_rate(totals["download_success_sessions"], totals["sessions"])},
            {"step": "download_error_sessions", "sessions": totals["download_error_sessions"], "rate_from_landing": safe_rate(totals["download_error_sessions"], totals["sessions"])},
            {"step": "download_pending_sessions", "sessions": totals["download_pending_sessions"], "rate_from_landing": safe_rate(totals["download_pending_sessions"], totals["sessions"])},
            {"step": "report_request_sessions", "sessions": totals["report_request_sessions"], "rate_from_landing": safe_rate(totals["report_request_sessions"], totals["sessions"])},
            {"step": "registration_sessions", "sessions": totals["registration_sessions"], "rate_from_landing": safe_rate(totals["registration_sessions"], totals["sessions"])},
            {"step": "membership_application_sessions", "sessions": totals["membership_application_sessions"], "rate_from_landing": None, "rate_unavailable_reason": "full_window_measurement_not_verified"},
            {"step": "access_application_sessions", "sessions": totals["access_application_sessions"], "rate_from_landing": None, "rate_unavailable_reason": "full_window_measurement_not_verified"},
        ],
        "acquisition_channels": channels,
        "discovery_outcomes": discovery_outcomes(session_rows, site_hosts, start, end, min_count),
        "intake_outcomes": intake_results(session_rows, site_hosts, start, end, first_days, min_count),
        "complete_intake_week": intake_results(session_rows, site_hosts, start, end, first_days,
                                               min_count, closed_week=True),
        "reader_entry": reader_entry_results(session_rows, site_hosts, start, end, min_count),
        "reader_choice": reader_entry_results(session_rows, site_hosts, start, end, min_count, choice=True),
        "report_decisions": report_decisions(session_rows, site_hosts, start, end, first_days, min_count),
        "onsite_search_demand": public_search_demand(session_rows, min_count),
        "journey_diagnostics": public_journey_diagnostics(rows, start, end),
        "post_download_diagnostics": public_post_download_diagnostics(rows, start, end),
        "membership_request_diagnostics": public_membership_diagnostics(session_rows),
        "download_diagnostics": public_download_diagnostics(session_rows),
        "session_segments": public_session_segments(session_rows, site_hosts, min_count),
        "top_landing_pages": public_landing_rows(session_rows, site_hosts, min_count),
        "reading_list_sessions": reading_list_sessions(session_rows, site_hosts, min_count),
        "landing_page_families": public_landing_family_rows(session_rows, site_hosts),
        "daily": daily_rows(session_rows, rows, start, end, site_hosts),
        "daily_session_concentration": daily_session_concentration(session_rows),
        "retention": retention_rows(session_rows, start, end),
        "action_impacts": action_impact_rows(
            session_rows,
            actions,
            start,
            end,
            site_hosts,
            catalog_institutions or {},
            (
                {day for value in covered_dates or [] if (day := parse_date(value))}
                if covered_dates is not None
                else None
            ),
        ),
        "data_quality": {
            "input_events": len(rows) + duplicate_count,
            "deduplicated_events": len(rows),
            "duplicate_events_removed": duplicate_count,
            **exclusions,
            "expected_dates": list(expected_dates),
            "event_date_coverage": sorted({day.isoformat() for event in rows if (day := event_date(event))}),
            "notes": [
                "Known bots and administrative events are excluded from product growth metrics.",
                "Legacy engaged_sessions includes passive report_chat_interaction impressions. intentional_engaged_sessions requires controlled active actions; neither proves a human visitor or removes unknown automation.",
                "Search intents are deduplicated by session, normalized query, and one-minute time bucket.",
                "On-site search demand uses overlapping controlled institution and topic labels; raw queries are discarded from output.",
                "External search keywords and AI prompts are not available in site analytics.",
                "No purchase or revenue event exists, so this report cannot attribute revenue.",
                "Server report_chat audits are excluded from sessions; earlier v1 reports included IP-derived audit sessions and are not directly comparable.",
                "Visitors are observed storage identities, not verified people; feature-specific visitor hashing can split cross-feature identities.",
                "Membership metrics are unavailable when no success or versioned measurement is observed; missing historical instrumentation is not zero conversion.",
                "Funnel rows are overlapping session occurrence rates, not sequential conversion steps; download errors/pending are diagnostic outcomes.",
                "D1/D7 retains its historical definition: ingestion sometimes defaulted missing is_returning to false, and feature-specific hashing can split identities. Treat legacy retention as directional, not verified account retention; new visitor-status segments require valid first_seen_at.",
            ],
        },
        "privacy": {
            "visitor_ids_included": False,
            "session_ids_included": False,
            "ip_hashes_included": False,
            "email_addresses_included": False,
            "search_queries_included": False,
            "full_referrer_urls_included": False,
            "raw_user_agents_included": False,
        },
    }
    return review


def markdown_summary(review: dict[str, Any]) -> str:
    totals = review["totals"]
    def observed(value: Any) -> str:
        return "未观测（不可视作 0）" if value is None else str(value)

    lines = [
        f"# KC桌面增长复盘：{review['start_date']} 至 {review['end_date']}",
        "",
        f"- 去除已识别机器人和后台操作后：{totals['visitors']} 位访客，{totals['sessions']} 个会话。",
        f"- 自然搜索会话：{totals['organic_search_sessions']}；AI 来源会话：{totals['ai_referral_sessions']}。",
        f"- 旧口径参与会话：{totals['engaged_sessions']}；明确主动行为会话：{observed(totals.get('intentional_engaged_sessions'))}；打开报告：{totals['report_open_sessions']}；下载成功：{totals['download_success_sessions']}；报告申请：{totals['report_request_sessions']}。",
        f"- 已排除机器人事件：{review['data_quality']['known_bot_events_excluded']}；已排除后台事件：{review['data_quality']['administrative_events_excluded']}。",
        "旧参与口径包含 AI 入口自动曝光，不能解释为主动使用；新主动口径排除曝光和单纯页面加载，仍不能识别所有自动化访问。",
        "",
        "## 获客渠道",
        "",
        "| 渠道 | 会话 | 旧参与 | 明确主动行为 | 报告打开 | 下载成功 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for row in review.get("acquisition_channels", []):
        lines.append(
            f"| {row['channel']} | {row['sessions']} | {row['engaged_sessions']} | {observed(row.get('intentional_engaged_sessions'))} | "
            f"{row['report_open_sessions']} | {row['download_success_sessions']} |"
        )
    for period in review.get("report_decisions", []):
        if "all" not in period["segments"]:
            continue
        lines.extend(["", f"## ChatGPT 引荐到同一份研报 · {period['start']} 至 {period['end']}", "",
                      "高峰篇按完整区间选取。共同研报的校正到达率用两期较少的来访量给每份研报加权。"
                      "首次到访按浏览器记录判断。各行重叠，不相加。", "",
                      "| 入口 | 份数 | 来访 | 开始加载 | 同份就绪 | 校正到达率 | 就绪后注册 | 点击会员申请 | 注册 | 新申请 | 注册或新申请 |",
                      "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
        for scope,label in (("all","全部"),("outside_peak","移除高峰篇"),("matched","共同研报"),
                            ("matched_outside_peak","共同研报移除高峰篇"),("first","首次"),("returning","回访"),
                            ("mobile","手机"),("desktop","电脑"),("first_week","入库首周"),("older","入库超过一周")):
            if r := period["segments"].get(scope):
                adjusted = f"{r['paired_rate']:.1%}" if "paired_rate" in r else "—"
                lines.append(f"| {label} | {r['records']} | {r['sessions']} | {r['requested_same_record']} | "
                             f"{r['ready_same_record']} | {adjusted} | {r['ready_then_registration']} | {r['inline_click']} | "
                             f"{r['registered']} | {r['new_application']} | {r['registered_or_applied']} |")
    if review.get("reader_choice"):
        lines.extend(["", "## 首次访问研报的入口对照", "",
                      "只看分组后的同次浏览器会话。ChatGPT 已含在搜索与 AI 中。新申请排除重复回执，不能代替会员开通。", "",
                      "| 来源 | 版本 | 访客 | 点击详情 | 同份就绪 | 就绪后注册 | 注册 | 新申请 | 注册或新申请 |",
                      "|---|---|---:|---:|---:|---:|---:|---:|---:|"])
        for r in review["reader_choice"]:
            label = "ChatGPT" if r["scope"] == "chatgpt" else "搜索与 AI"
            arm = "原版" if r["arm"] == "current" else "详情前置"
            lines.append(f"| {label} | {arm} | {r['rendered']} | {r['detail_click']} | {r['ready_same_record']} | "
                         f"{r['ready_then_registration']} | {r['registered']} | {r['new_application']} | {r['registered_or_applied']} |")
    if review.get("reader_entry"):
        lines.extend(["", "## 新入库报告的访客入口对照", "",
                      "只含搜索和 AI 直接落地后看到入口的未登录访客，每个匿名浏览器在本期只取首次合格会话。"
                      "分母按页面挂载计，未要求滚动或点击。结果限同一会话、入口挂载后。样本不足的组暂不列示。",
                      "", "| 入口 | 挂载 | 点击详情 | 点击新增入口 | 同一报告详情就绪 | 就绪后注册 | 全部注册 | 页内申请受理 | 注册或会员受理 |",
                      "|---|---:|---:|---:|---:|---:|---:|---:|---:|"])
        for trial in review["reader_entry"]:
            arm = "原路径" if trial["arm"] == "standard" else "额外详情入口"
            lines.append(f"| {arm} | {trial['rendered']} | {trial['detail_click']} | {trial['shortcut_click']} | "
                         f"{trial['ready_same_record']} | {trial['ready_then_registration']} | {trial['registered']} | "
                         f"{trial['inline_accepted']} | {trial['registration_or_membership']} |")
    for intake in review.get("complete_intake_week") or review.get("intake_outcomes", []):
        lines.extend([
            "", f"## 新增内容与自然落地 · {intake['start']} 至 {intake['end']}", "",
            f"当前公开目录中有 {intake['first_seen']} 份在这段时间首次入库。按北京时间自然日计算，入库日计作第一天。"
            "入库时间与实际上线、抓取和收录时间可能不同。范围仅含从搜索或 AI 引荐直接落到公开报告原页的会话。",
            "同一份指详情的记录编号与落地报告一致。注册或申请按会话去重，不能替代实际授权或付费。"
            "缺失的分组可能没有观测或未达汇总门槛。迟到的新记录不计入尚未走完的批次。", "",
            "| 口径 | 完整观察的新增份数 | 有来访的份数 | 会话 | 同一份详情就绪 | 就绪后注册 | 全部注册 | 注册或会员受理 | 有结果的份数 | 单篇最多会话 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        labels = {"all":"全部报告落地", "d0_1":"入库当天至次日", "d2_6":"入库第 3 至 7 天",
                  "d7_13":"入库第 8 至 14 天", "d14_27":"入库第 15 至 28 天",
                  "d28_plus":"入库第 29 天起", "unverified":"无法核对日期"}
        grouped = {(r["scope"], r["bucket"]): r for r in intake["rows"] if r["channel"] == "combined"}
        for scope, bucket in [("landing", "all"), *(("cohort", k) for k in intake["complete_intakes"]),
                              *(("age", k) for k in labels if k != "all")]:
            row = grouped.get((scope, bucket))
            label = f"新入库首 {bucket} 天" if scope == "cohort" else labels[bucket]
            eligible = intake["complete_intakes"][bucket] if scope == "cohort" else "—"
            if row:
                lines.append(f"| {label} | {eligible} | {row['records_reached']} | {row['sessions']} | "
                             f"{row['ready_same_record']} | {row['ready_then_registration']} | {row['registered']} | "
                             f"{row['registration_or_membership']} | {row['records_with_outcome']} | {row['largest_record_sessions']} |")
            elif scope == "cohort":
                lines.append(f"| {label} | {eligible} | — | — | — | — | — | — | — | — |")
        for horizon, (begin, finish) in intake.get("observation_dates", {}).items():
            row = grouped.get(("cohort", horizon))
            lines += ["", f"首 {horizon} 天的入库日期为 {begin} 至 {finish}。"]
            if row:
                rest = row.get("excluding_largest")
                lines.append(f"同一报告开始加载 {row['start_same_record']} 次会话，原页或编号可核对的会员申请受理 "
                             f"{row['membership_same_record']} 次会话。")
                if rest:
                    lines.append(f"剔除该组来访最多的单篇后，其余共 {rest['sessions']} 次会话，"
                                 f"同一报告就绪 {rest['ready_same_record']} 次，注册 {rest['registered']} 次，"
                                 f"注册或会员申请受理 {rest['registration_or_membership']} 次。")
                if horizon == "7":
                    early = row.get("first_two_days")
                    if early:
                        reached, first = row["records_reached"], early["records_reached"]
                        lines.extend([
                            "", f"同批跟踪 · 首周有来访的 {reached} 份中，头两天已有来访的占 "
                            f"{first} / {reached}（{first/reached:.1%}），另有 {reached-first} 份在第 3 至 7 天首次获得来访。",
                            f"按这一批的入库日期，头两天有 {early['sessions']} 次落地，"
                            f"同一报告就绪 {early['ready_same_record']} 次，注册 {early['registered']} 次。"
                            "这些会话已计入首周，不能相加。"
                        ])
                    else:
                        lines.append("同批的头两天缺少可单列的汇总，保留空缺。")
        providers = [r for r in intake.get("provider_rows", []) if r["scope"] == "cohort"]
        if providers:
            lines.extend([
                "", "### 新研报从哪些 AI 入口被找到", "",
                "以下会话已经计入上表。外部来源指浏览器提供了对应来源域名，仅标签含空白或站内来源。"
                "两类证据无法安全拆开时只列合计。首周中的前两天沿用同一批报告。", "",
                "| 入口 | 证据 | 首几天 | 完整入库份数 | 有来访份数 | 会话 | 同一份就绪 | 就绪后注册 | 全部注册 | 同批前两天会话 | 去掉访问最多一篇后注册 |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ])
            evidence = {"all": "合计", "tagged": "仅标签", "external": "外部来源"}
            for row in providers:
                days = row["bucket"]
                early = row.get("first_two_days", {}).get("sessions", "—")
                rest = row["excluding_largest"].get("registered", "—")
                lines.append(f"| {row['provider']} | {evidence[row['evidence']]} | {days} | "
                             f"{intake['complete_intakes'][days]} | {row['records_reached']} | "
                             f"{row['sessions']} | {row['ready_same_record']} | {row['ready_then_registration']} | "
                             f"{row['registered']} | {early} | {rest} |")
    for period in review.get("discovery_outcomes", []):
        lines.extend([
            "", f"## 自然访问与注册 · {period['start']} 至 {period['end']}", "",
            "同一会话内的动作可能重叠，顺序未确认。每个维度单独对照，小样本省略。零表示未记录到相应动作。",
            "", "| 渠道 | 维度 | 分组 | 会话 | 详情就绪 | 开始注册 | 提交注册 | 注册成功 | 注册并下载 |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|",
        ])
        for row in period["rows"]:
            if row["dimension"] in {"total", "family", "provider", "language", "provider_signal", "tagged_ai",
                                    "provider_family", "provider_language"}:
                lines.append(f"| {row['channel']} | {row['dimension']} | {row['label']} | {row['sessions']} | "
                             f"{row['detail_ready']} | {row['registration_start']} | {row['registration_submit']} | "
                             f"{row['registration_sessions']} | {row['download_with_registration']} |")
        lines.extend(["", "来源证据中 tag_only 仅有链接标签，tag_self 另有本站来源，referrer 仅有外部引荐，"
                      "both 两者一致，conflict 有冲突。标签可能被复制转发，不能单独证明平台推荐。",
                      "tagged_ai 的 all 包含通用标签和来源冲突的链接，指定来源只计证据不冲突的具名标签。",
                      "", "下表按实际页面导航单列。两段标签按提供方和进入时点去重，三段标签另分证据类型。"
                      "return 表示已有会话内再次进入，保留最初渠道。只计其后发生的动作，"
                      "各行可能重叠，不能加总到获客会话。历史缺失期间不补推。",
                      "", "| 进入方式 | 会话 | 随后详情就绪 | 随后注册 | 随后下载 |",
                      "|---|---:|---:|---:|---:|"])
        for row in period["rows"]:
            if row["dimension"] in {"navigation", "navigation_phase"}:
                lines.append(f"| {row['label']} | {row['sessions']} | {row['later_detail_ready']} | "
                             f"{row['later_registration']} | {row['later_download']} |")
        lines.extend([
            "", "下表只看有明确会话标识的记录。顺序仅按严格递增的客户端时间确认。会员和权限申请分别统计，"
            "受理含去重成功，不代表开通。未观测到相应版本用破折号，部分覆盖时只看已记录的动作。"
            "页内申请限落地的同一篇静态研报。未注册指该会话中未记录到注册成功。",
            "", "| 渠道 | 入口 | 明确会话 | 详情就绪后开始并注册 | 注册后下载 | 会员受理 | 会员受理且未注册 | 权限受理 | 页内可见 | 页内点击 | 页内受理 |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for row in period["rows"]:
            if row["dimension"] not in {"total", "family"} or "explicit_session" not in row:
                continue
            metrics = [row[field] if row[coverage] else "—" for field, coverage in (
                ("membership_accepted", "membership_measured"), ("membership_without_registration", "membership_measured"),
                ("access_accepted", "access_measured"), ("inline_cta_impression", "inline_measured"),
                ("inline_cta_click", "inline_measured"), ("inline_accepted", "inline_measured"),
            )]
            lines.append(f"| {row['channel']} | {row['label']} | {row['explicit_session']} | "
                         f"{row['ready_start_registration']} | {row['registration_before_download']} | "
                         + " | ".join(map(str, metrics)) + " |")
        comparisons = [row for row in period["rows"] if row["dimension"] == "comparison"]
        if comparisons:
            lines.extend([
                "", "对读页只统计明确落地的搜索和 AI 会话。匹配浏览要求同一会话点击后实际看到同一份报告的公开页。"
                "测算、来源和草稿点击各自去重，均不代表会员或付费。",
                "", "| 渠道 | 主题编号 | 落地 | 测算 | 外部来源 | 站内文章 | 报告点击 | 匹配浏览 | 草稿 | 注册 |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
            ])
            for row in comparisons:
                fields = ("channel", "label", "sessions", "compare_calculate", "compare_source", "compare_article",
                          "compare_record", "compare_record_view", "compare_draft", "registration_sessions")
                lines.append("| " + " | ".join(str(row[k]) for k in fields) + " |")
    if review.get("reading_list_sessions"):
        lines.extend([
            "", "## 研报导读入口", "",
            "| 入口 | 落地会话 | 自然搜索 | AI 引荐 | 主报告点击 | 往期点击 | 两者均点击 | 下载成功 | 注册成功 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for item in review["reading_list_sessions"]:
            lines.append(f"| {item['path']} | {item['landing_sessions']} | {item['organic_search_sessions']} | "
                         f"{item['ai_referral_sessions']} | {observed(item['primary_click_sessions'])} | "
                         f"{observed(item['archive_click_sessions'])} | {observed(item['both_click_sessions'])} | "
                         f"{item['download_success_sessions']} | {item['registration_sessions']} |")
        lines.append("只统计有明确会话且看到入口页的落地会话。往期点击仅适用于最新研报。两类点击可来自不同报告。"
                     "点击不能确认详情加载。下载和注册按同会话分别统计，无法据此认定先后顺序、正式开通或付款。")
    concentration = review.get("daily_session_concentration", {})
    lines.extend([
        "", "## 按日会话集中度", "",
        "| 日期（会话最多的前两天） | 会话 | 占全区间会话比例 |", "|---|---:|---:|",
    ])
    for row in concentration.get("top_two_days", []):
        lines.append(f"| {row['date']} | {row['sessions']} | {row['share_of_all_sessions']:.2%} |")
    top_two_share = concentration.get("top_two_share")
    lines.extend([
        f"前两天合计占比：{format(top_two_share, '.2%') if top_two_share is not None else '未观测'}。",
        "集中日期仅列出核查，没有自动排除；不能仅据集中度断定机器人或真实增长。", "",
    ])
    membership = review.get("membership_request_diagnostics", {})
    lines.extend([
        "", "## 会员与权限申请", "",
        f"- 会员申请会话：{observed(totals.get('membership_application_sessions'))}；权限申请会话：{observed(totals.get('access_application_sessions'))}。",
        f"- 覆盖状态：{membership.get('coverage', 'unavailable')}；v1 已观测申请会话：{membership.get('observed_version_sessions', 0)}；首次版本化观测日期：{membership.get('first_versioned_observed_date') or '未观测'}。",
        "历史 membership_request 曾被事件白名单拒绝；未记录不能解释为没有申请。支持、隐私和退款请求不计入会员或权限申请。",
        "版本化覆盖只适用于已观测的申请会话；下表是行为发生会话数，不是严格顺序漏斗。", "",
        "| 申请类型 | 展示 | 打开 | 开始填写 | 提交 | 已接收 | 重复已接收 | 错误 | 离开 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for row in membership.get("by_request_kind", []):
        counts = " | ".join(observed(stage["sessions"]) for stage in row["stages"])
        lines.append(f"| {row['request_kind']} | {counts} |")
    download = review.get("download_diagnostics") or {}
    lines.extend([
        "", "## 下载过程", "",
        f"- 尝试下载会话：{observed(download.get('attempt_sessions', totals.get('download_attempt_sessions')))}；同会话观测到成功：{observed(download.get('attempt_and_success_sessions'))}；错误：{observed(download.get('attempt_and_error_sessions'))}；准备中：{observed(download.get('attempt_and_pending_sessions'))}。",
        "准备中、错误与成功可发生在同一会话，不能相加；未观测成功不等于下载失败。成功事件只确认文件交给浏览器保存。", "",
        "| 下载错误类别 | 会话 |", "|---|---:|",
    ])
    for row in download.get("error_categories", []):
        lines.append(f"| {row['category']} | {row['sessions']} |")
    post_download = review.get("post_download_diagnostics") or {}
    lines.extend([
        "", "## 下载后注册与继续阅读", "",
        f"观测覆盖：{post_download.get('coverage', 'unavailable')}。shown 仅表示渲染；viewed 才表示进入视口或直接交互确认可见。",
        "| 同会话有序阶段 | 会话 | 同时间戳、顺序未确定会话 | 前一步观测转化率 |",
        "|---|---:|---:|---:|",
    ])
    for row in post_download.get("ordered_signup_stages", []):
        lines.append(f"| {row['step']} | {observed(row['sessions'])} | {observed(row['ambiguous_timestamp_sessions'])} | {observed(row['rate_from_previous_observed_stage'])} |")
    lines.extend(["", "| 下载权限方式 | 有序下载→可见→注册点击→注册成功会话 | 顺序未确定会话 |", "|---|---:|---:|"])
    for row in post_download.get("by_download_access", []):
        final = row["ordered_signup_stages"][-1]
        lines.append(f"| {row['download_access']} | {observed(final['sessions'])} | {observed(final['ambiguous_timestamp_sessions'])} |")
    lines.extend(["", "| 明确账号状态 | 有序结果 | 会话 | 顺序未确定会话 |", "|---|---|---:|---:|"])
    for row in post_download.get("state_paths", []):
        lines.append(f"| {row['access_state']} | {row['outcome']} | {observed(row['sessions'])} | {observed(row['ambiguous_timestamp_sessions'])} |")
    lines.extend([
        "", "以上只使用明确 session_id 与严格递增的 client_ts；同时间戳单列为顺序未确定，不用服务端到达时间或访客标识补推。",
        "注册以 post_download 入口的 account_auth/register/success 为准；registered 提示事件不能替代注册成功。缺失阶段保持未观测，不回填历史 0。",
        "游客注册与已登录继续阅读按明确 access_state 分开；密码下载、账号下载与混合/未知方式分开，不根据 URL 推断。这里统计观测会话，不代表唯一账号、付费转化、收入或因果提升。", "",
    ])
    for title, dimension in (("设备", "device"), ("新老访客", "visitor_status")):
        lines.extend([
            "", f"## {title}分组", "",
            "| 分组 | 会话 | 报告打开 | 下载成功 | 下载错误 | 会员或权限申请 |",
            "|---|---:|---:|---:|---:|---:|",
        ])
        for row in review.get("session_segments", {}).get(dimension, []):
            lines.append(
                f"| {row['segment']} | {row['sessions']} | {row['report_open_sessions']} | "
                f"{row['download_success_sessions']} | {row['download_error_sessions']} | "
                f"{observed(row['membership_or_access_application_sessions'])} |"
            )
    lines.extend([
        "", "新老访客分组要求会话首个事件同时具备有效 first_seen_at 和布尔回访标记，否则为 unknown；低于展示阈值的分组省略。",
        "D1/D7 保留既有定义；历史缺失回访标记可能被归档为 false，功能内散列也会拆分身份，因此历史留存仅作方向性参考，不能当作精确账号留存。", "",
    ])
    journey = review.get("journey_diagnostics", {})
    for title, key in (("注册、申请、阅读、讨论与反馈：客户端动作", "client_actions"), ("研究与表单回执：服务端审计", "server_audit_actions")):
        lines.extend([
            "", f"## {title}", "",
            "| 类型 | 动作 | 状态 | 入口 | 上下文 | 事件 | 客户端会话 | 无客户端会话事件 |",
            "|---|---|---|---|---|---:|---:|---:|",
        ])
        for row in journey.get(key, []):
            sessions = row["client_sessions"] if row["client_sessions"] is not None else "不适用"
            lines.append(
                f"| {row['event_type']} | {row['action']} | {row['status']} | {row['placement']} | "
                f"{row['context']} | {row['events']} | {sessions} | {row['events_without_client_session']} |"
            )
    lines.extend(["", "### 新功能埋点覆盖", "", "| 入口 | 覆盖 | 首次观测 | 版本化事件 | 已观测动作 |", "|---|---|---|---:|---|"])
    for row in journey.get("feature_measurement_coverage", []):
        lines.append(f"| {row['placement']} | {row['coverage']} | {row['first_observed_date'] or '未观测'} | {observed(row['events'])} | {', '.join(row['observed_actions']) or '未观测'} |")
    lines.extend(["", "### 加载耗时", "", "| 类型 | 动作 | 状态 | 入口 | 有效耗时事件 | 缺失耗时 | 平均毫秒 | P95 毫秒 |", "|---|---|---|---|---:|---:|---:|---:|"])
    for row in journey.get("client_actions", []):
        latency = row.get("numeric_metric_coverage", {}).get("duration_ms", {})
        if latency.get("observed_events", 0):
            lines.append(f"| {row['event_type']} | {row['action']} | {row['status']} | {row['placement']} | {latency['observed_events']} | {latency['missing_events']} | {observed(latency.get('mean'))} | {observed(latency.get('p95'))} |")
    lines.extend(["", "### 表单回执供应商结果", "", "| 表单类型 | 结果 | 事件 |", "|---|---|---:|"])
    for row in journey.get("form_confirmation_results", []):
        lines.append(f"| {row['request_kind']} | {row['status']} | {row['events']} |")
    lines.extend([
        "", "未记录入口曝光不能解释为没人看见；popular_impression 历史记录仅代表列表渲染。",
        "服务端审计与客户端动作分开统计，功能内散列访客标识不能作为跨功能人数；各行动会话不能相加。",
        "现有 PDF 打印打开事件不代表已下载渲染完成的 PDF。", "",
        "新功能仅按 journey-v1 的实际事件标记覆盖；未观测入口、动作及耗时不补历史 0。加载诊断不算作新的报告打开或主动参与。",
        "provider_accepted 仅表示邮件供应商已接受，不代表已进入收件箱；回执按表单类型单列，不进入客户端会话、注册或转化分母。", "",
    ])
    demand = review.get("onsite_search_demand", {})
    lines.extend([
        "",
        "## 站内搜索需求",
        "",
        f"共 {demand.get('total_deduplicated_intents', 0)} 个去重意图；"
        f"未归入受控机构或主题词表的意图 {demand.get('uncategorized_intents', 0)} 个。",
    ])
    for title, key in (("机构", "institutions"), ("主题", "topics")):
        lines.extend([
            "",
            f"### {title}",
            "",
            f"| {title} | 意图 | 搜索会话 | 报告打开会话 | 下载成功会话 | 注册会话 |",
            "|---|---:|---:|---:|---:|---:|",
        ])
        dimension_rows = demand.get(key, [])
        if not dimension_rows:
            lines.append("| 未达到展示阈值 | 0 | 0 | 0 | 0 | 0 |")
        for row in dimension_rows:
            lines.append(
                f"| {row['label']} | {row['intent_count']} | {row['searching_sessions']} | "
                f"{row['report_open_sessions']} | {row['download_success_sessions']} | "
                f"{row['registration_sessions']} |"
            )
    lines.extend(["", "## 发布动作复盘", ""])
    impacts = review.get("action_impacts", [])
    if not impacts:
        lines.append("本区间没有可评估的发布动作。")
    for impact in impacts:
        pre = impact["pre"]
        post = impact["post"]
        lines.extend([
            f"### {impact['name']}",
            "",
            f"- 状态：{impact['status']}。",
            f"- 前窗 {impact['pre_window']['start']} 至 {impact['pre_window']['end']}："
            f"自然搜索 {pre['organic_search_sessions']}，目标外部落地 {pre['target_external_landing_sessions']}。",
            f"- 洗脱窗 {impact['washout_window']['start']} 至 {impact['washout_window']['end']} 不进入前后比较。",
            f"- 后窗 {impact['post_window']['start']} 至 {impact['post_window']['end']}："
            f"自然搜索 {post['organic_search_sessions']}，目标外部落地 {post['target_external_landing_sessions']}。",
            f"- 目标落地占处理组与对照组的份额变化：{impact['change']['target_share_point_change']}。",
            "- 说明：这是方向性观察，不把同期发布、渠道结构变化误写成单一动作的因果证明。",
            "",
        ])
    lines.extend([
        "## 口径",
        "",
        "报告只包含聚合数据，不包含访客、会话、IP、邮箱、搜索词、完整来源 URL 或原始 UA。",
        "",
    ])
    return "\n".join(lines)


def load_action_ledger(path: Path | None) -> list[dict[str, Any]]:
    if not path:
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    actions = payload.get("actions", []) if isinstance(payload, dict) else []
    return [action for action in actions if isinstance(action, dict)]


def load_catalog_institutions(path: Path | None) -> dict[str, set[str]]:
    if not path:
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    items = payload.get("items", []) if isinstance(payload, dict) else payload
    result: dict[str, set[str]] = defaultdict(set)
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        report_id = clean_text(item.get("id"), 160).lower()
        if not report_id:
            continue
        for field_name in ("institution", "bank_code", "bank_name"):
            value = clean_text(item.get(field_name), 160).lower()
            if value:
                result[report_id].add(value)
    return dict(result)


def read_parallelism() -> int:
    # Each day already has a bounded pool of object readers. Limit pressure
    # on the storage service even if a caller supplies a larger value.
    value = int(os.environ.get("PORTAL_ANALYTICS_DAY_WORKERS", "1"))
    if not 1 <= value <= 3:
        raise ValueError("Invalid day concurrency")
    return value


def r2_client() -> Any:
    try:
        import boto3
        from botocore.config import Config
    except ImportError as error:  # pragma: no cover - installed in Actions.
        raise RuntimeError("boto3 is required to read the private analytics archive") from error
    account_id = clean_text(os.environ.get("R2_ACCOUNT_ID"), 200)
    access_key = clean_text(os.environ.get("R2_ACCESS_KEY_ID"), 300)
    secret_key = clean_text(os.environ.get("R2_SECRET_ACCESS_KEY"), 500)
    if not all([account_id, access_key, secret_key]):
        raise RuntimeError("Missing private R2 configuration")
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(signature_version="s3v4", max_pool_connections=32 * read_parallelism(),
                      connect_timeout=10, read_timeout=45,
                      retries={"total_max_attempts": 4, "mode": "standard"}),
    )


def list_keys(client: Any, bucket: str, prefix: str) -> list[str]:
    return [item["Key"] for item in list_entries(client, bucket, prefix)]


def read_event(client: Any, bucket: str, keys: list[str]) -> dict[str, Any] | None:
    """Compatibility for callers which explicitly request a single legacy record."""
    rows = read_analytics_records(client, bucket, keys)
    if rows and len(rows) != 1:
        raise ValueError("Use read_analytics_records for batches")
    return rows[0] if rows else None


def load_r2_range_events(start: date, end: date, *, progress: Callable[[dict[str, Any]], None] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    client = r2_client()
    bucket = clean_text(os.environ.get("R2_BUCKET"), 240)
    if not bucket:
        raise RuntimeError("Missing R2_BUCKET")
    loaded: list[dict[str, Any]] = []
    # Load independent partitions in parallel, but commit in chronological
    # order. Never merge per-day summaries or change cross-day deduplication.
    days = iter(date_range(start, end))
    workers = read_parallelism()
    lock = Lock()

    def notify(row: dict[str, Any]) -> None:
        if progress:
            with lock:
                progress(row)

    pending = deque()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        def submit_day() -> None:
            day = next(days, None)
            if day is not None:
                pending.append((day, pool.submit(load_day, client, bucket, day, progress=notify)))

        for _ in range(workers):
            submit_day()
        while pending:
            day, result = pending.popleft()
            rows = result.result()
            loaded.extend(rows)
            notify({"date": day.isoformat(), "phase": "complete", "read": len(rows), "total_read": len(loaded)})
            del rows, result
            submit_day()
    if not loaded:
        raise RuntimeError(f"No readable analytics events found from {start.isoformat()} through {end.isoformat()}")
    covered = sorted({
        day.isoformat()
        for row in loaded
        if (day := event_date(row)) and start <= day <= end
    })
    return loaded, covered


AGGREGATE_PRIVATE_KEYS = {"visitor_id", "session_id", "ip_hash", "email", "query", "referrer", "user_agent", "users"}


def validate_aggregate_review(value: Any) -> None:
    if not isinstance(value, dict) or not isinstance(value.get("privacy"), dict) or not value["privacy"] or any(value["privacy"].values()):
        raise ValueError("Aggregate privacy assertion missing")

    def check(node: Any) -> None:
        if isinstance(node, dict):
            if AGGREGATE_PRIVATE_KEYS.intersection(node):
                raise ValueError("Private fields are not allowed in aggregate reports")
            for child in node.values():
                check(child)
        elif isinstance(node, list):
            for child in node:
                check(child)
    check(value)


def read_previous_aggregate_reviews(*, limit: int = 4, exclude_window: tuple[str, str] | None = None) -> dict[str, Any]:
    """Read at most four aggregate objects; never touch raw event prefixes."""
    if not 1 <= limit <= 4:
        raise ValueError("Archive context limit must be between 1 and 4")
    client, bucket = r2_client(), clean_text(os.environ.get("R2_BUCKET"), 240)
    if not bucket:
        raise RuntimeError("Missing R2_BUCKET")
    prefix = "_analytics/reviews/weekly/"
    pattern = re.compile(re.escape(prefix) + r"(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})/growth-review\.json$")
    candidates = []
    for key in list_keys(client, bucket, prefix):
        match = pattern.fullmatch(key)
        if match and parse_date(match[1]) and parse_date(match[2]) and (match[1], match[2]) != exclude_window:
            candidates.append((match[2], match[1], key))
    reviews = []
    for _, _, key in sorted(candidates, reverse=True)[:limit]:
        response = client.get_object(Bucket=bucket, Key=key)
        stream = response["Body"]
        try:
            body = stream.read(8 * 1024 * 1024 + 1)
        finally:
            stream.close()
        if len(body) > 8 * 1024 * 1024:
            raise ValueError("Aggregate archive exceeds the supported size")
        report = json.loads(body.decode("utf-8"))
        if report.get("schema") != "portal-growth-review-v1":
            raise ValueError("Unsupported aggregate archive")
        validate_aggregate_review(report)
        reviews.append(report)
    return {"schema": "portal-growth-archive-context-v1", "complete": True,
            "generated_at": datetime.now(BJT).isoformat(timespec="seconds"), "review_count": len(reviews),
            "reviews": reviews, "privacy": {"raw_events_included": False, "account_identifiers_included": False}}


def archive_context_markdown(context: dict[str, Any]) -> str:
    return "# 既有增长汇总存档\n\n" + "\n\n".join(markdown_summary(report) for report in context["reviews"])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-date", default="")
    parser.add_argument("--end-date", default="")
    parser.add_argument("--auto-days", type=int, default=14)
    parser.add_argument("--actions", type=Path)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--site-host", default="portal.example.invalid")
    parser.add_argument("--min-count", type=int, default=2)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--markdown-output", type=Path)
    parser.add_argument("--keyword-output", type=Path)
    parser.add_argument("--keyword-gsc-input", type=Path)
    parser.add_argument("--keywords-only", action="store_true")
    parser.add_argument("--users-snapshot", type=Path)
    parser.add_argument("--cohort-output", type=Path)
    parser.add_argument("--cohort-markdown-output", type=Path)
    parser.add_argument("--archive-context-output", type=Path)
    parser.add_argument("--archive-context-limit", type=int, default=4)
    parser.add_argument("--archive-context-only", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.archive_context_only:
        context = read_previous_aggregate_reviews(limit=args.archive_context_limit)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(context, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.markdown_output:
            args.markdown_output.write_text(archive_context_markdown(context), encoding="utf-8")
        print(f"Aggregate archive context loaded: {context['review_count']} reviews.")
        return 0
    if bool(args.users_snapshot) != bool(args.cohort_output):
        raise SystemExit("--users-snapshot and --cohort-output must be provided together")
    actions = load_action_ledger(args.actions)
    try:
        start, end = resolve_review_window(
            args.start_date,
            args.end_date,
            actions,
            auto_days=args.auto_days,
        )
    except ValueError as error:
        raise SystemExit(str(error)) from error
    if (end - start).days > 62:
        raise SystemExit("date range must contain 1-63 days")
    if not 1 <= args.min_count <= 100:
        raise SystemExit("--min-count must be between 1 and 100")
    if args.users_snapshot:
        from summarize_portal_member_cohort import snapshot_accounts
        snapshot_accounts(json.loads(args.users_snapshot.read_text(encoding="utf-8")))
    if args.archive_context_output:
        context = read_previous_aggregate_reviews(limit=args.archive_context_limit, exclude_window=(start.isoformat(), end.isoformat()))
        args.archive_context_output.parent.mkdir(parents=True, exist_ok=True)
        args.archive_context_output.write_text(json.dumps(context, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.keywords_only and not args.keyword_output:
        raise SystemExit("--keywords-only requires --keyword-output")
    read_start = start
    if args.keyword_output:
        if not args.catalog:
            raise SystemExit("--keyword-output requires a public catalog")
        first = start if args.keywords_only else max(start, end - timedelta(days=6))
        prior = first - (end - first + timedelta(days=1))
        read_start = min(start, prior)
    def progress(row: dict[str, Any]) -> None:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            if row.get("phase") == "complete":
                print("Verified an input partition.", flush=True)
            elif row.get("phase") == "cache_write_skipped":
                print("::warning::Input cache unavailable. Using verified source records.", flush=True)
        else:
            print("analytics-read: " + json.dumps(row), flush=True)

    events, covered = load_r2_range_events(read_start, end, progress=progress)
    if args.keyword_output:
        from portal_keyword_opportunities import build_opportunities, live_page_check, validate_report
        distinct, _ = deduplicate_events(e for e in events if (d := event_date(e)) and prior <= d <= end)
        # UTC offsets can differ across historical clients; ties prefer the
        # landing page view before interaction events in the same instant.
        distinct.sort(key=lambda e: ((t.timestamp() if (t := parse_instant(e.get("ts"))) else float("inf")),
                                     0 if e.get("type") == "page_view" else 1, event_fingerprint(e)))
        sessions, _ = build_sessions(distinct, first, end)
        previous, _ = build_sessions(distinct, prior, first - timedelta(days=1))
        catalog = json.loads(args.catalog.read_bytes())
        keywords = build_opportunities(sessions.values(), catalog, first, end,
                                       set(covered), live_page_check("https://" + args.site_host), max(2, args.min_count),
                                       json.loads(args.keyword_gsc_input.read_bytes()) if args.keyword_gsc_input else None,
                                       previous=previous.values())
        validate_report(keywords, catalog)
        args.keyword_output.parent.mkdir(parents=True, exist_ok=True)
        args.keyword_output.write_text(json.dumps(keywords, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.keywords_only:
            return 0
        # Release both session maps and the parsed catalog before rebuilding
        # the full review and cohort, which need only the original events.
        del distinct, sessions, previous, catalog, keywords
        if read_start < start:
            events = [e for e in events if (d := event_date(e)) and start <= d <= end]
            covered = [d for d in covered if start.isoformat() <= d <= end.isoformat()]
    review = build_growth_review(
        events,
        start.isoformat(),
        end.isoformat(),
        actions,
        site_host=args.site_host,
        min_count=args.min_count,
        expected_dates=[day.isoformat() for day in date_range(start, end)],
        covered_dates=covered,
        catalog_institutions=load_catalog_institutions(args.catalog),
        first_days=catalog_first_days(args.catalog),
    )
    review["data_quality"]["r2_dates_with_events"] = covered
    review["data_quality"]["r2_dates_without_events"] = [
        day for day in review["data_quality"]["expected_dates"] if day not in set(covered)
    ]
    review["data_quality"]["storage_read_complete"] = True
    validate_aggregate_review(review)
    if args.users_snapshot:
        from summarize_portal_member_cohort import write_outputs
        write_outputs(events, args.users_snapshot, args.catalog, start.isoformat(), end.isoformat(),
                      args.cohort_output, args.cohort_markdown_output, site_host=args.site_host, min_count=args.min_count)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(review, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.markdown_output:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_output.write_text(markdown_summary(review), encoding="utf-8")
    print("Private aggregate growth review generated.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        # SDK exceptions can include private object keys, request URLs or
        # credentials. Progress already identifies the last completed day.
        raise SystemExit("Growth analysis failed; no complete report was published.") from None
