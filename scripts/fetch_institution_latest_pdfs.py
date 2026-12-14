#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fetch the latest public PDF reports from major economic / policy institutions.

This is a standalone *source* module, sitting next to ``download_dropbox_latest_pdfs.py``.
Instead of reading PDFs from Dropbox, it pulls the newest publications from:

- IMF        国际货币基金组织   (Coveo search API)
- World Bank 世界银行           (Documents & Reports JSON API)
- BIS        国际清算银行       (research / BCBS / CGFS RSS feeds)
- OECD       经合组织           (publications listing, Firefox fingerprint)
- ADB        亚洲开发银行       (publications RSS feed, includes ADBI)
- WEF        世界经济论坛       (publications listing, Chrome fingerprint)
- UNCTAD     联合国贸发会议     (publications listing)
- WTO        世界贸易组织       (news RSS feed; report launches carry PDFs)
- Bruegel    布鲁盖尔研究所     (publications RSS feed)
- WIPO       世界知识产权组织   (thematic publications RSS feed)
- ECB        欧洲央行           (thematic Working Paper Series RSS feed)

RAND and Brookings remain configured for explicit --institutions runs but are
excluded from the default set (topics too politically sensitive for WeChat).

Design goals
------------
- The downloaded PDFs are *transient*: they are only an input for the existing
  ``run_pdf_to_xhs_in_batches.py`` -> ``build_portal_translated_reports.py`` ->
  ``push_portal_translated_to_wechat_drafts.py`` pipeline. They are NOT meant to be
  committed or kept long term (write them under a git-ignored output dir).
- The *original PDF link* is archived permanently to a JSONL file in the repo so we
  always have a record of where each report came from, even after the PDF is deleted.
- A seen-state file is used to deduplicate, so the same report is never processed
  twice across daily runs. Recency (``--since-days``) only decides what is *fresh*;
  the seen-state is what guarantees *no reprocessing*.

Each institution is isolated: a failure fetching one source never aborts the others.

Output written to ``--output-dir``:
    <token>_<title>.pdf            transient PDFs for the downstream pipeline
    institution_run_manifest.json  per-run summary (downloaded + skipped + errors)

Persistent state (committed by the workflow, NOT the PDFs):
    institution_feeds/institution_pdf_archive.jsonl   long-term link archive
    institution_feeds/seen_state.json                 dedup state

Run:
    python scripts/fetch_institution_latest_pdfs.py \
        --output-dir _institution_latest_pdfs \
        --date 260625 \
        --since-days 1
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.entities import name2codepoint
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urljoin, urlsplit

import requests

from institution_research_rss import parse_research_feed, validate_research_pdf_url, wipo_pdf_candidates
from adb_pending_intake import AdbIntake
from institution_pending_intake import PendingIntake
from institution_verified_originals import VerifiedOriginalError, VerifiedOriginals
from institution_admitted_originals import AdmittedOriginalError, AdmittedOriginals

try:  # Optional: impersonate a real Chrome TLS/HTTP2 fingerprint to pass WAFs (IMF).
    from curl_cffi import requests as cffi_requests  # type: ignore
    _HAS_CFFI = True
except Exception:  # noqa: BLE001
    cffi_requests = None  # type: ignore
    _HAS_CFFI = False

# curl_cffi impersonation target; "chrome" maps to a recent Chrome fingerprint.
CFFI_IMPERSONATE = "chrome"

# A browser-like User-Agent. Several of these sites (notably RAND and Brookings)
# reject the default python-requests UA with HTTP 403.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def source_request_headers(user_agent: str = DEFAULT_USER_AGENT) -> dict[str, str]:
    """Ordinary source request headers shared by ingestion and exact verification."""
    return {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }


HTTP_RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}
HTTP_MAX_ATTEMPTS = 3
HTTP_RETRY_BASE_SECONDS = 2.0
HTTP_RETRY_MAX_SECONDS = 15.0
DDG_ROUTE_TIMEOUT_SECONDS = 25
DDG_SEARCH_ENDPOINTS = (
    ("html", "https://html.duckduckgo.com/html/"),
)
IMF_PROXY_TEST_URL = "https://www.imf.org/en/Publications"

# Anchor hrefs that look like a downloadable document.
PDF_HREF_RE = re.compile(r'(?:href|data-href|content)=["\']([^"\']+?\.(?:pdf|ashx)[^"\']*)["\']', re.I)


# ------------------------------------------------------------------
# Per-institution configuration.
#
# kind:
#   "rss"           -> fetch the feed(s), then resolve each item's PDF.
#   "worldbank_api" -> query the WDS JSON API (gives a direct pdfurl).
# pdf:
#   "scrape"        -> open the item's landing page and look for a PDF link.
#   "swap_htm_pdf"  -> derive the PDF by swapping the .htm(l) suffix for .pdf.
#   "bis_publication" -> legacy PDF URL, or the main download on a BIS page.
#   "direct"        -> the item already carries a direct PDF url.
#
# To enable/disable a source or add a feed, edit this dict. ``include`` is an
# optional regex the item link must match (used to keep only real reports).
# ------------------------------------------------------------------
INSTITUTIONS: dict[str, dict[str, Any]] = {
    "imf": {
        "name_en": "IMF",
        "name_cn": "国际货币基金组织",
        "token": "IMF",
        # IMF's site is a JS app behind Akamai (RSS is gone; the WAF blocks plain
        # requests by TLS fingerprint). Its publications search is powered by Coveo,
        # which is a separate, non-WAF host we can query directly. Resolve PDFs from
        # Coveo's cached HTML preview first; use the IMF landing page only as fallback.
        "impersonate": True,
        "kind": "coveo_api",
        "pdf": "scrape",
        "coveo_url": "https://imfproduction561s308u.org.coveo.com/rest/search/v2?organizationId=imfproduction561s308u",
        "coveo_organization_id": "imfproduction561s308u",
        # Public, browser-exposed Coveo search key. Static/long-lived; if IMF ever
        # rotates it, override via the IMF_COVEO_TOKEN env var (no code change needed).
        "coveo_token": "xx742a6c66-f427-4f5a-ae1e-770dc7264e8a",
        # Advanced query: English publications only. "PUBS" covers working papers,
        # country reports, selected issues, FSAPs, Article IV, etc. To narrow (e.g.
        # only working papers) tighten this @imfcontenttype filter.
        "coveo_aq": '(@imflanguage=="ENG") AND (@syslanguage=="ENGLISH") AND (@imfcontenttype=="PUBS")',
        # GitHub-hosted runner IPs can fetch Coveo but IMF's Akamai landing and
        # media endpoints often return 403; route both resolution and download
        # requests through a proxy validated against the IMF origin.
        "use_proxy": True,
        "proxy_test_url": IMF_PROXY_TEST_URL,
        # A zero-output run is only trustworthy when this source is healthy.
        "required_for_clean_zero": True,
    },
    "bis": {
        "name_en": "BIS",
        "name_cn": "国际清算银行",
        "token": "BIS",
        "kind": "rss",
        "pdf": "bis_publication",
        # BIS intermittently serves a 200 response containing a bot/challenge
        # shell to plain requests. Use the same browser-fingerprint transport as
        # the other WAF-sensitive sources for landing pages and PDFs.
        "impersonate": True,
        "feeds": [
            # The current official /rss directory lists this as "Research papers".
            # wppubls, bcbspubls and cgfs_publs were retired in the 2026 redesign.
            "https://www.bis.org/doclist/bis_fsi_publs.rss",
        ],
        # Keep both the new publication slugs and the legacy report URLs, while
        # excluding navigation pages, speeches and other hosts.
        "include": r"^https?://(?:www\.)?bis\.org/(?:publications/[^/?#]+/?|(?:\w+/)?publ/(?:[^/?#]+/)*[^/?#]+\.html?)(?:[?#].*)?$",
        "require_pdf": True,
        "required_for_clean_zero": True,
    },
    "worldbank": {
        "name_en": "World Bank",
        "name_cn": "世界银行",
        "token": "WorldBank",
        "kind": "worldbank_api",
        "pdf": "direct",
        "api_base": "https://search.worldbank.org/api/v3/wds",
        # WDS v3 returns current publication dates, so the normal freshness window
        # applies. The retired v2 endpoint had gone stale at March 2025.
        "recency_filter": True,
        "params": {
            "format": "json",
            "sort": "docdt",
            "order": "desc",
            "fl": "docdt,display_title,docna,pdfurl,url,docty,guid",
            # Substantive research reports, not loan / project agreements.
            "docty_exact": "Policy Research Working Paper",
        },
        "required_for_clean_zero": True,
    },
    "oecd": {
        "name_en": "OECD",
        "name_cn": "经合组织",
        "token": "OECD",
        # Crossref distributes the publisher's DOI, publication date and
        # canonical English landing URL. Keep the featured list as a fallback.
        "kind": "oecd_crossref",
        "pdf": "scrape",
        "plain_session": True,
        "required_for_clean_zero": True,
        "require_pdf": True,
        "listing_urls": [
            "https://www.oecd.org/en/publications.html",
        ],
        # Real publications look like /en/publications/<slug>_<id>-en.html; the
        # trailing _<id> distinguishes them from nav pages.
        "item_link_pattern": r"oecd\.org/en/publications/[a-z0-9][a-z0-9-]*_[a-z0-9-]+\.html",
    },
    "adb": {
        "name_en": "ADB",
        "name_cn": "亚洲开发银行",
        "token": "ADB",
        # The publisher serves RSS, report pages and original files to ordinary
        # HTTP clients. A simulated browser request currently receives 403.
        "kind": "rss",
        "pdf": "scrape",
        "plain_session": True,
        "required_for_clean_zero": True,
        "require_pdf": True,
        "feeds": [
            "https://www.adb.org/rss/publications",
        ],
        "include": r"adb\.org/(?:adbi/)?publications/",
    },
    "wef": {
        "name_en": "World Economic Forum",
        "name_cn": "世界经济论坛",
        "token": "WEF",
        # weforum.org 403s plain requests but accepts the Chrome fingerprint. The
        # publications listing is server-rendered; report pages link PDFs on
        # reports.weforum.org/docs/.
        "kind": "html_listing",
        "pdf": "scrape",
        "impersonate": True,
        "recency_filter": False,
        "listing_urls": [
            "https://www.weforum.org/publications/",
        ],
        "item_link_pattern": r"weforum\.org/publications/(?!series\b)[a-z0-9-]+/?$",
    },
    "unctad": {
        "name_en": "UNCTAD",
        "name_cn": "联合国贸发会议",
        "token": "UNCTAD",
        # Server-rendered Drupal listing; publication pages link PDFs under
        # unctad.org/system/files/.
        "kind": "html_listing",
        "pdf": "scrape",
        "recency_filter": False,
        "listing_urls": [
            "https://unctad.org/publications",
        ],
        "item_link_pattern": r"unctad\.org/publication/[a-z0-9-]+$",
        # Every UNCTAD page links the generic "UNCTAD at a glance" brochure;
        # never mistake it for the publication's own PDF.
        "pdf_exclude": r"at-a-glance",
    },
    "wto": {
        "name_en": "WTO",
        "name_cn": "世界贸易组织",
        "token": "WTO",
        # The WTO has no publications feed (library/rss/latest_pubs_e.xml is a
        # dead HTML page), so use the news feed: report launches carry a PDF on
        # the news page, plain announcements are skipped as no_pdf.
        "kind": "rss",
        "pdf": "scrape",
        "feeds": [
            "https://www.wto.org/library/rss/latest_news_e.xml",
        ],
        "include": r"wto\.org/english/news_e/",
    },
    "bruegel": {
        "name_en": "Bruegel",
        "name_cn": "布鲁盖尔研究所",
        "token": "Bruegel",
        # Cloudflare blocks GitHub-hosted runner IPs outright (every fingerprint
        # 403s), so this source needs the VPS proxy on CI; fingerprint alone is
        # enough from residential IPs.
        "kind": "rss",
        "pdf": "scrape",
        "impersonate": True,
        "impersonate_profile": "firefox135",
        "use_proxy": True,
        "feeds": [
            "https://www.bruegel.org/feed/publications-feed.xml",
        ],
        # Keep report-style pieces (which carry PDFs); datasets / events / web
        # commentary are skipped.
        "include": r"bruegel\.org/(?:working-paper|policy-brief|blueprint|essay|report)",
    },
    "wipo": {
        "name_en": "WIPO", "name_cn": "世界知识产权组织", "token": "WIPO",
        "kind": "rss", "research_feed": "wipo", "pdf": "scrape", "plain_session": True,
        "feeds": ["https://www.wipo.int/rss/publications.xml"],
        "required_for_clean_zero": True, "require_pdf": True,
    },
    "ecb": {
        "name_en": "ECB", "name_cn": "欧洲央行", "token": "ECB",
        "kind": "rss", "research_feed": "ecb", "pdf": "direct", "plain_session": True,
        "feeds": ["https://www.ecb.europa.eu/rss/wppub.html"],
        "required_for_clean_zero": True, "require_pdf": True,
    },
    "rand": {
        "name_en": "RAND",
        "name_cn": "兰德公司",
        "token": "RAND",
        "kind": "rss",
        "pdf": "scrape",
        "feeds": [
            "https://www.rand.org/pubs/new.xml",
        ],
        # RAND research_reports / perspectives carry a free PDF; external_publications
        # usually point to paywalled journals, so skip those.
        "include": r"rand\.org/pubs/(?:research_reports|perspectives|commentary|tools)/",
    },
    "brookings": {
        "name_en": "Brookings",
        "name_cn": "布鲁金斯学会",
        "token": "Brookings",
        # Brookings has disabled its RSS feed (/feed/ returns the HTML homepage), so
        # scrape the research listing page for article links, then resolve each PDF.
        # Most articles are web-only commentary; those without a PDF are skipped, so
        # this naturally keeps only the report-style posts.
        "kind": "html_listing",
        "pdf": "scrape",
        # Listing pages carry no reliable per-item dates; rely on seen-dedup instead.
        "recency_filter": False,
        "listing_urls": [
            "https://www.brookings.edu/research/",
        ],
        "item_link_pattern": r"https://www\.brookings\.edu/articles/[a-z0-9-]+/",
    },
    # MBB strategy consultancies. Their sites are JS apps behind Akamai/Cloudflare
    # (Bain is fully Cloudflare-challenged), so we don't scrape them directly. Instead
    # we discover their published PDFs via DuckDuckGo (site:<domain> filetype:pdf) and
    # download from the asset/CDN hosts, which are not bot-walled. df=m biases toward
    # recent; seen-dedup guarantees no report is processed twice.
    "mckinsey": {
        "name_en": "McKinsey",
        "name_cn": "麦肯锡",
        "token": "McKinsey",
        "kind": "ddg_search",
        "pdf": "direct",
        "impersonate": True,
        # DDG results have no date and therefore bypass the normal cutoff; the
        # official fallback does provide dates, so this prevents an outage from
        # backfilling months-old store reports as today's discoveries.
        "recency_filter": True,
        "query": "site:mckinsey.com filetype:pdf",
        # Independent fallback when DuckDuckGo is unavailable or challenges the
        # runner. This official page exposes direct report downloads and dates.
        "fallback_pdf_listing_urls": [
            "https://www.mckinsey.com/featured-insights/insights-store",
        ],
        # DDG is relevance-ranked; keep only reports whose URL/title mentions the
        # current or previous year so old evergreen reports are excluded.
        "recent_years": 2,
        "required_for_clean_zero": True,
    },
    "bain": {
        "name_en": "Bain",
        "name_cn": "贝恩",
        "token": "Bain",
        "kind": "ddg_search",
        "pdf": "direct",
        "impersonate": True,
        "recency_filter": False,
        "query": "site:bain.com filetype:pdf",
    },
    "bcg": {
        "name_en": "BCG",
        "name_cn": "波士顿咨询",
        "token": "BCG",
        # BCG's publication list is JS-rendered and DuckDuckGo discovery is flaky, but
        # its sitemap exposes every publication URL and the pages link to downloadable
        # PDFs (web-assets / media-publications hosts). Sort by modification time
        # for discovery; an explicit older publication URL year is checked later.
        "kind": "sitemap",
        "pdf": "scrape",
        "impersonate": True,
        "recency_filter": False,
        "sitemap_urls": ["https://www.bcg.com/sitemap.xml"],
        "child_filter": r"content|latest",
        "include": r"bcg\.com/publications/",
        "sitemap_scan_limit": 40,
        # Bound discovery to recently modified pages. This is not publication age.
        "sitemap_max_age_days": 120,
        "required_for_clean_zero": True,
    },
}
# Public sources selected by --institutions all. Ordered by priority: when
# --max-total binds, earlier sources keep their quota. RAND and Brookings are
# deliberately NOT here (topics too politically sensitive for the WeChat
# account); they remain in INSTITUTIONS for explicit --institutions runs.
DEFAULT_PUBLIC_INSTITUTION_KEYS = [
    "imf", "worldbank", "bis", "oecd", "adb", "wef", "unctad", "wto", "bruegel", "wipo", "ecb",
]


def edition_institutions(keys: Iterable[str], edition_day: date) -> list[str]:
    # These two publishers enter the regular selection with the Dec 2 Shanghai edition.
    if edition_day < date(2026, 12, 2):
        return [key for key in keys if key not in {"wipo", "ecb"}]
    return list(keys)


def shanghai_day() -> date:
    return datetime.now(timezone(timedelta(hours=8))).date()


def log(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"[WARN] {message}", flush=True)


def github_warning(message: str) -> None:
    """Add a visible Actions annotation without aborting the other sources."""
    warn(message)
    if os.getenv("GITHUB_ACTIONS", "").lower() == "true":
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::warning::{escaped}", flush=True)


def write_source_health_summary(source_checks: list[dict[str, Any]]) -> None:
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    status_label = {"ok": "OK", "degraded": "DEGRADED", "empty": "EMPTY", "error": "ERROR", "resumed": "RESUMED"}
    lines = [
        "## Institution source health",
        "",
        "| Source | Status | Items checked | New PDFs | Detail |",
        "|---|---:|---:|---:|---|",
    ]
    for check in source_checks:
        detail = str(check.get("error", "")).replace("|", "\\|").replace("\n", " ")[:240]
        lines.append(
            f"| {check['institution']} | {status_label.get(check['status'], check['status'])} "
            f"| {check.get('item_count', 0)} | {check.get('new_pdf_count', 0)} | {detail} |"
        )
    for check in source_checks:
        if check.get("admitted_resume_count", 0):
            lines.append(f"- {check['institution']}: {check['admitted_resume_count']} admitted original(s) resumed; "
                         f"{check['live_download_attempted']} live source download attempt(s). "
                         "Prior official receipts establish the restored bytes; no fresh HTTP success is claimed.")
        if check.get("verified_original_recovery_count", 0):
            lines.append(f"- {check['institution']}: {check['verified_original_recovery_count']} reviewed original(s) "
                         "recovered from private cache. Live PDF access remains unverified.")
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def write_github_output(key: str, value: str) -> None:
    output_path = os.getenv("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as f:
        f.write(f"{key}={str(value).replace(chr(10), ' ')}\n")


# ------------------------------------------------------------------
# Small helpers
# ------------------------------------------------------------------

def slug(value: str, limit: int = 60) -> str:
    value = re.sub(r"\.(pdf|ashx|html?)$", "", value.strip(), flags=re.IGNORECASE)
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")
    return value[:limit] or "report"


def short_hash(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]


def recovered_publication_key(institution: str, source_page: str, published: str, filename_hash: str) -> str:
    identity = json.dumps([institution, source_page, published, filename_hash], ensure_ascii=False)
    return "recovered-publication:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def local_tag(tag: str) -> str:
    """Strip the XML namespace so RSS / RDF / Atom can share one parser."""
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_date(value: str) -> datetime | None:
    value = (value or "").strip()
    if not value:
        return None
    # RFC 822 (RSS pubDate), e.g. "Tue, 24 Jun 2026 09:00:00 GMT"
    try:
        dt = parsedate_to_datetime(value)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    # ISO 8601 (Atom / dc:date / World Bank docdt), tolerate a trailing Z.
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%Y/%m/%d", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def is_pdf_bytes(data: bytes) -> bool:
    # Some servers emit a small BOM / whitespace before the signature.
    return b"%PDF-" in data[:1024]


# ------------------------------------------------------------------
# Optional VPS proxy for sources whose WAF blocks GitHub runner IPs.
#
# Same subscription format as bbg-show: PROXY_SUBSCRIPTION_URL points at a
# (possibly base64-wrapped) node list; only curl-compatible nodes are used
# (https:// entries whose payload base64-decodes to user:pass@host:port,
# plain http://, and socks5:// which curl needs as socks5h://). Sources opt
# in with "use_proxy": True; everything else keeps fetching directly.
# ------------------------------------------------------------------

PROXY_TEST_URL = "https://www.gstatic.com/generate_204"


def _b64_text(value: str) -> str | None:
    import base64
    stripped = value.strip()
    try:
        return base64.b64decode(stripped + "=" * (-len(stripped) % 4)).decode("utf-8")
    except Exception:  # noqa: BLE001
        return None


def _normalize_proxy_node(node: str) -> str | None:
    node = node.split("#", 1)[0].strip()  # drop display label
    if node.startswith("https://"):
        decoded = _b64_text(node[len("https://"):])
        if decoded and "@" in decoded:
            return "https://" + decoded.split("/", 1)[0]
        return node
    if node.startswith("socks5://"):
        return "socks5h://" + node[len("socks5://"):]
    if node.startswith(("http://", "socks5h://")):
        return node
    return None  # vmess/anytls/... not curl-compatible


def mask_proxy(proxy: str) -> str:
    # Endpoint names can identify a subscription too; never log hosts or labels.
    scheme = proxy.split(":", 1)[0].lower()
    return f"{scheme if scheme in {'http', 'https', 'socks5', 'socks5h'} else 'proxy'}://[redacted]"


def _subscription_message(message: str, *, warning: bool = False) -> None:
    """Publish only caller-controlled, redacted diagnostics to the Actions UI."""
    (github_warning if warning else log)(message)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with Path(summary).open("a", encoding="utf-8") as stream:
                stream.write(f"- {message}\n")
        except OSError:
            warn("Could not append proxy subscription status to Actions summary")


def _subscription_expired(headers: Any) -> bool:
    """Only an explicit valid expiry may prevent use of a subscription body."""
    userinfo = next((str(value) for key, value in headers.items()
                     if str(key).lower() == "subscription-userinfo"), "")
    if not userinfo:
        _subscription_message("Proxy subscription: expiry unknown (Subscription-Userinfo absent). Node validation remains required.")
        return False
    values = re.findall(r"(?:^|;)\s*expire\s*=\s*([^;]*)", userinfo, re.I)
    if len(userinfo) > 4096 or len(values) != 1 or not re.fullmatch(r"[0-9]{1,12}", values[0].strip()):
        _subscription_message("Proxy subscription: expiry unknown (invalid or missing expire metadata). Node validation remains required.")
        return False
    expires = int(values[0])
    if expires == 0:
        _subscription_message("Proxy subscription: expiry unknown (no expiration advertised, expire=0). Node validation remains required.")
        return False
    try:
        expiry = datetime.fromtimestamp(expires, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        _subscription_message("Proxy subscription: expiry unknown (invalid expire timestamp). Node validation remains required.")
        return False
    remaining = expires - time.time()
    date = expiry.strftime("%Y-%m-%d %H:%M UTC")
    if remaining <= 0:
        _subscription_message(
            f"Proxy subscription expired at {date}; skipping its node probes. "
            "Renew or replace the repository PROXY_SUBSCRIPTION_URL secret. "
            "Direct source fetching remains enabled; source health still requires real downloads.",
            warning=True,
        )
        return True
    if remaining <= 7 * 86400:
        _subscription_message(
            f"Proxy subscription expires within 7 days ({date}); renew or replace "
            "the repository PROXY_SUBSCRIPTION_URL secret before that time.",
            warning=True,
        )
    else:
        _subscription_message(f"Proxy subscription expires at {date} (more than 7 days remaining). Node validation remains required.")
    return False


def _proxy_failure_category(exc: Exception) -> str:
    """Inspect library errors internally, but emit only this fixed vocabulary."""
    detail = str(exc).lower()
    code = getattr(exc, "code", None)
    if code == 67 or any(marker in detail for marker in (
        "user was rejected", "user rejected", "authentication failed", "auth failed",
        "proxy authentication required", "no authentication method was acceptable",
        "socks5 authentication", "response 407", "http 407",
    )):
        return "authentication_rejected"
    if code == 97:
        return "proxy_handshake_failed"
    if code in {5, 6, 7, 28, 35, 52, 55, 56, 60} or isinstance(exc, requests.exceptions.ConnectionError):
        return "connection_failed"
    if isinstance(exc, (requests.exceptions.Timeout, TimeoutError, subprocess.TimeoutExpired)):
        return "connection_timeout"
    return "request_failed"


def _curl_final_headers(raw: str) -> dict[str, str]:
    """Read only the last HTTP response after redirects/proxy CONNECT headers."""
    headers: dict[str, str] = {}
    for line in raw.splitlines():
        if line.upper().startswith("HTTP/"):
            headers = {}
        elif ":" in line:
            name, value = line.split(":", 1)
            if name.lower().strip() == "subscription-userinfo":
                # Duplicate expiry headers are ambiguous and therefore unknown.
                key = "subscription-userinfo"
                headers[key] = headers[key] + ";" + value.strip() if key in headers else value.strip()
    return headers


def _fetch_subscription(url: str, timeout: int) -> str | None:
    """The subscription host is picky about clients; try several fetch methods."""
    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": DEFAULT_USER_AGENT})
        resp.raise_for_status()
        if _subscription_expired(resp.headers):
            return None
        return resp.text.strip()
    except Exception as exc:  # noqa: BLE001
        warn(f"subscription via requests failed: {_proxy_failure_category(exc)}")
    try:  # plain curl CLI is what bbg-show uses successfully
        with tempfile.TemporaryDirectory(prefix="institution-subscription-") as temporary:
            header_path = Path(temporary) / "headers"
            out = subprocess.run(
                ["curl", "--location", "--fail", "--silent", "--show-error",
                 "--dump-header", str(header_path), url],
                capture_output=True, text=True, timeout=90,
            )
            if out.returncode == 0 and out.stdout.strip():
                raw_headers = header_path.read_text(encoding="utf-8", errors="replace") if header_path.exists() else ""
                if _subscription_expired(_curl_final_headers(raw_headers)):
                    return None
                return out.stdout.strip()
            warn(f"subscription via curl failed: exit_{out.returncode}")
    except Exception as exc:  # noqa: BLE001
        warn(f"subscription via curl failed: {_proxy_failure_category(exc)}")
    if _HAS_CFFI:
        try:
            resp = cffi_requests.get(url, timeout=timeout, impersonate=CFFI_IMPERSONATE)
            if resp.status_code < 400 and resp.text.strip():
                if _subscription_expired(resp.headers):
                    return None
                return resp.text.strip()
            warn(f"subscription via curl_cffi failed: http_{resp.status_code}")
        except Exception as exc:  # noqa: BLE001
            warn(f"subscription via curl_cffi failed: {_proxy_failure_category(exc)}")
    _subscription_message("Proxy subscription could not be retrieved; expiry unknown. Direct source fetching remains enabled.", warning=True)
    return None


def resolve_working_proxy(
    subscription_url: str,
    timeout: int,
    test_url: str = PROXY_TEST_URL,
) -> str | None:
    """Return the first proxy node that reaches the source-specific test URL.

    Validating the actual WAF-protected origin rotates past nodes that have
    general connectivity but are still blocked by that origin.
    """
    body = _fetch_subscription(subscription_url, timeout)
    if not body:
        return None
    if "://" not in body.splitlines()[0]:
        body = _b64_text(body) or body
    candidates = [p for p in (_normalize_proxy_node(l) for l in body.splitlines() if l.strip()) if p]
    log(f"proxy subscription: {len(candidates)} curl-compatible node(s)")
    # Bound the health check so a subscription full of dead nodes cannot stall
    # the whole run: at most 10 nodes, 10s each.
    failures: dict[str, int] = {}
    for index, proxy in enumerate(candidates[:10], start=1):
        if not _HAS_CFFI:
            break
        try:
            resp = cffi_requests.get(
                test_url, timeout=min(max(timeout, 1), 10), impersonate=CFFI_IMPERSONATE,
                proxies={"http": proxy, "https": proxy},
            )
            if 200 <= resp.status_code < 400:
                _subscription_message("Proxy node validated against the source endpoint; source downloads are still checked separately.")
                return proxy
            category = "authentication_rejected" if resp.status_code == 407 else "source_rejected"
            warn(f"proxy node {index}: {category} (http_{resp.status_code})")
        except Exception as exc:  # noqa: BLE001
            category = _proxy_failure_category(exc)
            warn(f"proxy node {index}: {category}")
        failures[category] = failures.get(category, 0) + 1
    warn("no working proxy node found in subscription")
    reason = ", ".join(f"{key}={value}" for key, value in sorted(failures.items())) or "no compatible node/client"
    _subscription_message(f"No validated proxy route ({reason}). Direct source fetching remains enabled; source health remains enforced.", warning=True)
    return None


# ------------------------------------------------------------------
# Feed parsing (RSS 2.0, RSS 1.0/RDF, Atom)
# ------------------------------------------------------------------

def _sanitize_xml_entities(content: bytes) -> bytes:
    """Neutralize undefined named HTML entities so strict XML parsing succeeds.

    Real-world feeds (notably the Brookings WordPress feed) break strict XML in a
    few ways: undefined named entities like ``&nbsp;``, bare ``&`` that do not start
    a valid entity, and stray control characters. Fix all three: strip illegal
    control chars, escape bare ampersands, then convert known named entities to
    numeric refs (dropping unknown ones) while leaving the five XML built-ins alone.
    """
    text = content.decode("utf-8", errors="replace")
    # Drop control characters that are illegal in XML 1.0 (keep tab/newline/CR).
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    # Escape bare ampersands that do not begin a valid entity reference.
    text = re.sub(r"&(?!#[0-9]+;|#x[0-9a-fA-F]+;|[A-Za-z][A-Za-z0-9]*;)", "&amp;", text)

    def repl(match: "re.Match[str]") -> str:
        name = match.group(1)
        if name in ("amp", "lt", "gt", "quot", "apos"):
            return match.group(0)
        codepoint = name2codepoint.get(name)
        return f"&#{codepoint};" if codepoint is not None else ""

    return re.sub(r"&([A-Za-z][A-Za-z0-9]*);", repl, text).encode("utf-8")


def _first_tag_text(body: str, tag: str) -> str:
    """Pull the inner text of the first <tag>...</tag> (any namespace) from a blob."""
    match = re.search(rf"<(?:\w+:)?{tag}\b[^>]*>(.*?)</(?:\w+:)?{tag}>", body, re.I | re.S)
    if not match:
        return ""
    value = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", match.group(1), flags=re.S)
    value = re.sub(r"<[^>]+>", " ", value)  # strip any nested HTML tags
    return html.unescape(value).strip()


def _regex_extract_items(content: bytes) -> list[dict[str, str]]:
    """Last-resort parser for feeds that are not well-formed XML at all.

    Some feeds embed raw, unbalanced HTML (mismatched tags) that no amount of
    entity fixing will make XML-valid. We do not need the full document tree, only
    each item's title/link/guid/date, so extract those by pattern from each
    <item>/<entry> block. This is lenient by design.
    """
    text = content.decode("utf-8", errors="replace")
    results: list[dict[str, str]] = []
    for tag, body in re.findall(r"<(item|entry)\b[^>]*>(.*?)</\1>", text, re.I | re.S):
        link = _first_tag_text(body, "link")
        if not link:
            href = re.search(r"<link\b[^>]*\bhref=[\"']([^\"']+)[\"']", body, re.I)
            link = html.unescape(href.group(1)) if href else ""
        date = (
            _first_tag_text(body, "pubDate")
            or _first_tag_text(body, "date")
            or _first_tag_text(body, "published")
            or _first_tag_text(body, "updated")
        )
        results.append({
            "title": _first_tag_text(body, "title"),
            "link": link,
            "guid": _first_tag_text(body, "guid") or _first_tag_text(body, "id") or link,
            "date": date,
        })
    return results


def parse_feed(content: bytes) -> list[dict[str, str]]:
    """Return a list of {title, link, guid, date} from any RSS/RDF/Atom feed."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        try:
            root = ET.fromstring(_sanitize_xml_entities(content))
        except ET.ParseError:
            return _regex_extract_items(content)
    entries = [el for el in root.iter() if local_tag(el.tag) in {"item", "entry"}]
    results: list[dict[str, str]] = []
    for entry in entries:
        title = ""
        link = ""
        guid = ""
        date = ""
        atom_links: list[tuple[str, str, str]] = []
        for child in entry:
            tag = local_tag(child.tag)
            text = (child.text or "").strip()
            if tag == "title" and not title:
                title = html.unescape(text)
            elif tag == "link":
                href = child.get("href")
                if href:  # Atom: link is an element with attributes
                    rel = (child.get("rel") or "alternate").lower()
                    typ = (child.get("type") or "").lower()
                    atom_links.append((rel, typ, href))
                elif text and not link:  # RSS / RDF: link is plain text
                    link = text
            elif tag in {"guid", "id"} and not guid:
                guid = text
            elif tag in {"pubdate", "date", "published", "updated"} and not date:
                date = text
        if not link and atom_links:
            link = next(
                (h for rel, typ, h in atom_links if rel == "alternate" and ("html" in typ or not typ)),
                atom_links[0][2],
            )
        results.append({
            "title": title,
            "link": link,
            "guid": guid or link,
            "date": date,
        })
    return results


# ------------------------------------------------------------------
# Item collection per institution
# ------------------------------------------------------------------

def _http_retry_delay(attempt: int, response: Any | None = None) -> float:
    delay = HTTP_RETRY_BASE_SECONDS * (2 ** max(0, attempt - 1))
    if response is not None:
        retry_after = str(getattr(response, "headers", {}).get("Retry-After", "")).strip()
        try:
            delay = max(delay, float(retry_after))
        except (TypeError, ValueError):
            pass
    return min(HTTP_RETRY_MAX_SECONDS, delay)


def _is_transient_get_error(exc: Exception) -> bool:
    if isinstance(
        exc,
        (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    ):
        return True
    return type(exc).__module__.startswith("curl_cffi")


def _request_with_retry(
    url: str,
    request_call: Callable[[], Any],
    max_attempts: int,
) -> Any:
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        try:
            response = request_call()
        except Exception as exc:  # noqa: BLE001 - curl_cffi uses its own exception classes
            if not _is_transient_get_error(exc) or attempt >= attempts:
                raise
            delay = _http_retry_delay(attempt)
            warn(
                f"transient HTTP error for {url} on attempt {attempt}/{attempts} "
                f"({type(exc).__name__}); retrying in {delay:g}s"
            )
            time.sleep(delay)
            continue

        status_code = int(getattr(response, "status_code", 200))
        if status_code == 429 and urlsplit(url).hostname == "www.adb.org":
            return response
        if status_code not in HTTP_RETRYABLE_STATUSES or attempt >= attempts:
            return response
        delay = _http_retry_delay(attempt, response)
        warn(
            f"retryable HTTP {status_code} for {url} on attempt {attempt}/{attempts}; "
            f"retrying in {delay:g}s"
        )
        close = getattr(response, "close", None)
        if callable(close):
            close()
        time.sleep(delay)
    raise RuntimeError(f"HTTP retry loop ended unexpectedly: {url}")


def http_get(
    session: requests.Session,
    url: str,
    timeout: int,
    impersonate: bool = False,
    stream: bool = False,
    profile: str | None = None,
    proxy: str | None = None,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    max_attempts: int = HTTP_MAX_ATTEMPTS,
):
    """GET via curl_cffi (browser fingerprint) when impersonate is requested and the
    library is installed; otherwise via the shared requests session. The returned
    object exposes .status_code/.headers/.content/.text/.raise_for_status like requests.
    ``profile`` overrides the default Chrome fingerprint (e.g. OECD only accepts
    Firefox); ``proxy`` routes the impersonated request through a VPS node.
    """
    def request_call() -> Any:
        if impersonate and _HAS_CFFI:
            return cffi_requests.get(
                url,
                timeout=timeout,
                impersonate=profile or CFFI_IMPERSONATE,
                allow_redirects=True,
                stream=stream,
                proxies={"http": proxy, "https": proxy} if proxy else None,
                params=params,
                headers=headers,
            )
        return session.get(
            url,
            timeout=timeout,
            allow_redirects=True,
            stream=stream,
            params=params,
            headers=headers,
        )

    return _request_with_retry(url, request_call, max_attempts)


def http_post(
    session: requests.Session,
    url: str,
    timeout: int,
    *,
    headers: dict[str, str] | None = None,
    json_payload: dict[str, Any] | None = None,
    max_attempts: int = HTTP_MAX_ATTEMPTS,
) -> Any:
    return _request_with_retry(
        url,
        lambda: session.post(url, headers=headers, json=json_payload, timeout=timeout),
        max_attempts,
    )


def collect_rss_items(cfg: dict[str, Any], session: requests.Session, timeout: int) -> list[dict[str, Any]]:
    include = re.compile(cfg["include"], re.I) if cfg.get("include") else None
    items: list[dict[str, Any]] = []
    seen_guids: set[str] = set()
    for feed_url in cfg["feeds"]:
        try:
            resp = http_get(session, feed_url, timeout, cfg.get("impersonate", False), profile=cfg.get("impersonate_profile"), proxy=cfg.get("_proxy"))
            resp.raise_for_status()
            if cfg.get("research_feed"):
                if resp.url != feed_url:
                    raise ValueError("Research RSS redirected away from its registered feed")
                parsed = parse_research_feed(cfg["research_feed"], resp.content)
            else:
                parsed = parse_feed(resp.content)
        except Exception as exc:  # noqa: BLE001 - isolate feed failures
            warn(f"feed failed: {feed_url}: {exc}")
            continue
        log(f"  feed {feed_url} -> {len(parsed)} items")
        if not parsed:
            try:
                content_type = resp.headers.get("content-type", "")
            except Exception:  # noqa: BLE001
                content_type = ""
            snippet = resp.content[:200].decode("utf-8", "replace").replace("\n", " ").strip()
            log(f"    [debug] 0 items; content-type={content_type!r}; starts: {snippet!r}")
        for entry in parsed:
            link = entry["link"]
            if not link:
                continue
            if include and not include.search(link):
                continue
            guid = entry["guid"]
            if cfg.get("pdf") == "bis_publication":
                guid = bis_publication_guid(link)
            if guid in seen_guids:
                continue
            seen_guids.add(guid)
            items.append({
                "title": entry["title"],
                "source_url": link,
                "guid": guid,
                "date": entry["date"],
                **({"research_topic": entry["research_topic"]} if cfg.get("research_feed") else {}),
                "pdf_candidates": _derive_pdf_candidates(cfg, link),
                "scrape_url": link if cfg.get("pdf") in {"scrape", "bis_publication"} else "",
            })
    return items


def _derive_pdf_candidates(cfg: dict[str, Any], link: str) -> list[str]:
    if cfg.get("pdf") in {"swap_htm_pdf", "bis_publication"}:
        if re.search(r"\.html?(?:[?#]|$)", link, re.I):
            return [re.sub(r"\.html?(\?|#|$)", r".pdf\1", link, flags=re.IGNORECASE)]
        # The 2026 BIS redesign gives working papers, bulletins and FSI insights
        # stable publication slugs whose primary PDF uses the same path plus
        # ``.pdf``. Resolve that deterministic URL before fetching the landing
        # page, which avoids a false "main PDF missing" when BIS returns a 200
        # challenge shell to a runner.
        path = urlsplit(link).path.rstrip("/")
        if re.fullmatch(r"/publications/(?:working-paper|bulletin|fsi-insight)-[a-z0-9][a-z0-9-]*", path, re.I):
            parts = urlsplit(link)
            return [parts._replace(path=path + ".pdf").geturl()]
    if cfg.get("pdf") == "direct":
        return [link]
    return []


def bis_publication_guid(link: str) -> str:
    """Keep the seen-state identity of numbered series through BIS' URL migration."""
    path = urlsplit(link).path.rstrip("/")
    for prefix, legacy in (
        ("working-paper", "publ/work"),
        ("bulletin", "publ/bisbull"),
        ("fsi-insight", "fsi/publ/insights"),
    ):
        match = re.fullmatch(rf"/publications/{prefix}-(\d+)-[^/]+", path, re.I)
        if match:
            return f"https://www.bis.org/{legacy}{match.group(1)}.htm"
    return link


# Public hyperlinks recorded from the publisher's Download PDF controls. They
# only supplement matching dated live registrations within the requested window.
OECD_LINKS_PATH = (Path(__file__).resolve().parents[1] / "institution_feeds" / "reviewed_originals"
                   / "oecd-2026-11-30-publisher-links.json")


def oecd_report_pdf(url: str, publication_id: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc == "www.oecd.org"
            and parsed.path.startswith("/content/dam/oecd/en/publications/")
            and parsed.path.rsplit("/", 1)[-1] == publication_id + ".pdf")


def collect_oecd_items(cfg: dict[str, Any], session: requests.Session, timeout: int, today: str) -> list[dict[str, Any]]:
    params = {"filter": f"prefix:10.1787,until-pub-date:{today},type:report,type:book,type:monograph",
              "rows": 100, "sort": "published", "order": "desc"}
    try:
        response = http_get(session, "https://api.crossref.org/works", timeout, params=params)
        response.raise_for_status()
        rows = response.json()["message"]["items"]
        if not isinstance(rows, list):
            raise ValueError("Invalid Crossref works response")
    except (ValueError, KeyError, TypeError, requests.RequestException) as exc:
        warn(f"OECD Crossref discovery failed: {exc}")
        return collect_html_listing_items(cfg, session, timeout)
    reviewed_links = ({entry["doi"]: entry for entry in json.loads(OECD_LINKS_PATH.read_text(encoding="utf-8"))}
                      if OECD_LINKS_PATH.is_file() else {})
    items = []
    for row in rows:
        doi = re.fullmatch(r"10\.1787/([a-z0-9-]+-en)", str(row.get("DOI", "")))
        page = str(row.get("resource", {}).get("primary", {}).get("URL", ""))
        if not doi or not re.fullmatch(r"https://www\.oecd\.org/en/publications/[a-z0-9-]+_"
                                      + re.escape(doi[1]) + r"\.html", page):
            continue
        title = next(iter(row.get("title") or []), "")
        dates = row.get("published", {}).get("date-parts", [])
        if not title or not dates or len(dates[0]) != 3:
            continue
        year, month, day = dates[0]
        published = datetime(year, month, day).date().isoformat()
        candidates = [link["URL"] for link in row.get("link", [])
                      if oecd_report_pdf(str(link.get("URL", "")), doi[1])]
        reviewed = reviewed_links.get(doi[0])
        if (reviewed and reviewed["source_page_url"] == page and reviewed["published"] == published
                and oecd_report_pdf(reviewed["pdf_url"], doi[1])):
            candidates.append(reviewed["pdf_url"])
        item = dict(title=title, guid=page, source_url=page, date=published,
                    pdf_candidates=list(dict.fromkeys(candidates)), scrape_url=page)
        for partner in row["resource"].get("secondary", []):
            url = str(partner.get("URL", ""))
            if re.fullmatch(r"https://health\.ec\.europa\.eu/[a-z0-9/-]+_en", url):
                item["ec_health_landing"] = url
            if re.fullmatch(r"https://www\.adb\.org/(?:adbi/)?publications/[a-z0-9-]+", url):
                item["adb_copublisher_url"] = url
        items.append(item)
    log(f"  OECD Crossref -> {len(items)} dated English publications")
    return items or collect_html_listing_items(cfg, session, timeout)


def ec_health_report_links(session, url, timeout):
    """Read the English full-report file from a publisher-registered EU page."""
    response = http_get(session, url, timeout)
    response.raise_for_status()
    urls = [urljoin(url, html.unescape(match[1])) for match in PDF_HREF_RE.finditer(response.text)]
    pattern = r"https://health\.ec\.europa\.eu/document/download/[a-fA-F0-9-]+_en\?filename=[a-zA-Z0-9_-]+_rep_en\.pdf"
    return list(dict.fromkeys(link for link in urls if re.fullmatch(pattern, link)))


def pdf_cites_own_oecd_doi(path: Path, page: str) -> bool:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    publication_id = page.rsplit("_", 1)[-1].removesuffix(".html")
    try:
        with path.open("rb") as stream:
            pages = PdfReader(stream).pages
            front_matter = "\n".join(pages[i].extract_text() or "" for i in range(min(5, len(pages))))
    except (PyPdfError, ValueError, OSError):
        return False
    return bool(re.search(r"10\.1787/" + re.escape(publication_id) + r"(?![a-z0-9-])", front_matter, re.I))


def collect_worldbank_items(cfg: dict[str, Any], session: requests.Session, timeout: int, rows: int) -> list[dict[str, Any]]:
    params = dict(cfg["params"])
    params["rows"] = rows
    resp = http_get(session, cfg["api_base"], timeout, params=params)
    resp.raise_for_status()
    data = resp.json()
    documents = data.get("documents", {})
    items: list[dict[str, Any]] = []
    for key, doc in documents.items():
        if not isinstance(doc, dict):
            continue  # e.g. the "facets" entry
        pdf_url = doc.get("pdfurl")
        if not pdf_url:
            continue
        items.append({
            "title": doc.get("display_title") or doc.get("docna") or key,
            "source_url": doc.get("url") or pdf_url,
            "guid": doc.get("guid") or key,
            "date": doc.get("docdt") or "",
            "pdf_candidates": [pdf_url],
            "scrape_url": "",
        })
    log(f"  worldbank api -> {len(items)} docs with pdf")
    return items


def worldbank_download_candidates(candidates: list[str]) -> list[str]:
    """Use the file host shown by the World Bank's Documents & Reports page."""
    urls = []
    for url in candidates:
        # WDS can advertise the document page host for a curated file. The
        # public record's PDF button serves the same path on fileURLDomain.
        file_url = re.sub(r"^https?://documents\.worldbank\.org(?=/curated/[a-z]{2}/[0-9]+/pdf/)",
                          "https://documents1.worldbank.org", url, flags=re.I)
        urls.extend((file_url, url))
    return list(dict.fromkeys(urls))


# ------------------------------------------------------------------
# PDF resolution + download
# ------------------------------------------------------------------

def _title_from_url_slug(url: str) -> str:
    """Fallback title: the last path segment of the landing URL, dashes as spaces."""
    segments = [s for s in urlsplit(url).path.split("/") if s]
    if not segments:
        return ""
    return unquote(segments[-1]).replace("-", " ").replace("_", " ").strip()


def _extract_html_title(html_text: str) -> str:
    """Best-effort article title from an HTML page (og:title, then <title>)."""
    match = re.search(
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        html_text, re.I,
    )
    if not match:
        match = re.search(r"<title>(.*?)</title>", html_text, re.I | re.S)
    if not match:
        return ""
    title = html.unescape(re.sub(r"\s+", " ", match.group(1))).strip()
    return re.sub(r"\s*[|–-]\s*Brookings.*$", "", title).strip()


# Marketing / recruiting / boilerplate PDFs that are not research reports.
NON_REPORT_RE = re.compile(
    r"brochure|fact[\s_-]?sheet|recruit|career|\bmba\b|code[\s_-]?of[\s_-]?conduct|"
    r"modern[\s_-]?slavery|gender[\s_-]?pay|privacy|cookie|terms[\s_-]?of[\s_-]?use|"
    r"who[\s_-]?we[\s_-]?are|media[\s_-]?kit|press[\s_-]?kit",
    re.I,
)


def _parse_ddg_pdfs(text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(target: str, title: str) -> None:
        if not re.search(r"\.pdf(\?|$)", target, re.I) or target in seen:
            return
        seen.add(target)
        if not title:
            title = unquote(Path(urlsplit(target).path).name) or target
        items.append({
            "title": title,
            "source_url": target,
            "guid": target,
            "date": "",
            "pdf_candidates": [target],
            "scrape_url": "",
        })

    # Primary: any anchor whose target (via the uddg= redirect or a direct href)
    # resolves to a PDF. Not tied to DuckDuckGo's CSS class names.
    for match in re.finditer(r'<a\b[^>]*\bhref="([^"]+)"[^>]*>(.*?)</a>', text, re.S | re.I):
        redirect = re.search(r"[?&]uddg=([^&]+)", match.group(1))
        target = unquote(redirect.group(1)) if redirect else html.unescape(match.group(1))
        target = target.split("&rut=")[0]
        add(target, html.unescape(re.sub(r"<[^>]+>", "", match.group(2))).strip())

    # Fallback: bare PDF URLs in the page (handles markup changes), title from filename.
    if not items:
        for raw in re.findall(r'https?(?:%3a%2f%2f|%3A%2F%2F|://)[^\s"\'<>()]+?\.pdf', text, re.I):
            add(unquote(raw), "")
    return items


def _parse_official_download_listing(text: str, base_url: str) -> list[dict[str, Any]]:
    """Parse McKinsey's ``#/download/<encoded PDF>`` report cards."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    pattern = re.compile(
        r'<a\b[^>]*\bhref=["\']([^"\']*#/download/[^"\']+)["\'][^>]*>',
        re.I,
    )
    for match in pattern.finditer(text):
        encoded_target = html.unescape(match.group(1)).split("#/download/", 1)[1]
        target = unquote(encoded_target).strip()
        if target.startswith("//"):
            target = "https:" + target
        else:
            target = urljoin(base_url, target)
        target = requests.utils.requote_uri(target)
        if not re.search(r"\.pdf(?:\?|$)", target, re.I) or target in seen:
            continue
        seen.add(target)

        # Title and publication time precede the download link in each report card.
        card_prefix = text[max(0, match.start() - 5000):match.start()]
        headings = re.findall(r"<h[1-6]\b[^>]*>(.*?)</h[1-6]>", card_prefix, re.I | re.S)
        title = ""
        if headings:
            title = html.unescape(re.sub(r"<[^>]+>", " ", headings[-1]))
            title = re.sub(r"\s+", " ", title).strip()
        if not title:
            title = unquote(Path(urlsplit(target).path).stem).replace("-", " ").strip()
        dates = re.findall(r'<time\b[^>]*\bdatetime=["\']([^"\']+)', card_prefix, re.I)
        published = dates[-1] if dates else ""
        items.append({
            "title": title,
            "source_url": target,
            "guid": target,
            "date": published,
            "pdf_candidates": [target],
            "scrape_url": "",
        })
    return items


def _is_ddg_challenge_response(response: Any) -> bool:
    status_code = int(getattr(response, "status_code", 200))
    body = str(getattr(response, "text", "")).lower()
    return (
        status_code == 202
        or "challenge-form" in body
        or "bots use duckduckgo too" in body
    )


def collect_ddg_items(cfg: dict[str, Any], session: requests.Session, timeout: int, df: str) -> list[dict[str, Any]]:
    """Discover PDFs via DuckDuckGo HTML search (site:<domain> filetype:pdf).

    Bypasses the consultancies' bot walls: we only hit DuckDuckGo and the PDF CDN
    hosts. DDG can time out or return a challenge page, so try independent browser
    and plain transports, then the official report store, before declaring the source
    degraded. Obvious non-reports are filtered out, and seen-dedup keeps each report
    one-time.
    """
    params = {"q": str(cfg["query"])}
    if df:
        params["df"] = df
    headers = {"Referer": "https://duckduckgo.com/", "Accept-Language": "en-US,en;q=0.9"}
    items: list[dict[str, Any]] = []
    route_timeout = max(1, min(int(timeout), DDG_ROUTE_TIMEOUT_SECONDS))
    routes: list[tuple[str, str, bool]] = []
    for endpoint_name, endpoint_url in DDG_SEARCH_ENDPOINTS:
        if _HAS_CFFI:
            routes.append((f"{endpoint_name}/browser", endpoint_url, True))
        routes.append((f"{endpoint_name}/requests", endpoint_url, False))

    def request_route(
        endpoint_url: str,
        use_cffi: bool,
        request_params: dict[str, str] | None,
        request_headers: dict[str, str],
    ) -> Any:
        if use_cffi:
            return cffi_requests.get(
                endpoint_url,
                params=request_params,
                impersonate=CFFI_IMPERSONATE,
                timeout=route_timeout,
                headers=request_headers,
                allow_redirects=True,
            )
        return session.get(
            endpoint_url,
            params=request_params,
            timeout=route_timeout,
            headers=request_headers,
            allow_redirects=True,
        )

    failed_routes: list[str] = []
    empty_routes = 0
    for route_name, endpoint_url, use_cffi in routes:
        try:
            resp = request_route(endpoint_url, use_cffi, params, headers)
            resp.raise_for_status()
            if _is_ddg_challenge_response(resp):
                raise RuntimeError("DuckDuckGo challenge response")
            items = _parse_ddg_pdfs(resp.text)
        except Exception as exc:  # noqa: BLE001 - independent route fallback
            failed_routes.append(f"{route_name}:{type(exc).__name__}")
            warn(f"  ddg route {route_name} failed ({type(exc).__name__}); trying fallback")
            continue
        if items:
            log(f"  ddg discovery route: {route_name}")
            break
        empty_routes += 1
        warn(f"  ddg route {route_name} returned no PDF results; trying fallback")

    if not items:
        listing_headers = {"Accept-Language": "en-US,en;q=0.9"}
        for listing_url in cfg.get("fallback_pdf_listing_urls", []):
            listing_routes = [True, False] if _HAS_CFFI else [False]
            for use_cffi in listing_routes:
                route_name = f"official/{'browser' if use_cffi else 'requests'}"
                try:
                    resp = request_route(listing_url, use_cffi, None, listing_headers)
                    resp.raise_for_status()
                    items = _parse_official_download_listing(resp.text, listing_url)
                except Exception as exc:  # noqa: BLE001 - independent source fallback
                    failed_routes.append(f"{route_name}:{type(exc).__name__}")
                    warn(
                        f"  report discovery route {route_name} failed "
                        f"({type(exc).__name__}); trying fallback"
                    )
                    continue
                if items:
                    log(f"  report discovery route: {route_name}")
                    break
                empty_routes += 1
                warn(f"  report discovery route {route_name} returned no PDF results")
            if items:
                break

    if not items and failed_routes:
        failures = ", ".join(failed_routes)
        raise RuntimeError(f"Report discovery unavailable across all routes ({failures})")

    kept = [it for it in items if not NON_REPORT_RE.search(it["source_url"]) and not NON_REPORT_RE.search(it["title"])]
    # DuckDuckGo ranks by relevance, not date, so without this it would surface old
    # evergreen reports. Keep only items whose URL or title mentions a recent year.
    recent_years = int(cfg.get("recent_years", 0))
    if recent_years:
        years = {str(datetime.now(timezone.utc).year - offset) for offset in range(recent_years)}
        before = len(kept)
        kept = [
            it for it in kept
            if any(
                y in it["source_url"]
                or y in it["title"]
                or str(it.get("date", "")).startswith(y)
                for y in years
            )
        ]
        log(f"  recent-year filter ({'/'.join(sorted(years, reverse=True))}): {before} -> {len(kept)}")
    log(f"  report discovery '{cfg['query']}' -> {len(items)} pdf results, kept {len(kept)}")
    return kept


def collect_sitemap_items(cfg: dict[str, Any], session: requests.Session, timeout: int) -> list[dict[str, Any]]:
    """Collect publication page URLs from a sitemap (following a sitemap index),
    newest first by <lastmod>; each page's PDF is resolved later by the scrape step.

    Used for BCG, whose listing is JS-rendered but whose sitemap exposes every
    publication URL and whose pages link to downloadable PDFs on asset hosts.
    """
    include = re.compile(cfg["include"], re.I) if cfg.get("include") else None
    child_filter = re.compile(cfg["child_filter"], re.I) if cfg.get("child_filter") else None
    impersonate = cfg.get("impersonate", False)
    profile = cfg.get("impersonate_profile")
    proxy = cfg.get("_proxy")
    to_fetch = list(cfg["sitemap_urls"])
    fetched = 0
    entries: list[tuple[str, str]] = []  # (lastmod, loc)
    seen_sm: set[str] = set()
    while to_fetch and fetched < cfg.get("max_sitemaps", 8):
        sm = to_fetch.pop(0)
        if sm in seen_sm:
            continue
        seen_sm.add(sm)
        fetched += 1
        try:
            resp = http_get(session, sm, timeout, impersonate, profile=profile, proxy=proxy)
            resp.raise_for_status()
            text = resp.text
        except Exception as exc:  # noqa: BLE001 - isolate sitemap failures
            warn(f"  sitemap failed {sm}: {exc}")
            continue
        if "<sitemapindex" in text[:1000].lower():
            for loc in re.findall(r"<loc>([^<]+)</loc>", text):
                if not child_filter or child_filter.search(loc):
                    to_fetch.append(html.unescape(loc.strip()))
            continue
        for block in re.findall(r"<url>(.*?)</url>", text, re.S):
            loc_m = re.search(r"<loc>([^<]+)</loc>", block)
            if not loc_m:
                continue
            loc = html.unescape(loc_m.group(1).strip())
            if include and not include.search(loc):
                continue
            lm = re.search(r"<lastmod>([^<]+)</lastmod>", block)
            entries.append((lm.group(1).strip() if lm else "", loc))
    entries.sort(key=lambda e: e[0], reverse=True)  # newest <lastmod> first
    # Bound page discovery by modification time; this alone cannot prove a
    # report was published recently (BCG URL-year evidence is checked in main).
    max_age = int(cfg.get("sitemap_max_age_days", 0))
    if max_age:
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age)
        before = len(entries)
        fresh: list[tuple[str, str]] = []
        for lastmod, loc in entries:
            dt = parse_date(lastmod)
            if dt is not None and dt >= cutoff:
                fresh.append((lastmod, loc))
        entries = fresh
        log(f"  sitemap age filter (<= {max_age}d): {before} -> {len(entries)} recent urls")
    limit = cfg.get("sitemap_scan_limit", 40)
    items = [
        {"title": "", "source_url": loc, "guid": loc, "date": lastmod, "pdf_candidates": [], "scrape_url": loc}
        for lastmod, loc in entries[:limit]
    ]
    log(f"  sitemap -> scanning newest {len(items)} urls")
    return items


def collect_html_listing_items(cfg: dict[str, Any], session: requests.Session, timeout: int) -> list[dict[str, Any]]:
    """Scrape a listing page for article links; each is resolved to a PDF later."""
    pattern = re.compile(cfg["item_link_pattern"], re.I)
    items: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    for url in cfg["listing_urls"]:
        try:
            resp = http_get(session, url, timeout, cfg.get("impersonate", False), profile=cfg.get("impersonate_profile"), proxy=cfg.get("_proxy"))
            resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - isolate listing failures
            warn(f"listing failed: {url}: {exc}")
            continue
        links: list[str] = []
        for match in re.finditer(r'href=["\']([^"\']+)["\']', resp.text):
            full = urljoin(url, html.unescape(match.group(1))).split("#")[0]
            if pattern.search(full) and full not in seen_links:
                seen_links.add(full)
                links.append(full)
        log(f"  listing {url} -> {len(links)} article links")
        for link in links:
            items.append({
                "title": "",
                "source_url": link,
                "guid": link,
                "date": "",
                "pdf_candidates": [],
                "scrape_url": link,
            })
    return items


def _normalize_imf_host(url: str) -> str:
    """Rewrite IMF origin/staging hosts to the public www host."""
    return re.sub(r"https?://(?:origin-www|prd-sitecore[\w.-]*|stg-www)\.imf\.org",
                  "https://www.imf.org", url, flags=re.I)


IMF_SERIES_PDF_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"high level summary technical assistance", re.I), "hls", "hlsea"),
    (re.compile(r"selected issues paper", re.I), "selected-issues-papers", "sipea"),
    (re.compile(r"technical notes? and manuals?", re.I), "tnm", "tnmea"),
    (re.compile(r"staff discussion notes?", re.I), "sdn", "sdnea"),
    (re.compile(r"(?:imf )?how[- ]to notes?", re.I), "howtonotes", "htnea"),
    (re.compile(r"imf notes?", re.I), "imf-notes", "insea"),
    (re.compile(r"policy papers?", re.I), "pp", "ppea"),
    (re.compile(r"working papers?", re.I), "wp", "wpiea"),
    (re.compile(r"technical assistance reports?", re.I), "tar", "tarea"),
)


def derive_imf_pdf_candidates(raw: dict[str, Any]) -> list[str]:
    """Build official IMF media URLs from the series number in Coveo metadata.

    IMF's Akamai landing pages can return 403 even though the public PDF media
    host remains reachable. Coveo exposes stable series identifiers such as
    ``Working Paper No. 2026/153``; most IMF publication families use a
    deterministic media filename derived from that identifier.
    """
    volume = str(raw.get("seriesvolumeno") or "")
    series_value = raw.get("imfseries") or ""
    if isinstance(series_value, (list, tuple)):
        series = " ".join(str(value) for value in series_value)
    else:
        series = str(series_value)
    identity = f"{series} {volume}".strip()
    number_match = re.search(r"\b(20\d{2})\s*/\s*(\d{1,4})\b", volume)
    if not identity or not number_match:
        return []

    year = number_match.group(1)
    number = f"{int(number_match.group(2)):03d}"
    for pattern, path_token, filename_token in IMF_SERIES_PDF_RULES:
        if not pattern.search(identity):
            continue
        stem = (
            "https://www.imf.org/-/media/files/publications/"
            f"{path_token}/{year}/english/{filename_token}{year}{number}"
        )
        # Newly released working papers often use -source-pdf while other IMF
        # families generally use the plain filename. Try both, in likely order.
        if path_token == "wp":
            return [f"{stem}-source-pdf.pdf", f"{stem}.pdf"]
        return [f"{stem}.pdf", f"{stem}-source-pdf.pdf"]
    return []


def collect_coveo_items(cfg: dict[str, Any], session: requests.Session, timeout: int, rows: int) -> list[dict[str, Any]]:
    """Query the IMF Coveo search API for the latest publications (newest first)."""
    token = os.getenv("IMF_COVEO_TOKEN") or cfg["coveo_token"]
    body = {
        "aq": cfg["coveo_aq"],
        "q": "",
        "searchHub": "Search",
        "enableQuerySyntax": False,
        "sortCriteria": "@imfdate descending",
        "numberOfResults": rows,
        "fieldsToInclude": [
            "title", "clickableuri", "imfdate", "imfcontenttype", "permanentid",
            "urihash", "imfseries", "seriesvolumeno",
        ],
    }
    resp = http_post(
        session,
        cfg["coveo_url"],
        timeout,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Origin": "https://www.imf.org",
            "Referer": "https://www.imf.org/",
        },
        json_payload=body,
    )
    resp.raise_for_status()
    data = resp.json()
    items: list[dict[str, Any]] = []
    cfg["_coveo_raw_by_id"] = {}
    for result in data.get("results", []):
        raw = result.get("raw", {})
        landing = raw.get("clickableuri") or result.get("clickUri") or result.get("uri") or ""
        if not landing:
            continue
        landing = _normalize_imf_host(landing)
        # Search results can include Special Features roll-up pages, which are
        # collections rather than individual publications with one report PDF.
        publication_path = urlsplit(landing).path.lower().rstrip("/")
        if "/publications/sprolls/" in publication_path or publication_path == "/en/publications/weo":
            # The WEO root is a collection, not the separately dated issue.
            continue
        epoch_ms = raw.get("imfdate")
        date_iso = ""
        if isinstance(epoch_ms, (int, float)):
            try:
                date_iso = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).isoformat()
            except (ValueError, OSError):
                date_iso = ""
        is_file = bool(re.search(r"\.(pdf|ashx)(\?|$)", landing, re.I))
        pdf_candidates = [landing] if is_file else derive_imf_pdf_candidates(raw)
        unique_id = result.get("uniqueId") or result.get("UniqueId") or ""
        if unique_id:
            cfg["_coveo_raw_by_id"][unique_id] = raw
        items.append({
            "title": result.get("title") or raw.get("title") or landing,
            "source_url": landing,
            "guid": raw.get("permanentid") or raw.get("urihash") or landing,
            "date": date_iso,
            "pdf_candidates": pdf_candidates,
            "scrape_url": "" if is_file else landing,
            "coveo_unique_id": unique_id,
        })
    log(f"  coveo -> {len(items)} publications (total {data.get('totalCount')})")
    return items


def bcg_publication_year(source_url: str) -> int | None:
    """A publisher's explicit URL year; never infer dates from report text."""
    parsed = urlsplit(source_url)
    if parsed.hostname not in {"bcg.com", "www.bcg.com"}:
        return None
    match = re.match(r"^/publications/([1-9][0-9]{3})(?:/|$)", parsed.path)
    return int(match[1]) if match else None


def _bcg_pdf_host_allowed(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and not parsed.username and not parsed.password
                and parsed.port in (None, 443) and parsed.hostname in {
                    "bcg.com", "www.bcg.com", "web-assets.bcg.com", "media-publications.bcg.com"})
    except ValueError:
        return False


def filter_institution_pdf_candidates(institution: str, candidates: list[str]) -> list[str]:
    # Other institutions legitimately host their downloads across domains.
    # BCG's own archive confirms the bounded first-party set above.
    return [url for url in candidates if _bcg_pdf_host_allowed(url)] if institution == "bcg" else candidates


def _without_bcg_external_pdf_footnotes(html_text: str, base_url: str) -> str:
    """Exclude explicitly numbered external citations, never report downloads.

    BCG web articles can cite company filings as <a><sup>viii</sup></a>.
    Those links do not promise a PDF version of the BCG article. Remove only
    that precise markup before discovery, including its duplicate analytics
    attributes. An ordinary external download or a URL also advertised outside
    the citation remains visible to the missing-main-PDF health check.
    """
    if not _bcg_pdf_host_allowed(base_url) or urlsplit(base_url).hostname not in {"bcg.com", "www.bcg.com"}:
        return html_text

    def remove_citation(match: re.Match[str]) -> str:
        anchor = match.group(0)
        urls = [urljoin(base_url, html.unescape(value.group(1).strip()))
                for value in PDF_HREF_RE.finditer(anchor)]
        return "" if urls and all(not _bcg_pdf_host_allowed(url) for url in urls) else anchor

    return re.sub(
        r"<a\b[^>]*>\s*<sup(?:\s[^>]*)?>\s*(?:[0-9]+|[ivxlcdm]+)\s*</sup>\s*</a\s*>",
        remove_citation, html_text, flags=re.I,
    )


def scrape_pdf_candidates(html_text: str, base_url: str, *, publication_url: str = "",
                          publication_guid: str = "") -> list[str]:
    if urlsplit(publication_url or base_url).hostname in {"wipo.int", "www.wipo.int"}:
        return wipo_pdf_candidates(html_text, base_url, publication_url or base_url)
    if urlsplit(base_url).hostname in {"bis.org", "www.bis.org"}:
        return scrape_bis_pdf_candidates(html_text, base_url)
    if urlsplit(publication_url or base_url).hostname == "www.adb.org" and publication_guid.isdecimal():
        # The RSS GUID is also the publisher's file directory. The main cover
        # links its original before supplementary files and related reports.
        path = "/sites/default/files/publication/" + publication_guid + "/"
        for match in PDF_HREF_RE.finditer(html_text):
            url = urljoin(base_url, html.unescape(match[1]))
            parts = urlsplit(url)
            if (parts.scheme == "https" and parts.netloc == "www.adb.org" and parts.path.startswith(path)
                    and not re.search(r"(?:^|[-_])(?:appendix|appendices|annex|supplement)(?:[0-9._-]|$)",
                                      parts.path.rsplit("/", 1)[-1], re.I)):
                return [url]
        return []
    if urlsplit(publication_url or base_url).hostname == "www.oecd.org":
        # Redirects can change a DOI-based slug to a dated family slug. Always
        # bind the actual download to the original publication ID.
        publication = re.search(r"_([a-z0-9-]+-en)\.html$", urlsplit(publication_url or base_url).path)
        if not publication:
            return []
        candidates = [urljoin(base_url, html.unescape(match[1])) for match in PDF_HREF_RE.finditer(html_text)]
        return list(dict.fromkeys(url for url in candidates if oecd_report_pdf(url, publication[1])))
    html_text = _without_bcg_external_pdf_footnotes(html_text, base_url)
    host = urlsplit(base_url).netloc
    candidates: list[str] = []
    seen: set[str] = set()
    for match in PDF_HREF_RE.finditer(html_text):
        href = html.unescape(match.group(1).strip())
        full = urljoin(base_url, href)
        if full in seen:
            continue
        seen.add(full)
        candidates.append(full)

    # Also catch bare PDF/.ashx URLs embedded in JSON/JS (e.g. IMF Next.js props),
    # not just href/data-href/content attributes.
    for match in re.finditer(r'https?://[^\s"\'<>()\\]+?\.(?:pdf|ashx)(?:\?[^\s"\'<>()\\]*)?', html_text, re.I):
        full = html.unescape(match.group(0))
        if full not in seen:
            seen.add(full)
            candidates.append(full)

    def score(url: str) -> int:
        low = url.lower()
        value = 0
        if low.split("?")[0].endswith(".pdf"):
            value += 5
        if "pdf" in low:
            value += 2
        if host and host in low:
            value += 2
        if any(bad in low for bad in ("/thumb", "icon", "logo", "cover-", "-cover", "summary-")):
            value -= 3
        return value

    return sorted(candidates, key=score, reverse=True)


class _BISPublicationDownloads(HTMLParser):
    """Read main publication downloads without collecting related attachments."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.primary_hrefs: list[str] = []
        self.pdf_metadata: list[str] = []
        self.all_hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = set((values.get("class") or "").split())
        in_downloads = any(active for _, active in self.stack) or bool(classes & {
            "hero-publication__buttons", "publication-body__buttons",
            # BIS uses this spelling on its Quarterly Review issue template.
            "hero-quaterly__buttons", "hero-quarterly__buttons",
        })
        if tag == "a" and values.get("href"):
            self.all_hrefs.append(values["href"])
            if in_downloads and "btn--primary" in classes:
                self.primary_hrefs.append(values["href"])
        if tag == "meta" and (values.get("name") or "").lower() == "citation_pdf_url":
            if values.get("content"):
                self.pdf_metadata.append(values["content"])
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append((tag, in_downloads))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break


def scrape_bis_pdf_candidates(html_text: str, base_url: str) -> list[str]:
    """Use links actually advertised as this BIS report's main PDF.

    New /publications/<slug> pages offer the PDF in two primary button groups.
    Legacy pages can still expose a matching /publ/<id>.pdf anchor. Do not fall
    back to arbitrary PDFs elsewhere on the page (annexes, summaries, or links
    to related reports), because that would silently archive the wrong report.
    """
    parser = _BISPublicationDownloads()
    parser.feed(html_text)
    page_path = urlsplit(base_url).path.rstrip("/")
    expected_path = re.sub(r"\.html?$", "", page_path, flags=re.I) + ".pdf"
    matching_hrefs = [
        href for href in parser.all_hrefs
        if urlsplit(urljoin(base_url, href)).path == expected_path
    ]
    candidates: list[str] = []
    for href in matching_hrefs + parser.pdf_metadata + parser.primary_hrefs:
        full = urljoin(base_url, html.unescape(href.strip()))
        parsed = urlsplit(full)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"bis.org", "www.bis.org"}:
            continue
        if not parsed.path.lower().endswith(".pdf"):
            continue
        if full not in candidates:
            candidates.append(full)
    return candidates


def scrape_imf_preview_candidates(html_text: str, base_url: str) -> list[str]:
    """Extract IMF PDF links, including Country Report stock-number URLs."""

    candidates = scrape_pdf_candidates(html_text, base_url)
    if "/publications/cr/" not in urlsplit(base_url).path.lower():
        return candidates

    # Some freshly indexed Country Report previews contain metadata before their
    # Download PDF button is rendered. The stock number is the exact media
    # filename, so it remains a reliable resolver for these cached pages.
    plain_text = html.unescape(re.sub(r"<[^>]+>", " ", html_text))
    for match in re.finditer(
        r"\bStock\s+No\.?\s*:?\s*([A-Z0-9][A-Z0-9._-]{5,31})\b",
        plain_text,
        re.I,
    ):
        stock_no = match.group(1).rstrip(".").lower()
        year_match = re.search(r"20\d{2}", stock_no)
        if not year_match:
            continue
        stem = (
            "https://www.imf.org/-/media/files/publications/cr/"
            f"{year_match.group(0)}/english/{stock_no}"
        )
        for candidate in (f"{stem}.pdf", f"{stem}-source-pdf.pdf"):
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def collect_coveo_preview_html(
    cfg: dict[str, Any],
    session: requests.Session,
    unique_id: str,
    base_url: str,
    timeout: int,
) -> str:
    """Read one publication's official indexed preview, cached for this batch."""

    unique_id = str(unique_id or "").strip()
    if not unique_id:
        return ""
    cache = cfg.setdefault("_coveo_preview_cache", {})
    cache_key = (unique_id, base_url)
    if cache_key in cache:
        return cache[cache_key]

    parsed = urlsplit(cfg["coveo_url"])
    preview_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}/html"
    token = os.getenv("IMF_COVEO_TOKEN") or cfg["coveo_token"]
    response = http_get(
        session,
        preview_url,
        timeout,
        params={
            "organizationId": cfg["coveo_organization_id"],
            "uniqueId": unique_id,
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Origin": "https://www.imf.org",
            "Referer": "https://www.imf.org/",
        },
    )
    response.raise_for_status()
    if len(response.text) > 2_000_000:
        raise ValueError("IMF preview exceeds bound")
    cache[cache_key] = response.text
    return response.text


def collect_coveo_preview_candidates(cfg, session, unique_id, base_url, timeout):
    """Resolve official PDF links from the same indexed publication preview."""
    return scrape_imf_preview_candidates(
        collect_coveo_preview_html(cfg, session, unique_id, base_url, timeout), base_url)


def collect_imf_crossref_json(session, metadata_url, timeout, *, params=None):
    """Read one bounded official metadata response with classified HTTP failures."""
    from imf_elibrary_resolver import ResolutionError
    response = _request_with_retry(
        metadata_url,
        lambda: session.get(metadata_url, params=params, timeout=min(timeout, 30), allow_redirects=False, stream=True),
        max_attempts=3,
    )
    try:
        if response.status_code != 200:
            category = {404: "crossref_not_found", 429: "crossref_rate_limited"}.get(
                response.status_code, "crossref_server_error" if response.status_code >= 500 else "crossref_http_rejected")
            raise ResolutionError(category)
        chunks, size = [], 0
        deadline = time.monotonic() + min(timeout, 30)
        for chunk in response.iter_content(65536):
            if time.monotonic() > deadline:
                raise ResolutionError("crossref_response_timeout")
            size += len(chunk)
            if size > 2_000_000:
                raise ResolutionError("crossref_response_too_large")
            chunks.append(chunk)
        try:
            return json.loads(b"".join(chunks))
        except ValueError:
            raise ResolutionError("crossref_response_invalid") from None
    finally:
        response.close()


def resolve_imf_fiscal_publication(cfg, session, item, preview, timeout):
    """Discover one exact Fiscal Monitor chapter in the complete monthly catalog."""
    from imf_fiscal_chapter import prepare_fiscal_chapter, select_fiscal_chapter, resolve_fiscal_chapter
    from urllib.parse import quote
    source = prepare_fiscal_chapter(item, preview, item["source_url"])
    params = source["query_params"]
    search_cache = cfg.setdefault("_imf_fiscal_search_cache", {})
    search_key = json.dumps(params, sort_keys=True, separators=(",", ":"))
    if search_key not in search_cache:
        search_cache[search_key] = collect_imf_crossref_json(
            session, "https://api.crossref.org/works", timeout, params=params)
    search = search_cache[search_key]
    doi = select_fiscal_chapter(source, search)
    cache = cfg.setdefault("_imf_crossref_cache", {})
    if doi not in cache:
        cache[doi] = collect_imf_crossref_json(session,
            "https://api.crossref.org/works/" + quote(doi, safe="/"), timeout)
    return resolve_fiscal_chapter(source, search, cache[doi])


def resolve_imf_browser_publication(cfg, session, item, timeout):
    """Follow the publication's actual DOI to publisher-deposited metadata."""
    from imf_elibrary_resolver import ResolutionError, bind_source, resolve_crossref, resolve_official_preview
    from urllib.parse import quote

    preview = collect_coveo_preview_html(
        cfg, session, item.get("coveo_unique_id", ""), item["source_url"], timeout)
    raw = cfg.get("_coveo_raw_by_id", {}).get(item.get("coveo_unique_id", ""), {})
    try:
        identity = bind_source(item, raw, preview, item["source_url"])
    except ResolutionError as exc:
        if (exc.category != "explicit_doi_missing_or_ambiguous"
                or not urlsplit(item["source_url"]).path.startswith("/en/publications/fm/issues/")):
            raise
        return resolve_imf_fiscal_publication(cfg, session, item, preview, timeout)
    cache = cfg.setdefault("_imf_crossref_cache", {})
    if identity.doi not in cache:
        metadata_url = "https://api.crossref.org/works/" + quote(identity.doi, safe="/")
        try:
            cache[identity.doi] = collect_imf_crossref_json(session, metadata_url, timeout)
        except ResolutionError as exc:
            if exc.category == "crossref_not_found":
                return resolve_official_preview(identity, preview, item["source_url"])
            raise
    # Revalidate the metadata against each exact source even when the DOI was
    # already read in this batch. No source identity is inferred from a URL.
    return resolve_crossref(identity, cache[identity.doi])


def resolve_imf_ieo_followup(cfg, session, item, dest, timeout, max_bytes, *, imf_browser=None):
    """Use the official IEO follow-up directory for its exact implementation plans."""
    from imf_elibrary_resolver import bind_source
    from imf_ieo_followup import FollowupError, MAX_PDF, download_followup, evaluation_title
    try:
        evaluation_title(item["title"])
    except FollowupError as exc:
        if exc.category == "ieo_followup_not_applicable":
            return None
        raise
    preview = collect_coveo_preview_html(
        cfg, session, item.get("coveo_unique_id", ""), item["source_url"], timeout)
    raw = cfg.get("_coveo_raw_by_id", {}).get(item.get("coveo_unique_id", ""), {})
    identity = bind_source(item, raw, preview, item["source_url"])
    # Keep ordinary IEO HTTPS independent of the discovery client's browser
    # headers and cross-site state. Both ordinary and cloud routes were observed
    # working against the complete official chain in the authorized cloud probe.
    try:
        with requests.Session() as ieo_session:
            ieo_session.trust_env = False
            return download_followup(identity, ieo_session, dest, min(max_bytes, MAX_PDF), min(timeout, 60))
    except FollowupError as exc:
        if (exc.http_status != 403 or imf_browser is None
                or imf_browser.enabled is not True):
            raise
    # A real HTTP 403 permits one whole-chain retry over the already selected
    # cloud client. The same identity, response bounds and PDF checks still apply.
    with imf_browser.http_session() as ieo_session:
        return download_followup(identity, ieo_session, dest, min(max_bytes, MAX_PDF), min(timeout, 60))


def download_pdf(session: requests.Session, urls: Iterable[str], dest: Path, timeout: int, max_bytes: int, impersonate: bool = False, profile: str | None = None, proxy: str | None = None, *, research_publisher: str = "") -> tuple[str | None, str]:
    """Try each candidate URL; save the first that is a real PDF. Returns (used_url, status)."""
    last_status = "no_candidate"
    for url in urls:
        if not url:
            continue
        try:
            if impersonate and _HAS_CFFI:
                # curl_cffi: read fully (bounded below), no chunked streaming API needed.
                resp = http_get(
                    session,
                    url,
                    timeout,
                    impersonate=True,
                    profile=profile,
                    proxy=proxy,
                )
                if resp.status_code >= 400:
                    last_status = f"http_{resp.status_code}"
                    continue
                data = resp.content
                if len(data) > max_bytes:
                    last_status = "too_large"
                    continue
            else:
                with http_get(session, url, timeout, stream=True) as resp:
                    if research_publisher and (
                        not validate_research_pdf_url(resp.url, research_publisher)
                        or urlsplit(resp.url).path.lstrip("/") != urlsplit(url).path.lstrip("/")
                    ):
                        last_status = "publisher_original_redirect_mismatch"
                        continue
                    if resp.status_code >= 400:
                        last_status = f"http_{resp.status_code}"
                        continue
                    buffer = bytearray()
                    too_large = False
                    for chunk in resp.iter_content(8192):
                        if not chunk:
                            continue
                        buffer.extend(chunk)
                        if len(buffer) > max_bytes:
                            too_large = True
                            break
                if too_large:
                    last_status = "too_large"
                    continue
                data = bytes(buffer)
            # Require the %PDF signature even when the server claims a PDF content-type,
            # so we never save an HTML error / login page that lies about its type.
            if not is_pdf_bytes(data):
                last_status = "not_pdf"
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            return url, "ok"
        except Exception as exc:  # noqa: BLE001 - try the next candidate
            last_status = f"error:{exc}"
            continue
    return None, last_status


# ------------------------------------------------------------------
# Seen-state and archive
# ------------------------------------------------------------------

def load_seen_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "items": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.setdefault("items", {})
        return data
    except Exception as exc:  # noqa: BLE001
        warn(f"could not read seen state {path}: {exc}; starting fresh")
        return {"version": 1, "items": {}}


def prune_seen_state(state: dict[str, Any], retention_days: int) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).date().isoformat()
    items = state.get("items", {})
    for key in [k for k, v in items.items() if str(v.get("first_seen", "")) < cutoff]:
        del items[key]


def as_bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def append_archive(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def dependency_hold_versions(archive: Path, sources: list[dict], supplemental: list[dict] | None = None) -> dict[str, dict]:
    """Conservatively link held bytes to one observed publication version.

    Legacy archive rows lack SHA256. They are eligible only when every historical
    row agrees on URL/page/date/size and a current direct PDF candidate agrees.
    Missing or conflicting provenance permits normal fetching, never completion.
    """
    if not sources: return {}
    if archive.is_file() and archive.stat().st_size > 16 * 1024 * 1024: return {}
    by_name = {}
    for source in sources: by_name.setdefault(source['source'], []).append(source)
    records = {name: [] for name in by_name}
    try:
        all_rows = [json.loads(line) for line in archive.read_text().splitlines()] if archive.is_file() else []
        all_rows.extend(supplemental or [])
        for row in all_rows:
            if row.get('local_filename') in records: records[row['local_filename']].append(row)
    except (ValueError, OSError): return {}
    result = {}
    for name, rows in records.items():
        bindings = {(entry['sha256'], entry['size']) for entry in by_name[name]}
        if len(bindings) != 1 or not rows: continue
        checksum, size = next(iter(bindings)); versions = set(); valid = True; live_rows = []; followup_rows = []
        for row in rows:
            values = tuple(row.get(field) for field in ('source_page_url', 'published', 'pdf_url'))
            if (not all(isinstance(value, str) and value for value in values)
                    or type(row.get('bytes')) is not int or row['bytes'] != size
                    or (row.get('sha256') is not None and row['sha256'] != checksum)):
                valid = False; break
            versions.add(values)
            live_fields = {field for field in row if isinstance(field, str) and field.startswith('imf_live_download')}
            followup_fields = {field for field in row if isinstance(field, str) and field.startswith('imf_official_followup')}
            if live_fields or followup_fields:
                # A complete official receipt, unlike an empty legacy candidate list,
                # proves which original reached the existing private hold.
                from institution_source_health import InvalidSourceHealth, validate_live_download, validate_followup_download
                try:
                    if ((live_fields and (live_fields != {'imf_live_download'} or followup_fields))
                            or (followup_fields and followup_fields != {'imf_official_followup'})
                            or any(field == 'acquisition_method'
                            or (isinstance(field, str) and field.startswith('verified_original_')) for field in row)):
                        raise InvalidSourceHealth('source_health_contract_invalid')
                    (validate_live_download if live_fields else validate_followup_download)(row)
                    if datetime.fromisoformat(row['published'].replace('Z', '+00:00')).tzinfo is None:
                        raise ValueError('Publication date requires timezone')
                except (InvalidSourceHealth, KeyError, TypeError, ValueError):
                    valid = False; break
                proof_key = 'imf_live_download' if live_fields else 'imf_official_followup'
                (live_rows if live_fields else followup_rows).append({'title': row['title'], proof_key: row[proof_key]})
        if not valid or len(versions) != 1: continue
        page, published, url = next(iter(versions))
        feed_values = {json.dumps(row.get('feed_pdf_candidates'), sort_keys=True) for row in rows}
        feed = rows[0].get('feed_pdf_candidates') if len(feed_values) == 1 else None
        if not isinstance(feed, list) or not all(isinstance(url, str) for url in feed): feed = None
        result[name] = dict(source_page_url=page, published=published, pdf_url=url, feed_pdf_candidates=feed)
        if (live_rows and not followup_rows and all(row.get('sha256') == checksum for row in rows)
                and len({json.dumps(row, sort_keys=True) for row in live_rows}) == 1):
            result[name]['live_publication'] = live_rows[0]
        if (followup_rows and not live_rows and all(row.get('sha256') == checksum for row in rows)
                and len({json.dumps(row, sort_keys=True) for row in followup_rows}) == 1):
            result[name]['followup_publication'] = followup_rows[0]
    return result


def matches_dependency_hold(versions: dict, filename: str, item: dict, candidates=None) -> bool:
    held = versions.get(filename)
    if not held or item.get('source_url') != held['source_page_url'] or item.get('date') != held['published']:
        return False
    current = list(item.get('pdf_candidates', [])) if candidates is None else list(candidates)
    if held['feed_pdf_candidates'] is not None and candidates is None:
        for publication_key, proof_key in (('live_publication', 'imf_live_download'),
                                            ('followup_publication', 'imf_official_followup')):
            publication = held.get(publication_key)
            if (publication is not None and item.get('pdf_candidates') == [] and held['feed_pdf_candidates'] == []
                    and item.get('guid') == publication[proof_key]['source_guid']
                    and item.get('title') == publication['title']
                    and filename == f"IMF_{slug(publication['title'])}_{short_hash('imf:' + item['guid'])}.pdf"):
                return True
        return bool(current) and current == held['feed_pdf_candidates']
    if current and set(current) == {held['pdf_url']}: return True
    # The producer's legacy IMF working-paper metadata has two deterministic
    # candidates for one publication. Only its unchanged preferred URL and
    # exact same-stem fallback may use the older single-URL archive proof.
    match = re.fullmatch(r'https://www\.imf\.org/-/media/files/publications/wp/(20[0-9]{2})/english/wpiea\1([0-9]{3,4})-source-pdf\.pdf', held['pdf_url'])
    if held['feed_pdf_candidates'] is None and match:
        expected = derive_imf_pdf_candidates({'imfseries': 'Working Papers',
                    'seriesvolumeno': match[1]+'/'+str(int(match[2]))})
        return current == expected and current[0] == held['pdf_url']
    return False

# ------------------------------------------------------------------
# Main
# ------------------------------------------------------------------

def _main(imf_browser=None) -> int:
    parser = argparse.ArgumentParser(description="Fetch latest institution PDF reports for the WeChat pipeline.")
    parser.add_argument("--output-dir", required=True, help="Where to write transient PDFs (should be git-ignored).")
    parser.add_argument("--date", default=datetime.now(timezone.utc).strftime("%y%m%d"), help="Run date tag, YYMMDD.")
    parser.add_argument("--institutions", default="all", help="Comma list of keys to enable, or 'all'.")
    parser.add_argument("--since-days", type=int, default=1, help="Only keep items published within this many days.")
    parser.add_argument("--max-per-institution", type=int, default=0, help="Cap new PDFs per institution (0 = no cap).")
    parser.add_argument("--archive-path", default="institution_feeds/institution_pdf_archive.jsonl")
    parser.add_argument("--seen-state-path", default="institution_feeds/seen_state.json")
    parser.add_argument("--seen-retention-days", type=int, default=120)
    parser.add_argument("--max-pdf-mb", type=float, default=60.0)
    parser.add_argument("--worldbank-rows", type=int, default=30)
    parser.add_argument("--pending-intake-path", type=Path, help="Durable checkpoint for unresolved IMF intake (separate from seen state)")
    parser.add_argument("--adb-pending-intake-path", type=Path,
                        help="Checkpoint for ADB reports deferred by the publisher's rate limit")
    parser.add_argument("--imf-pending-retries", type=int, default=10, help="Maximum previously observed IMF sources to retry per run (1-100)")
    parser.add_argument("--verified-originals-manifest", type=Path,
                        help="Explicit reviewed allowlist for exact pending IMF originals already in private OriginalCache")
    parser.add_argument("--imf-rows", type=int, default=60, help="Coveo results to scan for IMF (newest first).")
    parser.add_argument("--ddg-df", default="", help="DuckDuckGo date filter for search sources: d/w/m/y or '' for none. The html endpoint returns nothing with a date filter, so default is none; recent reports still surface by relevance and seen-dedup avoids reprocessing.")
    parser.add_argument("--force-reprocess", default="false", help="Ignore seen-state dedup and redownload matching fresh PDFs.")
    parser.add_argument('--dependency-holds', type=Path, help='Private exported original source names awaiting a dependency change')
    parser.add_argument("--max-total", type=int, default=0, help="Cap new PDFs across ALL institutions this run (0 = no cap). Keeps the daily WeChat output bounded; earlier institutions in the list get priority.")
    parser.add_argument("--request-timeout", type=int, default=60)
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    args = parser.parse_args()
    held_sources = []
    held_supplemental = []
    if args.dependency_holds:
        if args.dependency_holds.stat().st_size > 256 * 1024:
            raise ValueError('Institution dependency export exceeds bound')
        holds = json.loads(args.dependency_holds.read_text())
        if (not isinstance(holds, dict) or set(holds) not in ({'schema', 'sources'}, {'schema', 'sources', 'versions'})
                or type(holds['schema']) is not int or holds['schema'] != 1
                or not isinstance(holds['sources'], list) or len(holds['sources']) > 1000):
            raise ValueError('Institution dependency export invalid')
        for source in holds['sources']:
            if (not isinstance(source, dict) or set(source) != {'source', 'sha256', 'size'}
                    or not isinstance(source['source'], str) or not source['source']
                    or '\x00' in source['source'] or '\\' in source['source']
                    or source['source'] != Path(source['source']).name or not source['source'].endswith('.pdf')
                    or not isinstance(source['sha256'], str) or not re.fullmatch(r'[a-f0-9]{64}', source['sha256'])
                    or type(source['size']) is not int or not 0 < source['size'] <= 64*1024*1024):
                raise ValueError('Institution dependency export invalid')
        held_sources = holds['sources']
        held_supplemental = holds.get('versions', [])
        if not isinstance(held_supplemental, list) or len(held_supplemental) > 16000 or not all(isinstance(row, dict) for row in held_supplemental):
            raise ValueError('Institution dependency export invalid')

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path = Path(args.archive_path)
    held_versions = dependency_hold_versions(archive_path, held_sources, held_supplemental)
    seen_path = Path(args.seen_state_path)
    max_bytes = int(args.max_pdf_mb * 1024 * 1024)

    if args.institutions.strip().lower() in {"all", "*", ""}:
        enabled = DEFAULT_PUBLIC_INSTITUTION_KEYS
    elif args.institutions.strip().lower() in {"everything", "all-including-consulting"}:
        enabled = list(INSTITUTIONS.keys())
    else:
        enabled = [k.strip().lower() for k in args.institutions.split(",") if k.strip()]
        unknown = [k for k in enabled if k not in INSTITUTIONS]
        if unknown:
            raise SystemExit(f"Unknown institution keys: {unknown}. Known: {list(INSTITUTIONS)}")

    edition = datetime.strptime(args.date, "%y%m%d").date()
    enabled = edition_institutions(enabled, min(edition, shanghai_day()))
    if not enabled:
        raise SystemExit("No selected institutions are active for this Shanghai edition")

    source_session = requests.Session()
    source_session.headers.update(source_request_headers(args.user_agent))
    plain_session = requests.Session()

    state = load_seen_state(seen_path)
    seen_items = state["items"]
    observed_at = datetime.now(timezone.utc)
    cutoff = observed_at - timedelta(days=args.since_days)
    today = observed_at.date().isoformat()
    adb_intake = (AdbIntake(args.adb_pending_intake_path, seen_items, observed_at,
                            os.environ.get("GITHUB_RUN_ID", ""))
                  if args.adb_pending_intake_path and "adb" in enabled else None)
    if adb_intake:
        plain_session.hooks["response"].append(adb_intake.rate_limit)
        adb_intake.save()
    pending = (PendingIntake(args.pending_intake_path, seen_items, now=observed_at,
                             retry_limit=args.imf_pending_retries)
               if args.pending_intake_path and "imf" in enabled else None)
    verified_originals = None
    if args.verified_originals_manifest:
        if pending is None:
            raise VerifiedOriginalError("verified_original_pending_required")
        verified_originals = VerifiedOriginals(args.verified_originals_manifest)
    if pending:
        pending.save()
    force_reprocess = as_bool(args.force_reprocess)
    admitted_originals = (AdmittedOriginals() if pending and not force_reprocess
                          and os.environ.get("INSTITUTION_ADMITTED_ORIGINALS") == "true" else None)
    if force_reprocess:
        log("Force reprocess enabled: ignoring seen-state dedup for matching fresh PDFs.")

    downloaded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    source_checks: list[dict[str, Any]] = []
    used_pdf_urls: set[str] = set()
    accepted_adb_editions = set()
    if "oecd" in enabled and archive_path.is_file():
        for line in archive_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                if row.get("institution") == "adb":
                    published = parse_date(row.get("published", ""))
                    if published:
                        accepted_adb_editions.add((row.get("source_page_url"), published.date().isoformat()))

    proxy_url: str | None = None
    browser_enabled = bool(imf_browser is not None and imf_browser.enabled)
    legacy_proxy_sources = [k for k in enabled if INSTITUTIONS[k].get("use_proxy")
                            and not (k == "imf" and browser_enabled)]
    if legacy_proxy_sources:
        subscription = os.getenv("PROXY_SUBSCRIPTION_URL", "").strip()
        if subscription:
            # Prefer a source-specific WAF probe when one is configured. IMF is
            # first in the public-source set, so normal institution runs verify
            # the chosen node against IMF instead of merely checking the web.
            proxy_test_url = next(
                (
                    str(INSTITUTIONS[k]["proxy_test_url"])
                    for k in legacy_proxy_sources
                    if INSTITUTIONS[k].get("use_proxy")
                    and INSTITUTIONS[k].get("proxy_test_url")
                ),
                PROXY_TEST_URL,
            )
            proxy_url = resolve_working_proxy(
                subscription,
                args.request_timeout,
                test_url=proxy_test_url,
            )
            if proxy_url:
                log(f"Using VPS proxy for WAF-blocked sources: {mask_proxy(proxy_url)}")
            else:
                warn("proxy unavailable; use_proxy sources will fetch directly and may 403")
        else:
            log("PROXY_SUBSCRIPTION_URL not set; use_proxy sources fetch directly.")
    for key in INSTITUTIONS:
        INSTITUTIONS[key]["_proxy"] = proxy_url if INSTITUTIONS[key].get("use_proxy") else None
        INSTITUTIONS[key].pop("_coveo_preview_cache", None)
        INSTITUTIONS[key].pop("_imf_crossref_cache", None)
        INSTITUTIONS[key].pop("_coveo_raw_by_id", None)

    for key in enabled:
        if args.max_total and len(downloaded) >= args.max_total:
            log(f"Reached --max-total {args.max_total}; skipping remaining institutions.")
            break
        cfg = INSTITUTIONS[key]
        session = plain_session if cfg.get("plain_session") else source_session
        log(f"== {cfg['name_en']} ({cfg['name_cn']}) ==")
        discovery_error = ""
        try:
            if key == "adb" and adb_intake and adb_intake.retry_at:
                discovery_error = "ADB discovery deferred until " + adb_intake.retry_at.isoformat()
                items = []
            elif cfg["kind"] == "worldbank_api":
                items = collect_worldbank_items(cfg, session, args.request_timeout, args.worldbank_rows)
            elif cfg["kind"] == "oecd_crossref":
                items = collect_oecd_items(cfg, session, args.request_timeout, today)
            elif cfg["kind"] == "coveo_api":
                items = collect_coveo_items(cfg, session, args.request_timeout, args.imf_rows)
            elif cfg["kind"] == "ddg_search":
                items = collect_ddg_items(cfg, session, args.request_timeout, args.ddg_df)
            elif cfg["kind"] == "sitemap":
                items = collect_sitemap_items(cfg, session, args.request_timeout)
            elif cfg["kind"] == "html_listing":
                items = collect_html_listing_items(cfg, session, args.request_timeout)
            else:
                items = collect_rss_items(cfg, session, args.request_timeout)
        except Exception as exc:  # noqa: BLE001 - never let one source kill the run
            message = f"{cfg['name_en']} source failed entirely: {exc}"
            github_warning(message)
            discovery_error = f"Source discovery unavailable: {type(exc).__name__}"
            items = []

        if key == "adb" and adb_intake:
            if not items and not discovery_error:
                discovery_error = "ADB RSS returned no publications"
            retry_limit = min(10, args.max_per_institution or 10, args.max_total or 10)
            items = adb_intake.merge(items, retry_limit)
        if key == "imf" and pending:
            if not items and not discovery_error:
                discovery_error = "Source discovery returned no publications"
            items = pending.merge(items)
        source_status = "ok" if items else "empty"
        if source_status == "empty":
            github_warning(
                f"{cfg['name_en']} source returned no items; treating this as "
                "source health degradation, not confirmed zero updates"
            )

        new_count = 0
        verified_original_count = 0
        admitted_resume_count = 0
        admitted_resume_rejected = []
        live_download_attempted = 0
        eligible_count = 0
        resolution_failure_count = 0
        resolution_failure_samples: list[str] = []
        oecd_landing_denials = 0
        for item in items:
            if args.max_per_institution and new_count >= args.max_per_institution:
                break
            if args.max_total and len(downloaded) >= args.max_total:
                break

            if item.get("research_topic") is False:
                skipped.append({"institution": key, "source_url": item["source_url"], "reason": "outside_research_topics"})
                continue
            dedup_key = f"{key}:{item['guid'] or item['source_url']}"
            filename_hash = short_hash(dedup_key)
            recovered_key = recovered_publication_key(key, item['source_url'], item['date'], filename_hash)
            # ADB's queue already excluded accepted GUIDs and recovery aliases.
            queued_adb = key == "adb" and adb_intake and item["guid"] in adb_intake.items
            if recovered_key in seen_items and not force_reprocess and not queued_adb:
                continue
            known_title = item['title'] or item['guid'] or item['source_url']
            held_name = f"{cfg['token']}_{slug(known_title)}_{filename_hash}.pdf"
            if matches_dependency_hold(held_versions, held_name, item):
                if key == "imf" and pending:
                    pending.observe_hold(dedup_key)
                skipped.append({'institution': key, 'reason': 'dependency_hold', 'source_url': item['source_url']})
                continue
            if (dedup_key in seen_items and not force_reprocess
                    and not (key == "imf" and pending and dedup_key in pending.items)
                    and not (queued_adb and seen_items[dedup_key].get("status") not in {"downloaded", "duplicate_pdf"})):
                continue

            # Both publishers can advertise the same jointly published work
            # with different PDF URLs. Reuse the first accepted original.
            adb_page = item["source_url"] if key == "adb" else item.get("adb_copublisher_url")
            published = parse_date(item["date"])
            adb_edition = (adb_page, published.date().isoformat()) if adb_page and published else None
            alias = f"copublished:{adb_edition[1]}:{adb_page}" if adb_edition else ""
            if adb_edition and not force_reprocess and ((key == "oecd" and adb_edition in accepted_adb_editions)
                    or alias in seen_items):
                seen_items[dedup_key] = {"first_seen": today, "status": "duplicate_pdf"}
                skipped.append({"institution": key, "source_url": item["source_url"], "reason": "copublished_pdf"})
                continue

            source_year = bcg_publication_year(item["source_url"]) if key == "bcg" else None
            if source_year is not None and source_year < cutoff.year:
                # Sitemap lastmod tracks page edits, not first publication.
                # This explicit older year proves the report is outside the
                # window without guessing a missing publication month/day.
                skipped.append({"institution": key, "reason": "publication_year_before_window",
                                "source_url": item["source_url"]})
                continue

            # Search indexes advertise reports before their PDF is released.
            # These are neither download failures nor completed seen items:
            # reconsider them on the next run, including a changed launch title.
            if (published is not None and published.date() > observed_at.date()) or re.match(
                    r"^\s*coming\s+soon\s*[:\-–—]", str(item.get("title", "")), re.I):
                skipped.append({"institution": key, "reason": "publication_pending",
                                "source_url": item["source_url"]})
                continue
            if (cfg.get("recency_filter", True) and published is not None and published < cutoff
                    and not queued_adb and not (key == "imf" and pending and dedup_key in pending.items)):
                # Old item we have simply never recorded; mark it so we do not keep
                # re-checking it every day, but do not download it.
                seen_items[dedup_key] = {"first_seen": today, "status": "too_old"}
                continue

            eligible_count += 1
            if key == "adb" and adb_intake:
                if adb_intake.retry_at:
                    adb_intake.remember(item, args.since_days)
                    resolution_failure_count += 1
                    skipped.append({"institution": key, "source_url": item["source_url"],
                                    "reason": "publisher_rate_limited"})
                    if not resolution_failure_samples:
                        resolution_failure_samples.append("publisher rate limit until " + adb_intake.retry_at.isoformat())
                    continue
                adb_intake.rotate(item["guid"])
            if key == "imf" and pending:
                try:
                    pending.admit(item, args.since_days)
                except ValueError as exc:
                    resolution_failure_count += 1
                    if len(resolution_failure_samples) < 3:
                        resolution_failure_samples.append(f"intake metadata: {exc}")
                    skipped.append({"institution": key, "source_url": item["source_url"],
                                    "reason": "invalid_intake_metadata"})
                    continue
            feed_pdf_candidates = list(item["pdf_candidates"])
            recovered = None
            live_download = None
            official_followup = None
            if key == "imf" and verified_originals and verified_originals.contains(item):
                title = item["title"] or item["guid"] or item["source_url"]
                filename = f"{cfg['token']}_{slug(title)}_{short_hash(dedup_key)}.pdf"
                dest = output_dir / filename
                try:
                    recovered = verified_originals.restore(item, filename, pending, dest, max_bytes)
                    used_url, status = recovered["pdf_url"], "ok"
                except VerifiedOriginalError as exc:
                    resolution_failure_count += 1
                    skipped.append({"institution": key, "title": title, "source_url": item["source_url"],
                                    "reason": str(exc)})
                    if len(resolution_failure_samples) < 3:
                        resolution_failure_samples.append(str(exc))
                    continue
            if recovered is None and key == "imf" and admitted_originals:
                title = item["title"] or item["guid"] or item["source_url"]
                filename = f"{cfg['token']}_{slug(title)}_{short_hash(dedup_key)}.pdf"
                dest = output_dir / filename
                try:
                    recovered = admitted_originals.restore(item, filename, pending, dest, max_bytes,
                                                           force=force_reprocess, seen=seen_items)
                    if recovered is not None:
                        used_url, status = recovered["pdf_url"], "ok"
                except AdmittedOriginalError as exc:
                    # Reject reuse, but the official live route remains independent
                    # of private registry availability, growth or conflicting history.
                    admitted_resume_rejected.append(str(exc))
                    warn(f"  IMF admitted-original reuse rejected: {exc}; trying official live acquisition")
            if recovered is None and key == "imf":
                live_download_attempted += 1
                title = item["title"] or item["guid"] or item["source_url"]
                filename = f"{cfg['token']}_{slug(title)}_{short_hash(dedup_key)}.pdf"
                dest = output_dir / filename
                try:
                    official_followup = resolve_imf_ieo_followup(
                        cfg, session, item, dest, args.request_timeout, max_bytes, imf_browser=imf_browser)
                    if official_followup is not None:
                        used_url, status = official_followup["pdf_url"], "ok"
                except Exception as exc:
                    category = getattr(exc, "category", "ieo_followup_unavailable")
                    if not isinstance(category, str) or not re.fullmatch(r"[a-z_]{1,80}", category):
                        category = "ieo_followup_unavailable"
                    warn(f"  IMF official follow-up route: {category}; trying other official routes")
            if recovered is None and official_followup is None and key == "imf" and browser_enabled:
                title = item["title"] or item["guid"] or item["source_url"]
                filename = f"{cfg['token']}_{slug(title)}_{short_hash(dedup_key)}.pdf"
                dest = output_dir / filename
                try:
                    publication = resolve_imf_browser_publication(
                        cfg, session, item, args.request_timeout)
                    live_download = imf_browser.download(publication, dest, max_bytes)
                    used_url, status = live_download["pdf_url"], "ok"
                except Exception as exc:
                    # Cloud client errors may contain private subscription data.
                    # Only the fixed public category is ever included in logs.
                    category = getattr(exc, "category", getattr(exc, "code", "official_browser_unavailable"))
                    if not isinstance(category, str) or not re.fullmatch(r"[a-z_]{1,80}", category):
                        category = "official_browser_unavailable"
                    warn(f"  IMF official browser route: {category}; trying ordinary official PDF routes")
            if recovered is None and live_download is None and official_followup is None:
                candidates = list(feed_pdf_candidates)
                partner_links = []
                if not candidates and item.get("ec_health_landing"):
                    try:
                        partner_links = ec_health_report_links(session, item["ec_health_landing"], args.request_timeout)
                        candidates.extend(partner_links)
                    except requests.RequestException as exc:
                        warn(f"  Co-publisher report page unavailable: {exc}")
                landing_attempted = False
                preview_attempted = False
                if not candidates and item.get("coveo_unique_id"):
                    preview_attempted = True
                    try:
                        candidates = collect_coveo_preview_candidates(
                            cfg,
                            session,
                            item["coveo_unique_id"],
                            item["source_url"],
                            args.request_timeout,
                        )
                    except Exception as exc:  # noqa: BLE001 - use origin fallback
                        warn(f"  Coveo preview fetch failed, will try landing page: {item['source_url']}: {exc}")
                if not candidates and item.get("scrape_url"):
                    if key == "oecd" and oecd_landing_denials >= 2:
                        # A pair of distinct publisher pages already refused this
                        # client. Keep other candidates retryable next run.
                        resolution_failure_count += 1
                        skipped.append({"institution": key, "source_url": item["source_url"],
                                        "reason": "publisher_landing_unavailable"})
                        continue
                    landing_attempted = True
                    try:
                        page = http_get(session, item["scrape_url"], args.request_timeout, cfg.get("impersonate", False), profile=cfg.get("impersonate_profile"), proxy=cfg.get("_proxy"))
                        page.raise_for_status()
                        candidates = scrape_pdf_candidates(page.text, getattr(page, "url", None) or item["scrape_url"],
                                                                publication_url=item["scrape_url"],
                                                                publication_guid=str(item.get("guid", "")))
                        if not item["title"]:
                            item["title"] = _extract_html_title(page.text)
                    except Exception as exc:  # noqa: BLE001 - network error: retry next run
                        if key == "adb" and adb_intake and adb_intake.retry_at:
                            adb_intake.remember(item, args.since_days)
                            skipped.append({"institution": key, "source_url": item["source_url"],
                                            "reason": "publisher_rate_limited"})
                        if key == "oecd" and getattr(getattr(exc, "response", None), "status_code", None) == 403:
                            oecd_landing_denials += 1
                        warn(f"  landing fetch failed, will retry next run: {item['source_url']}: {exc}")
                        resolution_failure_count += 1
                        if len(resolution_failure_samples) < 3:
                            resolution_failure_samples.append(f"landing: {type(exc).__name__}: {exc}")
                        continue
                bcg_external_only = key == "bcg" and bool(candidates)
                candidates = filter_institution_pdf_candidates(key, candidates)
                bcg_external_only = bcg_external_only and not candidates
                if cfg.get("pdf_exclude"):
                    candidates = [c for c in candidates if not re.search(cfg["pdf_exclude"], c, re.I)]
                # Some sites (e.g. WEF) return the bare site name as og:title.
                if item["title"].strip().lower() in {"", cfg["name_en"].lower()}:
                    item["title"] = _title_from_url_slug(item["source_url"]) or item["title"]

                if not candidates:
                    if cfg.get("require_pdf") or bcg_external_only or (key == "imf" and pending):
                        # A promised main PDF, or only third-party citations on a
                        # BCG page, cannot establish this source report's contents.
                        # Keep the source visible and retryable rather than seen.
                        resolution_failure_count += 1
                        if len(resolution_failure_samples) < 3:
                            resolution_failure_samples.append(f"main PDF missing: {item['source_url']}")
                        skipped.append({"institution": key, "title": item["title"], "reason": "main_pdf_missing", "source_url": item["source_url"]})
                        continue
                    # Page reachable but has no downloadable PDF (e.g. a Brookings op-ed).
                    seen_items[dedup_key] = {"first_seen": today, "status": "no_pdf"}
                    skipped.append({"institution": key, "title": item["title"], "reason": "no_pdf", "source_url": item["source_url"]})
                    continue

                title = item["title"] or item["guid"] or item["source_url"]
                filename = f"{cfg['token']}_{slug(title)}_{short_hash(dedup_key)}.pdf"
                if matches_dependency_hold(held_versions, filename, item, candidates):
                    skipped.append({'institution': key, 'reason': 'dependency_hold', 'source_url': item['source_url']})
                    continue
                if key == "worldbank":
                    candidates = worldbank_download_candidates(candidates)
                dest = output_dir / filename
                used_url, status = download_pdf(session, candidates[:3], dest, args.request_timeout, max_bytes,
                                                impersonate=cfg.get("impersonate", False), profile=cfg.get("impersonate_profile"),
                                                proxy=cfg.get("_proxy"), research_publisher=cfg.get("research_feed", ""))
                if status == "ok" and used_url in partner_links and not pdf_cites_own_oecd_doi(dest, item["source_url"]):
                    dest.unlink(missing_ok=True)
                    used_url, status = None, "copublisher_doi_mismatch"
                # A deterministic/direct candidate may have changed on the source site.
                # Try Coveo's cached HTML before touching the WAF-protected landing page.
                if (status != "ok" or used_url is None) and item.get("coveo_unique_id") and not preview_attempted:
                    preview_attempted = True
                    try:
                        preview_candidates = collect_coveo_preview_candidates(
                            cfg,
                            session,
                            item["coveo_unique_id"],
                            item["source_url"],
                            args.request_timeout,
                        )
                        preview_candidates = filter_institution_pdf_candidates(key, preview_candidates)
                        if cfg.get("pdf_exclude"):
                            preview_candidates = [
                                candidate for candidate in preview_candidates
                                if not re.search(cfg["pdf_exclude"], candidate, re.I)
                            ]
                        preview_candidates = [candidate for candidate in preview_candidates if candidate not in candidates]
                        if preview_candidates:
                            used_url, status = download_pdf(
                                session,
                                preview_candidates[:3],
                                dest,
                                args.request_timeout,
                                max_bytes,
                                impersonate=cfg.get("impersonate", False),
                                profile=cfg.get("impersonate_profile"),
                                proxy=cfg.get("_proxy"),
                            )
                    except Exception as exc:  # noqa: BLE001 - use origin fallback
                        if len(resolution_failure_samples) < 3:
                            resolution_failure_samples.append(f"Coveo preview fallback: {type(exc).__name__}: {exc}")
                # If Coveo cannot resolve the PDF, still try the landing page.
                if (status != "ok" or used_url is None) and item.get("scrape_url") and not landing_attempted and not (
                        key == "adb" and adb_intake and adb_intake.retry_at):
                    landing_attempted = True
                    try:
                        page = http_get(session, item["scrape_url"], args.request_timeout, cfg.get("impersonate", False), profile=cfg.get("impersonate_profile"), proxy=cfg.get("_proxy"))
                        page.raise_for_status()
                        scraped_candidates = scrape_pdf_candidates(page.text, getattr(page, "url", None) or item["scrape_url"],
                                                                publication_url=item["scrape_url"],
                                                                publication_guid=str(item.get("guid", "")))
                        scraped_candidates = filter_institution_pdf_candidates(key, scraped_candidates)
                        if cfg.get("pdf_exclude"):
                            scraped_candidates = [
                                candidate for candidate in scraped_candidates
                                if not re.search(cfg["pdf_exclude"], candidate, re.I)
                            ]
                        scraped_candidates = [candidate for candidate in scraped_candidates if candidate not in candidates]
                        if scraped_candidates:
                            used_url, status = download_pdf(
                                session,
                                scraped_candidates[:3],
                                dest,
                                args.request_timeout,
                                max_bytes,
                                impersonate=cfg.get("impersonate", False),
                                profile=cfg.get("impersonate_profile"),
                                proxy=cfg.get("_proxy"),
                            )
                    except Exception as exc:  # noqa: BLE001 - retry the item next run
                        if len(resolution_failure_samples) < 3:
                            resolution_failure_samples.append(f"landing fallback: {type(exc).__name__}: {exc}")
                if status != "ok" or used_url is None:
                    if key == "adb" and adb_intake and adb_intake.retry_at:
                        adb_intake.remember(item, args.since_days)
                    # Could not download; do NOT mark seen so a transient failure is retried.
                    warn(f"  download failed ({status}): {title[:80]}")
                    skipped.append({"institution": key, "title": title, "reason": status, "source_url": item["source_url"]})
                    resolution_failure_count += 1
                    if len(resolution_failure_samples) < 3:
                        resolution_failure_samples.append(f"download: {status}: {title[:80]}")
                    continue

            if key == "imf" and pending:
                pending.resolved.add(dedup_key)
            if used_url in used_pdf_urls:
                # Two feed/listing items resolved to the same PDF (e.g. a shared
                # brochure link); keep only the first.
                dest.unlink(missing_ok=True)
                seen_items[dedup_key] = {"first_seen": today, "status": "duplicate_pdf"}
                skipped.append({"institution": key, "title": title, "reason": "duplicate_pdf", "source_url": item["source_url"]})
                continue
            used_pdf_urls.add(used_url)

            seen_items[dedup_key] = {"first_seen": today, "status": "downloaded"}
            if adb_edition:
                accepted_adb_editions.add(adb_edition)
                if item.get("adb_copublisher_url"):
                    seen_items[alias] = {"first_seen": today, "status": "downloaded"}
            record = {
                "archived_at": datetime.now(timezone.utc).isoformat(),
                "date": args.date,
                "institution": key,
                "institution_en": cfg["name_en"],
                "institution_cn": cfg["name_cn"],
                "title": title,
                "published": item["date"],
                "source_page_url": item["source_url"],
                "pdf_url": used_url,
                "local_filename": filename,
                "bytes": dest.stat().st_size,
                "sha256": hashlib.sha256(dest.read_bytes()).hexdigest(),
                "feed_pdf_candidates": feed_pdf_candidates,
                "force_reprocess": force_reprocess,
            }
            if recovered is not None:
                record.update(recovered)
                if recovered["acquisition_method"] == "admitted_original_cache":
                    admitted_resume_count += 1
                else:
                    verified_original_count += 1
            if live_download is not None:
                record["imf_live_download"] = live_download
            if official_followup is not None:
                record["imf_official_followup"] = official_followup
            append_archive(archive_path, record)
            downloaded.append(record)
            new_count += 1
            log(f"  saved {filename} ({record['bytes'] // 1024} KB) <- {used_url}")

        if key == "adb" and adb_intake:
            adb_intake.save()
        health_detail = discovery_error
        if admitted_resume_rejected:
            health_detail += (f"; {len(admitted_resume_rejected)} admitted-original reuse attempt(s) rejected: "
                              + ", ".join(sorted(set(admitted_resume_rejected))))
        if source_status == "ok" and resolution_failure_count:
            source_status = "error" if resolution_failure_count >= eligible_count else "degraded"
            health_detail += (
                ("; " if health_detail else "") + f"{resolution_failure_count}/{eligible_count} unseen recent item(s) "
                "could not be resolved or downloaded"
            )
            if resolution_failure_samples:
                health_detail += "; " + " | ".join(resolution_failure_samples)
            github_warning(f"{cfg['name_en']} source health {source_status}: {health_detail}")

        deferred_retries = pending.deferred_count if key == "imf" and pending else 0
        if deferred_retries:
            source_status = "degraded" if new_count or resolution_failure_count < eligible_count else "error"
            health_detail += f"; {deferred_retries} previously observed source(s) remain queued for a bounded retry"
            github_warning(f"{cfg['name_en']} source intake remains incomplete: {health_detail}")

        if discovery_error:
            # Cached originals do not demonstrate a functioning live source.
            source_status = "degraded" if new_count > verified_original_count + admitted_resume_count else "error"
            if discovery_error not in health_detail:
                health_detail = discovery_error + "; " + health_detail

        if admitted_resume_count:
            if source_status == "ok":
                source_status = "resumed"
            health_detail += (f"; {admitted_resume_count} admitted original(s) resumed from verified prior publication; "
                              f"{live_download_attempted} live source download attempt(s)")

        if verified_original_count:
            if source_status in {"ok", "empty", "resumed"}:
                source_status = "degraded"
            health_detail += (f"; {verified_original_count} reviewed original(s) recovered from private cache; "
                              "live PDF access for these sources was not verified")

        source_checks.append({
            "institution": key,
            "institution_en": cfg["name_en"],
            "status": source_status,
            "item_count": pending.item_count if key == "imf" and pending else len(items),
            "new_pdf_count": new_count,
            "eligible_item_count": eligible_count,
            "resolution_failure_count": resolution_failure_count,
            "deferred_retry_count": deferred_retries,
            "discovery_error": bool(discovery_error),
            "required_for_clean_zero": bool(cfg.get("required_for_clean_zero")),
            "error": health_detail,
        })
        if key == "imf" and admitted_originals:
            source_checks[-1].update(admitted_resume_count=admitted_resume_count,
                                    live_download_attempted=live_download_attempted,
                                    admitted_resume_rejected_count=len(admitted_resume_rejected))
        if key == "imf" and verified_originals:
            source_checks[-1].update(verified_original_recovery_count=verified_original_count,
                                    verified_original_manifest_sha256=verified_originals.manifest_sha256)
        log(f"  {cfg['name_en']}: {new_count} new PDF(s)")

    prune_seen_state(state, args.seen_retention_days)
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    seen_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    manifest = {
        "date": args.date,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "since_days": args.since_days,
        "institutions": enabled,
        "downloaded_count": len(downloaded),
        "dependency_held_count": sum(row.get('reason') == 'dependency_hold' for row in skipped),
        "skipped_count": len(skipped),
        "source_checks": source_checks,
        "force_reprocess": force_reprocess,
        "downloaded": downloaded,
        "skipped": skipped,
    }
    (output_dir / "institution_run_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    write_github_output("pdf_count", str(len(downloaded)))
    write_github_output("source_error_count", str(sum(check["status"] == "error" for check in source_checks)))
    write_github_output("source_degraded_count", str(sum(check["status"] == "degraded" for check in source_checks)))
    write_github_output("source_empty_count", str(sum(check["status"] == "empty" for check in source_checks)))
    write_github_output("output_dir", str(output_dir))
    write_github_output("date_folder", args.date)
    write_source_health_summary(source_checks)
    log(f"Done. Downloaded {len(downloaded)} new PDF(s), skipped {len(skipped)}.")
    blocking_checks = [
        check for check in source_checks
        if check.get("required_for_clean_zero") and check["status"] not in {"ok", "resumed"}
    ]
    if not downloaded and blocking_checks:
        names = ", ".join(f"{check['institution']}={check['status']}" for check in blocking_checks)
        github_warning(
            "Zero PDFs cannot be treated as a confirmed no-update run because "
            f"required source health is degraded: {names}"
        )
        return 2
    return 0


def main() -> int:
    # The context is lazy and disabled outside the selected cloud workflow.
    # It closes the per-batch client even when argument parsing or a source fails.
    from imf_cloud_browser import CloudImfBrowser
    with CloudImfBrowser(fetch_subscription=_fetch_subscription,
                         decode_subscription=_b64_text) as browser:
        return _main(browser)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        warn("interrupted")
        raise SystemExit(130)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
