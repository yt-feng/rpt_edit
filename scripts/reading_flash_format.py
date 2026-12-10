"""Render a structured Flash response and place its supplied report figures."""

import json
import re


def _text(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} must contain text")
    if "[[" in value or "]]" in value:
        raise ValueError(f"{field} must not contain figure markers")
    return value.strip()


def _heading(value, field):
    line = _text(value, field)
    if len(line.splitlines()) != 1:
        raise ValueError(f"{field} must be a single nonempty heading")
    # A model sometimes repeats the Markdown heading prefix or emphasizes it.
    line = re.sub(r"^(?:#{1,6}\s*)+", "", line.replace("**", "")).strip()
    if not line:
        raise ValueError(f"{field} has an empty heading")
    return line


def _paragraphs(values, field):
    if not isinstance(values, list):
        raise ValueError(f"{field} must be a list of paragraphs")
    lines = []
    for value in values:
        for line in _text(value, field).splitlines():
            line = line.strip()
            if line:
                # Roles come from the JSON structure, never from accidental
                # Markdown heading prefixes inside a paragraph.
                line = re.sub(r"^(?:#{1,6}\s+)+", "", line)
                lines.append(line)
    return lines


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


def _placements(sections, proposed, count, captions, separate_figures=True):
    """Map (section, paragraph) to ordered figure numbers, using zero-based positions."""
    assigned = {}
    if captions is None:
        if not isinstance(proposed, list) or len(proposed) != count:
            raise ValueError(
                "figure_sections must assign each supplied figure to one section"
            )
        for n, section in enumerate(proposed, 1):
            if type(section) is not int or not 1 <= section <= len(sections):
                raise ValueError(
                    f"figure_sections entry {n} is outside the section range"
                )
            sec = section - 1
            offset = sum(
                len(numbers) for (s, _), numbers in assigned.items() if s == sec
            )
            key = sec, min(offset, len(sections[sec][1]) - 1)
            assigned.setdefault(key, []).append(n)
        return assigned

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
        if separate_figures and target in assigned:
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


def to_markdown(response, figure_count, captions=None, *, separate_figures=True):
    if type(figure_count) is not int or not 0 <= figure_count <= 5:
        raise ValueError("figure_count must be an integer from zero to five")
    if not isinstance(response, str):
        raise ValueError("Flash response must contain JSON text")
    raw = response.strip().removeprefix("\ufeff").strip()
    fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", raw, re.I | re.S)
    article = json.loads(fence[1] if fence else raw)
    if not isinstance(article, dict):
        raise ValueError("Flash response must be a JSON object")
    lines = ["# " + _heading(article.get("title"), "title")]
    lines.extend(_paragraphs(article.get("opening"), "opening"))

    sections = article.get("sections")
    if not isinstance(sections, list) or len(sections) < 3:
        raise ValueError("sections must contain at least three sections")
    normalized = []
    for section_number, section in enumerate(sections, 1):
        if not isinstance(section, dict):
            raise ValueError(f"Section {section_number} must be an object")
        heading = _heading(section.get("heading"), f"Section {section_number} heading")
        paragraphs = _paragraphs(
            section.get("paragraphs"), f"Section {section_number} paragraphs"
        )
        if not paragraphs:
            raise ValueError(f"Section {section_number} must contain a paragraph")
        normalized.append((heading, paragraphs))
    placements = _placements(
        normalized,
        article.get("figure_sections"),
        figure_count,
        captions,
        separate_figures,
    )
    return _render_sections(lines, normalized, placements)


def _render_sections(lines, sections, placements):
    for section, (heading, paragraphs) in enumerate(sections):
        if heading:
            lines.append("## " + heading)
        for i, paragraph in enumerate(paragraphs):
            lines.append(paragraph)
            lines.extend(f"[[FIG{fig}]]" for fig in placements.get((section, i), ()))
    return "\n\n".join(lines)


def from_markdown(response, captions):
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
    if not rows or not re.fullmatch(r"#\s+\S.*", rows[0]):
        raise ValueError("Expected a Markdown title beginning with #")
    intro = []
    sections = []
    current = intro
    for row in rows[1:]:
        if re.fullmatch(r"\[{1,2}FIG\s*\d+\]{1,2}|!\[[^\]]*\]\([^\n]*\)", row, re.I):
            continue
        if row.startswith("## "):
            current = []
            sections.append((row[3:], current))
        else:
            current.append(_text(row, "paragraph"))
    if len(sections) < 3 or any(not body for _, body in sections):
        raise ValueError("Expected at least three Markdown sections with paragraphs")

    # The opening participates in strong matches; the fallback never drops a
    # figure into the opening purely because of its position.
    count = len(captions)
    suggested = [1 + (2 * i + 1) * len(sections) // (2 * count) for i in range(count)]
    if intro:
        sections.insert(0, ("", intro))
        suggested = [section + 1 for section in suggested]
    placements = _placements(sections, suggested, count, captions)
    return _render_sections([rows[0]], sections, placements)
