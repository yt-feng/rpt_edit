"""Primary-source retrieval for the semiconductor reading experiment.

Topics and public document locators are editorial inputs. Search snippets and
editorial claims never enter the passages. Keep the retrieval log separate.
"""

from __future__ import annotations

import hashlib
import queue
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import requests

API = "https://api.deepseek.com/v1/tools/"
SEC = "https://www.sec.gov/Archives/edgar/data/"
# Public starting points, also tried if the search index misses a filing.
TOPICS = {
    "asml_history": (
        "site:asml.com 2023 ASML China DUV backlog delayed shipments orders customers",
        r"China|Chinese",
        r"backlog|unfulfilled|unmet|push(?:ed)? out|delayed|postpon|reschedul|shift|catch.up|fill|utilization",
        r"DUV|demand|orders|shipments|delivery|capacity",
        [
            (
                SEC + "937966/000093796624000008/R14.htm",
                "ASML 2023 annual report, geographic revenue disclosure",
            ),
            (
                SEC + "937966/000093796624000008/asml-20231231.htm",
                "ASML 2023 annual report",
            ),
            (
                SEC + "937966/000093796624000010/a2023annualreportbasedon.htm",
                "ASML 2023 IFRS annual report",
            ),
        ],
    ),
    "asml_recent": (
        "site:asml.com ASML Q3 2026 results order book customer demand upgrades supply 2027 2028",
        r"2027|2028|productivity upgrades",
        r"order book|supply|upgrades|meet the demand|visibility",
        r"customers|capacity|immersion|EUV|DUV|installed base",
        [
            (
                "https://investor.asml.com/news-releases/news-release-details/asml-reports-eu11.7-billion-total-net-sales-and-eu5.0-billion-net-income-q3-2026",
                "ASML Q3 2026 results",
            ),
            (
                SEC + "937966/000162828026065813/pressreleasefinancialresul.htm",
                "ASML Q3 2026 results filed with SEC",
            ),
        ],
    ),
    "applied": (
        "site:ir.appliedmaterials.com Q4 2024 earnings prepared remarks wafers per month gate all around served market",
        r"wafers?|wafer starts|WSPM",
        r"100,?000|100K|served market|addressable|billion|million",
        r"gate.all.around|GAA|FinFET|DRAM|capacity|per month",
        [
            (
                "https://ir.appliedmaterials.com/static-files/6b3eec28-ce0e-4053-a60d-dae2bd321158",
                "Applied Materials FY2024 Q4 earnings remarks",
            )
        ],
    ),
    "micron": (
        "site:investors.micron.com fiscal Q2 2024 prepared remarks HBM3E DDR5 wafer supply trade ratio",
        r"HBM",
        r"wafer|trade ratio|DDR5",
        r"capacity|supply|equivalent|bit|yield",
        [
            (
                "https://investors.micron.com/static-files/1a8d6c22-3b89-4806-930c-d30cbcd270d5",
                "Micron FY2024 Q2 earnings remarks",
            )
        ],
    ),
}
DOMAINS = ("asml.com", "appliedmaterials.com", "micron.com", "sec.gov")
LIMIT = 18 * 1024 * 1024


def _public(url):
    try:
        u = urlsplit(url)
        host = u.hostname or ""
        if (
            u.scheme != "https"
            or u.netloc.lower() != host
            or u.query
            or not any(host == d or host.endswith("." + d) for d in DOMAINS)
            or not re.fullmatch(r"[a-z0-9.-]+", host)
            or not u.path.startswith("/")
            or re.search(r"[\\\s\x00-\x1f]", u.path)
        ):
            return ""
        if host.endswith("sec.gov") and not u.path.startswith("/Archives/edgar/data/"):
            return ""
        return u._replace(fragment="").geturl()
    except (TypeError, ValueError, AttributeError):
        return ""


def _plain(s):
    return " ".join(str(s or "").split())


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _tool(name, payload, key, trace, deadline):
    if time.monotonic() >= deadline:
        return {}
    try:
        with requests.post(
            API + name,
            json=payload,
            headers={"Authorization": "Bearer " + key},
            allow_redirects=False,
            timeout=(4, 16),
        ) as r:
            trace.append([name, r.status_code])
            data = r.json() if r.status_code == 200 else {}
            return data if isinstance(data, dict) else {}
    except (requests.RequestException, ValueError) as exc:
        trace.append([name, type(exc).__name__])
        return {}


def _official(url, trace, deadline):
    """Never forward a service credential or follow an unchecked redirect."""
    from bs4 import BeautifulSoup

    for _ in range(4):
        if not url or time.monotonic() >= deadline:
            return None
        with requests.get(
            url,
            stream=True,
            allow_redirects=False,
            timeout=(4, 10),
            headers={"User-Agent": "KCDeskResearch/1.0 (public corporate filings)"},
        ) as r:
            trace.append(["publisher_https", r.status_code, url])
            if r.is_redirect:
                url = _public(urljoin(url, r.headers["Location"]))
                continue
            if r.status_code != 200:
                return None
            raw = bytearray()
            for chunk in r.iter_content(65536):
                raw.extend(chunk)
                if len(raw) > LIMIT or time.monotonic() >= deadline:
                    return None
            if raw.startswith(b"%PDF"):
                # PyMuPDF is not thread safe. Serialize parsing across workers.
                with _PDF_LOCK:
                    import pymupdf

                    with pymupdf.open(stream=bytes(raw), filetype="pdf") as doc:
                        pages = [
                            (i + 1, _plain(page.get_text()))
                            for i, page in enumerate(doc.pages(stop=min(len(doc), 400)))
                        ]
                        return url, doc.metadata.get("title", ""), pages
            if "html" not in r.headers.get("Content-Type", "").lower():
                return None
            soup = BeautifulSoup(bytes(raw), "html.parser")
            title = soup.title.get_text(" ", strip=True) if soup.title else ""
            for tag in soup.select(
                "script,style,nav,footer,form,svg,template,noscript,[hidden],ix\\:header"
            ):
                tag.decompose()
            return url, title, [(None, _plain(soup.get_text(" ")))]
    return None


_PDF_LOCK = threading.Lock()


def _extract(topic, pages):
    """Rank short verbatim windows, preserving order, offsets and PDF pages."""
    _, a, b, c, _ = TOPICS[topic]
    patterns = [re.compile(p, re.I) for p in (a, b, c)]
    choices = []
    for page, text in pages:
        if len(text) < 90:
            continue
        # Anchor at both the subject and mechanism, so a long filing's early
        # mention of a country cannot crowd out its operating discussion.
        positions = {m.start() for pat in patterns[:2] for m in pat.finditer(text)}
        for pos in sorted(positions)[:6000]:
            start = max(0, pos - 410)
            end = min(len(text), pos + 520)
            if start:
                boundary = text.find(". ", start, start + 220)
                start = boundary + 2 if boundary >= 0 else start
            if end < len(text):
                boundary = text.rfind(". ", max(pos + 100, end - 220), end)
                if boundary >= 0:
                    end = boundary + 1
            part = text[start:end].strip()
            counts = [
                len(set(m[0].lower() for m in p.finditer(part))) for p in patterns
            ]
            if not (counts[0] and counts[1]) or len(part) < 90:
                continue
            score = sum(min(6, n) for n in counts) + int(bool(re.search(r"\d", part)))
            if topic == "asml_history":
                score += 6 * bool(
                    re.search(
                        r"push(?:ed)? out|unfulfilled|unmet|reschedul|postpon|shifted|catch.up|delayed|able to (?:ship|serve|fulfill)|demand.*?exceeded",
                        part,
                        re.I,
                    )
                )
                score += 2 * bool(re.search(r"2023", part))
                score += 12 * bool(
                    re.search(r"catch.up|previously unfulfilled", part, re.I)
                )
            if topic == "asml_recent":
                score += 6 * bool(
                    re.search(
                        r"not fully meet|productivity upgrades|order book momentum",
                        part,
                        re.I,
                    )
                )
            if topic == "micron":
                score += 8 * bool(re.search(r"DDR5|trade ratio", part, re.I))
            if topic == "applied":
                score += 8 * bool(re.search(r"100,?000|100K|per month", part, re.I))
            if re.search(
                r"forward.looking statements|actual results may|risk factors|safe harbor|enable javascript|access denied",
                part,
                re.I,
            ):
                score -= 14
            if score > 2:
                choices.append((score, page, start, end, part))
    selected = []
    for choice in sorted(choices, key=lambda x: -x[0]):
        _, page, start, end, part = choice
        if any(
            (p == page and s < end and start < e) or part == old
            for _, p, s, e, old in selected
        ):
            continue
        selected.append(choice)
        if len(selected) == 4:
            break
    return selected


def _read(topic, url, title, key, log, deadline):
    trace = log["attempts"]
    fetched = _tool("fetch", {"url": url}, key, trace, deadline)
    actual = _public(fetched.get("url") or url)
    content = fetched.get("content")
    picks = (
        _extract(topic, [(None, _plain(content))])
        if actual and isinstance(content, str)
        else []
    )
    method = "deepseek_fetch"
    fetched_title = fetched.get("title")
    # Fetch can return just the cover or early pages of a long filing.
    if not picks or (
        topic == "asml_history"
        and not any(
            re.search(r"catch.up|unfulfilled|backlog", part, re.I) for *_, part in picks
        )
    ):
        try:
            data = _official(url, trace, deadline)
        except Exception as exc:
            trace.append(["publisher_https", type(exc).__name__])
            data = None
        if data:
            direct = _extract(topic, data[2])
            if direct and (not picks or direct[0][0] > picks[0][0]):
                actual, fetched_title, picks, method = (
                    data[0],
                    data[1],
                    direct,
                    "publisher_https",
                )
    if not picks:
        return None
    log.update(method=method, resolved_url=actual, relevant_spans=len(picks))
    label = title if log["origin"] == "official_locator" else fetched_title or title
    return {
        "topic": topic,
        "url": actual,
        "title": _plain(label or actual)[:220],
        "method": method,
        "spans": picks,
    }


def _pack(found):
    # First admit the strongest disclosure per topic, then additional distinct
    # documents. A repeated SEC copy of the same release is not new evidence.
    ranked = sorted(found, key=lambda row: (-row["spans"][0][0], row["url"]))
    ordered = [
        next(row for row in ranked if row["topic"] == t)
        for t in TOPICS
        if any(row["topic"] == t for row in ranked)
    ]
    ordered += [row for row in ranked if row not in ordered]
    docs, audit, seen_urls, seen_spans = [], [], set(), set()
    remaining = 24500
    releases = set()
    for row in ordered:
        release = row["url"]
        if "ASML 2023" in row["title"] and "annual report" in row["title"]:
            release = "ASML FY23 annual disclosure"
        elif "ASML Q3 2026 results" in row["title"]:
            release = "ASML Q3 2026 release"
        if release in releases or row["url"] in seen_urls or len(docs) >= 8:
            continue
        selected = []
        budget = min(3950, remaining - len(row["title"]) - len(row["url"]))
        for score, page, start, end, part in row["spans"]:
            identity = _sha(re.sub(r"\W", "", part.lower()))
            if identity in seen_spans or len(part) + 25 > budget:
                continue
            selected.append((page, start, end, part))
            seen_spans.add(identity)
            budget -= len(part) + 25
        if not selected:
            continue
        selected.sort(key=lambda s: ((s[0] or 0), s[1]))
        passage = "\n[…]\n".join(
            (f"[PDF p. {page}] " if page else "") + part
            for page, _, _, part in selected
        )
        docs.append(dict(title=row["title"], url=row["url"], passage=passage))
        remaining -= sum(map(len, docs[-1].values()))
        seen_urls.add(row["url"])
        releases.add(release)
        audit.append(
            dict(
                topic=row["topic"],
                url=row["url"],
                method=row["method"],
                passage_sha256=_sha(passage),
                normalized_spans=[
                    dict(page=p, start=s, end=e, sha256=_sha(part))
                    for p, s, e, part in selected
                ],
            )
        )
    return docs, audit


def collect(key, queries=()):
    """Return model inputs plus a JSON retrieval receipt, even on partial failure."""
    if not key:
        raise ValueError("DeepSeek credential required")
    start = time.monotonic()
    deadline = start + 110
    result = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "searches": [],
        "reads": [],
    }
    tasks, done = queue.Queue(), queue.Queue()
    scheduled, found = set(), []

    def submit(topic, url, title, origin):
        if not url or url in scheduled:
            return
        scheduled.add(url)
        tasks.put((topic, url, title, origin))

    for idx, (topic, (query, _, _, _, seeds)) in enumerate(TOPICS.items()):
        if idx < len(queries):
            query = query.split()[0] + " " + queries[idx]
        tasks.put((topic, "", query, "search"))
        for url, title in seeds:
            submit(topic, _public(url), title, "official_locator")

    def worker():
        while time.monotonic() < deadline:
            task = tasks.get()
            if task is None:
                return
            topic, url, title, origin = task
            log = dict(topic=topic, origin=origin, attempts=[])
            try:
                if url:
                    log["url"] = url
                    data = _read(topic, url, title, key, log, deadline)
                else:
                    log["query"] = title
                    hits = (
                        _tool(
                            "search",
                            {"query": title, "count": 12, "need_content": False},
                            key,
                            log["attempts"],
                            deadline,
                        ).get("results")
                        or []
                    )
                    data = []
                    for hit in hits if isinstance(hits, list) else []:
                        if not isinstance(hit, dict):
                            continue
                        candidate = _public(hit.get("url"))
                        label = _plain(hit.get("title"))[:220]
                        year = {"asml_history": "2023", "asml_recent": "2026"}.get(
                            topic, r"202[3456]"
                        )
                        if (
                            not candidate
                            or not label
                            or not re.search(
                                year, label + candidate + str(hit.get("date") or "")
                            )
                        ):
                            continue
                        if str(hit.get("date") or "")[:10] > "2026-12-08" or re.search(
                            r"202[7-9]-\d\d-\d\d", candidate
                        ):
                            continue
                        data.append((candidate, label))
                    log["official_hits"] = [u for u, _ in data]
            except Exception as exc:
                log["error"] = type(exc).__name__
                data = None
            done.put((log, data))

    # Daemon workers keep slow publishers from blocking the caller past the
    # wall deadline. Only the caller mutates the returned receipt.
    for _ in range(6):
        threading.Thread(target=worker, daemon=True).start()
    outstanding = len(TOPICS) + len(scheduled)
    while outstanding and time.monotonic() < deadline:
        try:
            log, data = done.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            break
        outstanding -= 1
        if log["origin"] == "search":
            result["searches"].append(log)
            before = len(scheduled)
            for url, title in data or []:
                submit(log["topic"], url, title, "deepseek_search")
                if len(scheduled) - before == 2:
                    break
            outstanding += len(scheduled) - before
        else:
            result["reads"].append(log)
            if data:
                found.append(data)
    for _ in range(6):
        tasks.put(None)
    docs, audit = _pack(found)
    result.update(
        documents=docs,
        sources=audit,
        retrieved_count=len(docs),
        passage_chars=sum(len(d["passage"]) for d in docs),
        unfinished=outstanding,
        elapsed_seconds=round(time.monotonic() - start, 2),
    )
    return result
