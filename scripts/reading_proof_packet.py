"""Select original exhibits and an ordered excerpt within a UTF-8 byte budget."""

from __future__ import annotations

import html
import re

# Independent dimensions help avoid using three variants of the same revenue chart.
DIMENSIONS = [
    re.compile(pattern, re.I)
    for pattern in (
        r"market share|份额|市占率|concentration|集中度",
        r"capacity|utili[sz]ation|inventory|inventories|backlog|supply|production|产能|利用率|库存|供给|供需|产量",
        r"orders?|shipments?|sales|revenues?|demand|imports?|exports?|订单|销量|出货|需求|营收|收入|进出口",
        r"margins?|profits?|earnings|cash flow|costs?|\b[eo]ps\b|利润|盈利|现金流|成本|毛利",
        r"prices?|yields?|spread|inflation|interest rate|\basp\b|价格|利率|利差|收益率|物价",
        r"investment|flows?|positioning|exposure|credit|debt|capex|资本开支|投资|敞口|持仓|资金|债务",
        r"survey|respondents?|scenario|penetration|adoption|poll|调查|受访|情景|普及率|渗透率",
    )
]
COMPARE = re.compile(
    r"forecast|estimate|expect|revis|change|grew|growth|declin|increase|improv|cut|recover|accelerat|decelerat|versus|compared|between|driven|because|due to|同比|预计|预测|增长|下降|上调|下调|变化|回升|取决于|由于|低于|高于",
    re.I,
)
NUMBER = re.compile(r"\d(?:[\d.,]*\d)?(?:\s*[%％倍亿万]|\b)")
YEARS = re.compile(r"\b(?:19|20)\d{2}(?:[efap]|\b)|(?:19|20)\d{2}年", re.I)
FURNITURE = re.compile(
    r"important (?:research )?disclosures?|regulatory disclosures?|analyst certification|conflicts? of interest|rating (?:definitions?|dispersion|distribution)|(?:stock |investment )?ratings? (?:histor(?:y|ies)|system)|historical (?:recommendations?|ratings?)|historical (?:target|price target)|price target histor|past recommendations|valuation methodolog|target price methodolog|terms (?:of use|and conditions)|legal (?:notic|disclos|disclaim)|references cited|disclaimer|do(?:es)? (?:and seeks|not constitute)|all rights reserved|评级说明|历史评级|评级分布|估值方法|研究员声明|声明与披露|免责(?:声明|条款)|法律声明|利益冲突|版权声明",
    re.I,
)
TERMINAL_LEGAL = re.compile(
    r"^(?:#{1,6}\s*)?(?:important (?:research )?disclosures?|analyst certification|regulatory disclosures?|disclaimers?|免责声明|重要披露)\s*[:：]?$",
    re.I,
)
ARCHIVE = re.compile(
    r"^(?:links? to |list of previous |previous (?:research|reports)|related research reports|参考文献|历史报告|往期报告|延伸阅读)",
    re.I,
)
CONTACT = re.compile(
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}|^\s*\+\d[\s\d()-]{8,}|^\s*(?:research (?:analyst|associate)|source|sources|资料来源|数据来源)\s*(?:[:：]|$)",
    re.I,
)
IMAGE = re.compile(
    r"!\[[^\]\n]*\]\([^\n]*?\)|<img\b[^>]*>|(?:images|assets)/[^\s)>]+", re.I
)
FIGURE = re.compile(
    r"^(?:fig(?:ure)?\.?|exhibit|chart|table|图表?|表)\s*\d+\s*[:.：－–-]?\s*", re.I
)
TABLE = re.compile(r"<table\b[^>]*>(.*?)(?:</table\s*>|\Z)", re.I | re.S)
ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr\s*>", re.I | re.S)
CELL = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]\s*>", re.I | re.S)
TAG = re.compile(r"<[A-Za-z!/][^>]*>")
SPACE = re.compile(r"\s+")
HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
TEXT_TERMS = re.compile(r"[a-z]{3,}|[\u3400-\u9fff]+", re.I)
STOP = set(
    "for the and with from this that figure exhibit chart table source company data report total".split()
)


def _terms(text):
    result = set()
    for term in TEXT_TERMS.findall(text.lower()):
        if term in STOP:
            continue
        if "\u3400" <= term[0] <= "\u9fff" and len(term) > 1:
            result.update(term[i : i + 2] for i in range(len(term) - 1))
        else:
            result.add(term)
    return result


def _dimensions(text):
    return {i for i, pattern in enumerate(DIMENSIONS) if pattern.search(text)}


def select_indices(candidates, limit=3):
    """Return candidate positions in document order. No image or network calls."""
    remaining = {}
    seen = set()
    for index, candidate in enumerate(candidates):
        lines = [
            line.strip()
            for line in IMAGE.sub("", candidate.get("context") or "").splitlines()
            if line.strip()
        ]
        if not lines:
            continue
        # The MinerU sidecar puts its validated caption first. Without one,
        # retain the first nearby figure caption rather than a path fragment.
        first = next((line for line in lines if FIGURE.match(line)), lines[0])
        title = FIGURE.sub("", first)[:640]
        normalized = SPACE.sub(" ", title.casefold()).strip()
        if (
            not normalized
            or normalized in seen
            or FURNITURE.search(title)
            or ARCHIVE.search(title)
        ):
            continue
        seen.add(normalized)
        dims = _dimensions(title)
        terms = _terms(title)
        if len(terms) < 2:
            continue
        score = (
            (2 if dims else 0)
            + min(2, len(dims))
            + bool(YEARS.search(title))
            + bool(NUMBER.search(title))
            + bool(COMPARE.search(title))
        )
        remaining[index] = (score, dims, terms)
    selected = []
    covered = set()
    previous = []
    while remaining and len(selected) < min(limit, 3):

        def rank(index):
            score, dims, terms = remaining[index]
            overlap = max(
                (len(terms & other) / len(terms | other) for other in previous),
                default=0,
            )
            return score + 2 * len(dims - covered) - 6 * overlap, -index

        choice = max(remaining, key=rank)
        _, dims, terms = remaining.pop(choice)
        selected.append(choice)
        covered.update(dims)
        previous.append(terms)
    return sorted(selected)


def _small_table(match):
    # Dense model output and pages of quarterly financials bloat prompts.
    # Keep complete small comparisons including their labels and headers.
    data = match[1]
    if len(data) > 4500:
        return "\n"
    rows = []
    for row in ROW.findall(data):
        cells = [
            SPACE.sub(" ", html.unescape(TAG.sub(" ", cell))).strip()
            for cell in CELL.findall(row)
        ]
        if len(cells) > 8 or any(len(c) > 130 for c in cells):
            return "\n"
        if cells:
            rows.append(" | ".join(cells))
    if not 1 <= len(rows) <= 8:
        return "\n"
    return "\n" + " / ".join(rows) + "\n"


def _utf8_prefix(text, limit):
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip()


def named_decisions(raw, byte_limit=2600):
    """Preserve the issuer's own changes under their original company headings."""
    change = re.compile(
        r"^(?:we\s+(?:(?:modestly|marginally|slightly)\s+)?"
        r"(?:raise|cut|lower|lift|upgrade|downgrade|increase|reduce|revise)\b.{0,110}"
        r"(?:forecast|estimate|target price)|our\b.{0,32}target price (?:consists|comprises)|"
        r"我们(?:上调|上修|调高|下调|下修|调低).{0,50}(?:目标价|预测))", re.I)
    aliases = re.compile(r"\b([A-Z][A-Za-z0-9-]*(?: [A-Z][A-Za-z0-9-]*){0,3})\s*[（(]([\u3400-\u9fff]{2,12})(?=[;，,）)])")
    names = list(dict.fromkeys(name + " (" + local + ")" for name, local in aliases.findall(raw[:100000])))
    chosen = [" / ".join(names[:12])] if names else []
    current, last = "", None
    for line in raw.splitlines():
        line = line.strip()
        if heading := HEADING.match(line):
            current = heading[2]
        elif change.search(line):
            part = _utf8_prefix(line, 520)
            if current != last:
                part = _utf8_prefix(current, 170) + "\n" + part
            if len(("\n".join(chosen + [part])).encode()) <= byte_limit:
                chosen.append(part)
                last = current
    return _utf8_prefix("\n".join(chosen), byte_limit)


def _passages(raw):
    text = html.unescape(TAG.sub(" ", IMAGE.sub("", TABLE.sub(_small_table, raw))))
    blocks = []
    skipped_section = 0
    section = ""
    seen = set()
    lines = text.splitlines()
    for n, rawline in enumerate(lines):
        line = SPACE.sub(" ", rawline).strip()
        if not line:
            continue
        if n >= len(lines) // 2 and TERMINAL_LEGAL.fullmatch(line):
            break
        heading = HEADING.match(line)
        if heading:
            depth, label = len(heading[1]), heading[2]
            if FURNITURE.search(label) or ARCHIVE.search(label):
                skipped_section = depth
                continue
            if skipped_section and depth > skipped_section:
                continue
            skipped_section = 0
            section = label
        elif len(line) < 110 and (FURNITURE.search(line) or ARCHIVE.search(line)):
            skipped_section = 6
            continue
        if skipped_section or FURNITURE.search(line) or CONTACT.search(line):
            continue
        if not heading and len(line) > 50 and line.count("|") > 10:
            continue
        if re.match(r"^(?:https?://|\{PLACEHOLDER|[-|\s]+$)", line, re.I):
            continue
        # A single badly wrapped OCR line should not displace material from
        # the second half of a report. Preserve complete sentences when possible.
        chunks = []
        part = ""
        for sentence in re.split(r"(?<=[。！？])\s*|(?<=[.!?])\s+(?=[A-Z0-9])", line):
            if len(part) + len(sentence) > 1250 and part:
                chunks.append(part)
                part = ""
            part = (part + " " + sentence).strip()
        if part:
            chunks.append(part)
        for value in chunks:
            if len(value) > 3500:
                if sum(ch.isdigit() for ch in value) > len(value) * 0.22:
                    continue
                value = _utf8_prefix(value, 2200)
            key = value.casefold()
            if key in seen:
                continue
            seen.add(key)
            if len(value) > 60 and sum(c.isdigit() for c in value) > len(value) * 0.43:
                continue
            blocks.append((section, value))
    return blocks


def source_packet(raw, byte_limit=26000):
    """Keep opening and distributed analytical passages, in their original order."""
    if byte_limit <= 0:
        return ""
    blocks = _passages(raw)
    selected = set()
    used = 0

    def add(i, cap):
        nonlocal used
        cost = len(blocks[i][1].encode("utf-8")) + (2 if selected else 0)
        if used + cost <= cap:
            selected.add(i)
            used += cost
            return True
        return False

    opening = min(6000, byte_limit // 4)
    for i in range(len(blocks)):
        if not add(i, opening):
            break
    # Rank within each fifth, taking one passage per turn. Prioritise the
    # report's analysis and concrete operating evidence over recurring tables.
    bands = []
    for band in range(5):
        start = len(blocks) * band // 5
        stop = len(blocks) * (band + 1) // 5

        def rank(i):
            section, value = blocks[i]
            return (
                min(len(_dimensions(value)), 3)
                + min(3, len(COMPARE.findall(value)))
                + min(3, len(NUMBER.findall(value)))
                + bool(YEARS.search(value))
                + int(80 <= len(value) <= 1200)
                - 3 * value.startswith("#")
                - 2 * ("|" in value)
                - 2 * bool(FIGURE.match(value)),
                -i,
            )

        ranked = sorted(
            (i for i in range(start, stop) if i not in selected), key=rank, reverse=True
        )
        bands.append(iter(ranked))
    while bands:
        pending = []
        for band in bands:
            i = next(band, None)
            if i is not None:
                add(i, byte_limit)
                pending.append(band)
        bands = pending
    if not selected:
        return _utf8_prefix(blocks[0][1], byte_limit) if blocks else ""
    return "\n\n".join(blocks[i][1] for i in sorted(selected))
