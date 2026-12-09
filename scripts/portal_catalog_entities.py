"""Discover private candidate issuers from public report titles, without exporting search text."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import re
import unicodedata

from build_portal_suite_site import INSTITUTION_HUBS
from portal_discovery_quality import TICKERS, institution_prefix, research_entities
from portal_report_visibility import retired_report_ids, retirement_floor


MARKETS = {"OQ": "US", "UN": "US", "SS": "SH"}
STOCK = {"US": r"[A-Z]{1,5}(?:\.[A-Z])?", "HK": r"[0-9]{1,5}", "TW": r"[0-9]{4}", "JP": r"[0-9]{4}",
         "SH": r"6[0-9]{5}", "SZ": r"[03][0-9]{5}", "KS": r"[0-9]{6}", "KQ": r"[0-9]{6}"}
QUALIFIED = r"([A-Z0-9]{1,6}(?:\.[A-Z])?)\.(US|OQ|UN|HK|TW|SS|SH|SZ|JP|KS|KQ)"
TITLE_CODE = re.compile(r"\(\s*" + QUALIFIED + r"\s*\)", re.I)
QUERY_CODE = re.compile(r"(?<![A-Z0-9.])" + QUALIFIED + r"(?![A-Z0-9.])", re.I)
TOKENS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]")
NAME = re.compile(r"[A-Za-z\u3400-\u9fff][A-Za-z0-9\u3400-\u9fff &'.,-]{1,78}")
BOILERPLATE = re.compile(r"\b(?:sector|results?|earnings|weekly|update|outlook|report|research|upgrade|downgrade|forecast|valuation|coverage|thoughts|quarter|strategy|conference|initiation|views?|takeaways|preview|companies|f[1-4]q)\b|评级|业绩|季度|分析师|估值|报告|行业|策略|展望|要点|股票|覆盖", re.I)
CORPORATE_END = re.compile(r"(?:[, .]+(?:incorporated|corporation|limited|company|inc|corp|co|ltd|plc)|(?:股份有限公司|有限公司|公司))[., ]*$", re.I)
GENERIC = {"technology", "energy", "financial", "international", "group", "holdings", "market", "target", "next",
           "standard", "first", "global", "bank", "capital", "power", "industrial", "industries", "services", "china"}


def text(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def ticker(code, venue):
    venue = MARKETS.get(venue.upper(), venue.upper())
    code = code.upper()
    if venue not in STOCK or not re.fullmatch(STOCK[venue], code):
        return ""
    if code.isdecimal() and not int(code):
        return ""
    if venue == "HK":
        code = str(int(code)).zfill(4)
    return f"{code}.{venue}"


def named_issuer(title):
    title = text(title)
    matches = list(TITLE_CODE.finditer(title))
    if len(matches) != 1:
        return None
    mark = matches[0]
    symbol = ticker(*mark.groups())
    if not symbol:
        return None
    head = title[:mark.start()]
    _, end = institution_prefix(head, INSTITUTION_HUBS)
    name = head[end:].lstrip(" -–—:|").strip(" .")
    if (not NAME.fullmatch(name) or BOILERPLATE.search(name) or len(name.split()) > 9
            or re.search(r"\s-|-\s|[a-z]-[A-Z]|[a-z]{3,}\.[a-z]{2,}/", name)):
        return None
    base = name
    while (shorter := CORPORATE_END.sub("", base).strip(" .,")) != base:
        base = shorter
    words = tuple(TOKENS.findall(base.casefold()))
    if (not words or all(word in GENERIC or word.isdigit() for word in words)
            or any(word.isdigit() and len(word) > 1 for word in words)):
        return None
    return symbol, name, words


def catalog_entity_index(catalog, public_ids):
    """Require the same ticker for translated aliases and one unambiguous original name."""
    by_code, blocked, owner = {}, set(), {}
    for item in catalog["items"]:
        rid = item.get("id")
        if rid not in public_ids:
            continue
        original = named_issuer(item.get("title"))
        if not original:
            continue
        code, name, base = original
        translated = named_issuer(item.get("title_zh"))
        if translated and translated[0] != code:
            blocked.add(code)
            continue
        names = (original, translated) if translated else (original,)
        if code.split(".")[0] in TICKERS.values() or code in TICKERS.values() or any(research_entities(alias[1])[0] for alias in names):
            blocked.add(code)
            continue
        group = by_code.setdefault(code, {"bases": set(), "aliases": set(), "names": Counter(), "docs": {}})
        group["bases"].add(base)
        group["names"][name] += 1
        group["docs"][rid] = str(item.get("date_folder") or "")
        for _, alias, words in names:
            full_name = tuple(TOKENS.findall(alias.casefold()))
            # A shorter Chinese stem can identify a group, subsidiary or an
            # unrelated company. Require the complete observed Chinese name.
            alternatives = {full_name} if re.search(r"[\u3400-\u9fff]", alias) else {full_name, words}
            for term in alternatives:
                group["aliases"].add(term)
                if term not in owner:
                    owner[term] = code
                elif owner[term] != code:
                    owner[term] = None
    entries = {code: group for code, group in by_code.items() if code not in blocked and len(group["bases"]) == 1}
    trie, report_codes = {}, {}
    for code, group in entries.items():
        for rid in group["docs"]:
            report_codes[rid] = code
        for term in group["aliases"]:
            # Very short names remain discoverable using an explicit exchange-qualified code.
            if owner[term] != code or len("".join(term)) < (4 if any(w.isascii() for w in term) else 2):
                continue
            node = trie
            for part in term:
                node = node.setdefault(part, {})
            node[""] = code
    return entries, trie, report_codes


def match_query(query, entries, trie):
    normalized = text(query)[:240]
    codes = {value for match in QUERY_CODE.finditer(normalized) if (value := ticker(*match.groups())) in entries}
    tokens = TOKENS.findall(normalized.casefold())
    i = 0
    while i < len(tokens):
        node, j = trie.get(tokens[i]), i
        longest, next_token = None, i + 1
        while node:
            if "" in node:
                longest, next_token = node[""], j + 1
            j += 1
            node = node.get(tokens[j]) if j < len(tokens) else None
        if longest:
            codes.add(longest)
        i = next_token
    return codes


def discover(catalog, reports, sessions, referral_channel, match_landing, verify):
    entries, trie, report_codes = catalog_entity_index(catalog, reports)
    counts = defaultdict(Counter)
    arrivals = Counter()
    @lru_cache(maxsize=4096)
    def classify(query):
        return match_query(query, entries, trie)
    for session in sessions:
        if not session.key.startswith("session:"):
            continue
        searched = set()
        for event in session.events:
            if event.get("type") == "search":
                searched.update(classify(text(event.get("query"))[:240]))
        channel = referral_channel(session)
        _, path = match_landing(session, reports, {}) if channel else (set(), "")
        rid = path.removeprefix("/reports/").removesuffix(".html")
        landed = report_codes.get(rid)
        if landed:
            arrivals[rid] += 1
        for code in searched | ({landed} if landed else set()):
            counts[code]["signal_sessions"] += 1
            counts[code]["onsite_search_sessions"] += code in searched
            if code == landed:
                counts[code][channel] += 1
    qualified = sorted((c for c in counts if counts[c]["signal_sessions"] >= 3),
                       key=lambda c: (-counts[c]["signal_sessions"], c))
    def resolve(code):
        group = entries[code]
        ordered = sorted(group["docs"], key=lambda rid: (-arrivals[rid], -int(group["docs"][rid]) if group["docs"][rid].isdigit() else 0, rid))
        verified = []
        goal = 2 if counts[code]["signal_sessions"] >= 5 and len(ordered) >= 2 else 1
        for rid in ordered[:5]:
            path = f"/reports/{rid}.html"
            if verify(path):
                verified.append(path)
                if len(verified) == goal:
                    break
        return {"kind": "catalog_company", "provenance": "public_catalog_title", "ticker": code,
                       "name": sorted(group["names"], key=lambda name: (-group["names"][name], name))[0],
                       "public_reports": len(ordered), "verified_paths": verified, "landing_path": verified[0] if verified else None,
                       **{k: counts[code][k] for k in ("signal_sessions", "onsite_search_sessions", "search_referral_sessions", "ai_referral_sessions")}}
    with ThreadPoolExecutor(max_workers=5) as pool:
        return list(pool.map(resolve, qualified))


def validate_discovered(rows, catalog):
    if not isinstance(rows, list):
        raise ValueError("Invalid discovered issuer list")
    if not rows:
        return
    if not catalog:
        raise ValueError("Public catalog required to verify discovered issuers")
    blocked = retired_report_ids(catalog) | retirement_floor()
    public_ids = {r["id"] for r in catalog["items"] if isinstance(r.get("id"), str)
                  and re.fullmatch(r"[a-f0-9]{24}", r["id"]) and not r.get("member_only") and r["id"] not in blocked}
    entries, _, _ = catalog_entity_index(catalog, public_ids)
    seen = set()
    metrics = {"signal_sessions", "onsite_search_sessions", "search_referral_sessions", "ai_referral_sessions"}
    for row in rows:
        if set(row) != metrics | {"kind", "provenance", "ticker", "name", "public_reports", "verified_paths", "landing_path"}:
            raise ValueError("Unexpected discovered issuer field")
        code, paths = row["ticker"], row["verified_paths"]
        group = entries.get(code)
        if (row["kind"] != "catalog_company" or row["provenance"] != "public_catalog_title" or code in seen or not group
                or row["name"] not in group["names"] or type(row["public_reports"]) is not int
                or row["public_reports"] != len(group["docs"]) or any(type(row[k]) is not int or row[k] < 0 for k in metrics)
                or row["signal_sessions"] < 3 or any(row[k] > row["signal_sessions"] for k in metrics)
                or row["search_referral_sessions"] + row["ai_referral_sessions"] > row["signal_sessions"]
                or row["signal_sessions"] > sum(row[k] for k in metrics - {"signal_sessions"})):
            raise ValueError("Discovered issuer does not match public catalog or aggregate thresholds")
        if (not isinstance(paths, list) or len(set(paths)) != len(paths) or len(paths) > 2
                or any(not isinstance(p, str) or not re.fullmatch(r"/reports/[a-f0-9]{24}\.html", p)
                       or p[9:-5] not in group["docs"] for p in paths)
                or row["landing_path"] != (paths[0] if paths else None)):
            raise ValueError("Invalid discovered issuer evidence")
        seen.add(code)
