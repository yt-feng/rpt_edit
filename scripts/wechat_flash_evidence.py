"""Optional one-search, one-fetch supplement for one-pass WeChat report articles."""

from datetime import date, datetime
import re
import time
from urllib.parse import urlsplit

import requests


def _tool(name, payload, key, trace, deadline):
    if time.monotonic() >= deadline:
        return {}
    try:
        with requests.post(
            "https://api.deepseek.com/v1/tools/" + name,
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

# Search terms come entirely from these public names and a short topic vocabulary.
# A report may narrow the set of hosts but cannot add a host or supply a query.
COMPANIES = (
    (
        "hds.co.jp",
        "Harmonic Drive Systems",
        r"Harmonic Drive(?: Systems)?|哈默纳科|哈默納科",
    ),
    ("tesla.com", "Tesla", r"Tesla|特斯拉"),
    ("asml.com", "ASML", r"ASML|阿斯麦"),
    ("lamresearch.com", "Lam Research", r"Lam Research|泛林"),
    ("kla.com", "KLA", r"KLA(?: Corporation)?|科磊|科天"),
    ("appliedmaterials.com", "Applied Materials", r"Applied Materials|应用材料"),
    ("micron.com", "Micron", r"Micron|美光"),
    ("tsmc.com", "TSMC", r"TSMC|Taiwan Semiconductor Manufacturing|台积电"),
    ("nvidia.com", "NVIDIA", r"NVIDIA|英伟达"),
    ("skhynix.com", "SK hynix", r"SK\s*hynix|海力士"),
    ("samsung.com", "Samsung Electronics", r"Samsung Electronics|三星电子"),
    ("intel.com", "Intel", r"Intel|英特尔"),
    ("amd.com", "AMD", r"AMD|Advanced Micro Devices|超威半导体"),
    ("microsoft.com", "Microsoft", r"Microsoft|微软"),
    ("apple.com", "Apple", r"Apple Inc\.?|Apple|苹果公司"),
    ("amazon.com", "Amazon", r"Amazon|亚马逊"),
)
TOPICS = (
    ("orders demand", r"orders?|order intake|backlog|bookings|订单|在手订单|受注"),
    ("capacity production", r"capacity|production|utilization|出货|产能|产量|生産能力"),
    (
        "capital expenditure",
        r"capital expenditur\w*|capex|capital spending|资本开支|资本支出|設備投資",
    ),
    ("prices margins", r"gross margin|selling price|毛利率|售价|粗利率"),
    ("revenue results", r"revenue|net sales|segment sales|营业收入|营收|売上高"),
)
DATE_TOKEN = r"(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日|(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+\d{4})"
DISCLOSURE = re.compile(
    r"results|earnings|presentation|annual report|financial|operating update|press release|业绩|财务|经营数据|決算",
    re.I,
)


def _date(value):
    value = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日", "%B %d, %Y", "%B %d %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:.*", value):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            pass
    return None


def _published(fetched, raw):
    for key in ("published_at", "published_date", "publication_date", "publish_time"):
        if day := _date(fetched.get(key)):
            return day
    # A single date or dateline near the start of the publisher document. Ignore
    # arbitrary dates mentioned later in the report or in the search snippet.
    for line in raw[:1600].splitlines()[:18]:
        if day := _date(line.strip(" *#")):
            return day
        m = re.match(
            r"(?:\s*[#*]*\s*(?:published(?: on)?|date|发布日期)[:：]?\s*|[A-Za-z .,-]{2,55}\s[—–]\s*)("
            + DATE_TOKEN
            + r")(?=$|\s*[|—–*]|\s+-\s)",
            line.strip(),
            re.I,
        )
        if m and (day := _date(m[1])):
            return day
    return None


def _official(url, allowed):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (
            parts.scheme == "https"
            and parts.netloc == host
            and any(host == d or host.endswith("." + d) for d in allowed)
            and bool(parts.path.strip("/"))
            and not re.search(r"[\\\s\x00-\x1f]", url)
        )
    except (TypeError, ValueError, AttributeError):
        return False


def collect(key, raw, domains, as_of):
    receipt = {"queries": [], "attempts": [], "documents": []}
    cutoff = _date(as_of)
    if not key or not cutoff:
        return receipt
    opening = raw[:18000]
    matches = []
    for home, name, aliases in COMPANIES:
        allowed = [d for d in domains if d == home or d.endswith("." + home)]
        # Match an actual standalone name (Intel must not match "intelligence").
        pattern = "|".join(f"(?<![a-z])(?:{a})(?![a-z])" for a in aliases.split("|"))
        hits = list(re.finditer(pattern, opening, re.I)) if allowed else []
        if hits:
            sections = [
                re.split(r"[.。\n]", opening[max(0, hit.start() - 45) : hit.start()])[
                    -1
                ]
                + hit[0]
                + re.split(r"[.。\n]", opening[hit.end() : hit.end() + 170])[0]
                for hit in hits
            ]
            coverage = sum(
                bool(
                    re.search(
                        r"target price|price target|reiterate.{0,20}(?:buy|hold|sell)|目标价|维持.{0,5}(?:买入|持有)",
                        part,
                        re.I,
                    )
                )
                for part in sections
            )
            matches.append(
                (-coverage, hits[0].start(), name, allowed, " ".join(sections))
            )
    if not matches:
        return receipt
    _, _, name, allowed, context = min(matches, key=lambda item: item[:2])
    relevant = [
        (query, pattern)
        for query, pattern in TOPICS
        if re.search(pattern, opening, re.I)
    ]
    if not relevant:
        return receipt
    relevant.sort(key=lambda term: not bool(re.search(term[1], context, re.I)))
    query = f"site:{allowed[0]} {name} {relevant[0][0]} financial results {cutoff.year}"
    receipt["queries"].append(query)
    trace = receipt["attempts"]
    deadline = time.monotonic() + 40
    result = _tool(
        "search",
        {"query": query, "count": 8, "need_content": False},
        key,
        trace,
        deadline,
    )
    candidates = []
    for hit in result.get("results") or []:
        if not isinstance(hit, dict) or not _official(hit.get("url"), allowed):
            continue
        title = str(hit.get("title") or "")
        path = urlsplit(hit["url"]).path
        day = _date(hit.get("date"))
        if day and day > cutoff or not DISCLOSURE.search(title + " " + path):
            continue
        score = sum(bool(re.search(p, title, re.I)) for _, p in relevant)
        candidates.append((score, day or date.min, hit))
    if not candidates:
        return receipt
    hit = max(candidates, key=lambda item: item[:2])[2]
    fetched = _tool("fetch", {"url": hit["url"]}, key, trace, deadline)
    url = fetched.get("url") or hit["url"]
    body = fetched.get("content")
    if not _official(url, allowed) or not isinstance(body, str):
        return receipt
    day = _published(fetched, body)
    if not day or day > cutoff:
        return receipt
    # Only keep a reported business figure on a topic present in the source.
    # A date or calendar year on a navigation page cannot supply the figure.
    metric = re.compile(
        r"\d[\d.,]*\s*(?:%|％|billion|million|thousand|m units|units|台|万台|亿|億|百万円)|(?:[$¥€￥]|JPY|USD|RMB)\s*\d",
        re.I,
    )
    excerpts = []
    for line in body[:120000].splitlines():
        for s in re.split(r"(?<=[。！？])|(?<=[.!?])\s+(?=[A-Z])", line):
            if (
                30 <= len(s) <= 1000
                and metric.search(s)
                and any(re.search(p, s, re.I) for _, p in relevant)
            ):
                excerpts.append(s.strip())
                if len(excerpts) == 2:
                    break
        if len(excerpts) == 2:
            break
    if excerpts:
        receipt["documents"].append(
            dict(
                title=str(fetched.get("title") or hit.get("title") or name)[:220],
                date=day.isoformat(),
                url=url,
                passage="\n".join(excerpts),
                method="deepseek_fetch",
            )
        )
    return receipt
