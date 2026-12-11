"""Place original report figures in the Flash author's Markdown paragraphs."""

import re


# Comparable indicators in English exhibits and Chinese editorial paragraphs.
_METRICS = (
    r"market share|市占率|市场占有率|份额",
    r"(?:revenue|sales|营收|收入).{0,15}(?:mix|share|占比|占.{0,6}(?:销售额|收入))|account for.{0,45}(?:revenue|sales)",
    r"revenue|营收|营业收入|收入|销售额",
    r"gross margin|gross profit margin|毛利率",
    r"operating margin|营业利润率|经营利润率",
    r"net profit|net income|净利润",
    r"order book|backlog|new orders?|订单",
    r"shipments?|出货|交付",
    r"capacity|产能",
    r"average selling price|\basp\b|平均售价|均价|单价",
    r"inventory|inventories|库存",
    r"capital expenditure|\bcapex\b|资本开支|资本支出",
    r"cash flow|现金流",
    r"valuation|price.earnings|市盈率|估值",
    r"production|output volume|产量",
    r"utili[sz]ation|产能利用率|开工率",
    r"exports?|出口",
    r"imports?|进口",
)
_STOP = set(
    "figure exhibit chart source company research revenue market share estimate growth during account total compared expected will increased sales companies".split()
)


def _features(text):
    text = text.casefold().replace("％", "%")
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    text = re.sub(
        r"(?<![a-z0-9])(?:19|20)\d{2}(?:[ef])?(?![\d.%])|(?<!\w)\d{2}[ef]\b", "", text
    )
    nums = set()
    for number, percent in re.findall(r"(?<![a-z0-9])(\d+(?:\.\d+)?)\s*(%?)", text):
        # Ignore bare single digits (exhibit numbers, quarters, list labels).
        if percent or len(number) > 1:
            nums.add(number.removesuffix(".0") + percent)
    metrics = {i for i, pattern in enumerate(_METRICS) if re.search(pattern, text)}
    words = set(re.findall(r"\b[a-z][a-z0-9-]{2,}\b", text, flags=re.ASCII)) - _STOP
    chinese = {
        w[i : i + 3]
        for w in re.findall(r"[\u4e00-\u9fff]{3,}", text)
        for i in range(len(w) - 2)
    }
    return nums, metrics, words, chinese


def _score(caption, paragraph):
    numbers, metrics, words, chinese = (a & b for a, b in zip(caption, paragraph))
    return (
        sum(4 if n.endswith("%") else 2 for n in numbers)
        + 2 * min(3, len(metrics))
        + 2 * min(2, len(words))
        + min(4, len(chinese))
    )


def _caption_features(caption):
    # MinerU contexts may repeat the same caption, then include the next exhibit.
    caption = re.split(
        r"\b(?:figure|exhibit|chart)\s*\d+\s*[:.：]", caption, flags=re.I
    )
    text = caption[1] if len(caption) > 1 else caption[0]
    return _features(re.split(r"(?im)^\s*(?:source\s*:|来源[：:])", text)[0])


def _placements(sections, proposed, count, captions):
    """Map (section, paragraph) to ordered figure numbers, using zero-based positions."""
    assigned = {}
    if (
        not isinstance(captions, list)
        or len(captions) != count
        or not all(isinstance(c, str) for c in captions)
    ):
        raise ValueError("Expected one source caption per supplied figure")
    paragraphs = {
        (s, p): _features(text)
        for s, (_, body) in enumerate(sections)
        for p, text in enumerate(body)
    }
    headings = [_features(heading) for heading, _ in sections]
    for i, caption in enumerate(captions):
        cap = _caption_features(caption)
        scores = {
            pos: _score(cap, features) + min(2, _score(cap, headings[pos[0]]) / 3)
            for pos, features in paragraphs.items()
        }
        hint = proposed[i] if isinstance(proposed, list) and i < len(proposed) else None
        valid_hint = type(hint) is int and 1 <= hint <= len(sections)
        sec = (
            hint - 1
            if valid_hint
            else min(len(sections) - 1, (2 * i + 1) * len(sections) // (2 * count))
        )

        def rank(pos):
            return scores[pos], -len(assigned.get(pos, [])), -pos[0], -pos[1]

        local = max((pos for pos in scores if pos[0] == sec), key=rank)
        best = max(scores, key=rank)
        # One generic indicator or a shared year does not justify overriding a
        # supplied section. With no evidence, distribute across natural sections.
        if (
            best[0] != sec
            and scores[best] >= 5
            and scores[best] >= scores[local] + (2 if valid_hint else 1)
        ):
            target = best
        else:
            target = local
        if target in assigned:
            nearby = [
                pos
                for pos in scores
                if pos not in assigned and scores[pos] >= max(4, scores[target] - 1.5)
            ]
            if nearby:
                target = max(
                    nearby,
                    key=lambda pos: (
                        scores[pos],
                        pos[0] == target[0],
                        -pos[0],
                        -pos[1],
                    ),
                )
        assigned.setdefault(target, []).append(i + 1)
    return assigned


def _render_sections(lines, sections, placements):
    for section, (heading, paragraphs) in enumerate(sections):
        if heading:
            lines.append("## " + heading)
        for i, paragraph in enumerate(paragraphs):
            lines.append(paragraph)
            lines.extend(f"[[FIG{fig}]]" for fig in placements.get((section, i), ()))
    return "\n\n".join(lines)


def from_markdown(response, captions, *, fallback_title=""):
    """Keep the model's original title, headings and paragraphs; insert only selected figures."""
    if (
        not isinstance(response, str)
        or not isinstance(captions, list)
        or len(captions) > 5
    ):
        raise ValueError("Expected a Markdown response and up to five source captions")
    raw = response.strip().removeprefix("\ufeff").strip()
    fence = re.fullmatch(
        r"```(?:markdown|md)?[ \t]*\r?\n(.*?)\r?\n```", raw, re.I | re.S
    )
    rows = [
        line.strip()
        for line in (fence[1] if fence else raw).splitlines()
        if line.strip()
    ]
    if not rows:
        raise ValueError("Empty Flash article")
    first = rows[0]
    if not re.fullmatch(r"#\s+\S.*", first):
        title_line = re.fullmatch(r"#{1,6}\s*(.+)|\*\*(.+?)\*\*|标题[：:]\s*(.+)", first)
        if title_line:
            rows[0] = "# " + next(value for value in title_line.groups() if value)
        elif len(first) <= 64 and len(rows) > 1 and not first.endswith(("。", "；", "！")):
            rows[0] = "# " + first
        elif fallback_title.strip():
            rows.insert(0, "# " + fallback_title.strip())
        else:
            raise ValueError("Flash article needs a title")
    intro = []
    sections = []
    current = intro
    for row in rows[1:]:
        # The provider's Markdown is presentation. Actual exhibits are placed
        # deterministically from the verified report images below.
        row = re.sub(r"\[{1,2}FIG\s*\d+\]{1,2}|!\[[^\]]*\]\([^)]*\)", "", row, flags=re.I).strip()
        if not row or row.startswith("```"):
            continue
        heading = re.fullmatch(r"#{1,6}\s+(.+)", row)
        if heading:
            current = []
            sections.append((heading[1], current))
        else:
            current.append(row)
    sections = [(heading, body) for heading, body in sections if body]
    if not sections and not intro:
        raise ValueError("Flash article has no body text")
    # The opening participates in strong matches; the fallback never drops a
    # figure into the opening purely because of its position.
    count = len(captions)
    suggested = [1 + (2 * i + 1) * len(sections) // (2 * count) for i in range(count)]
    if intro:
        sections.insert(0, ("", intro))
        suggested = [min(section + 1, len(sections)) for section in suggested]
    placements = _placements(sections, suggested, count, captions)
    return _render_sections([rows[0]], sections, placements)
