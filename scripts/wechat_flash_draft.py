"""Bind a one-pass reading to its original exhibits and render the accepted layout."""

import hashlib
import html
import json
import re


from wechat_flash_receipt import load_receipt

MID_ALT = "KC桌面·知识星球"
INVITE = "欢迎扫码加入知识星球，阅读更多投行研报原文。"


def bound_reading(directory, markdown):
    root = directory.resolve()
    receipt = load_receipt(root)
    if receipt["markdown"] != markdown:
        raise ValueError("Flash receipt does not match the delivered Markdown")
    return [(row["token"], root / row["path"], row["source_sha256"]) for row in receipt["figures"]]


def guard_reason(directory, markdown):
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    for name in ("status.json", "translation_status.json"):
        path = directory / name
        if not path.is_file():
            continue
        status = json.loads(path.read_bytes())
        if not isinstance(status, dict) or "wechat_flash_guard" not in status:
            continue
        from sensitive_content_guard import refresh_flash_advisory
        guard = refresh_flash_advisory(directory, name, status=status, persist=False)["wechat_flash_guard"]
        if not isinstance(guard, dict) or guard.get("markdown_sha256") != digest:
            return "wechat_flash_guard_unbound"
        state = guard.get("state")
        if state != "passed":
            return "wechat_flash_guard_blocked" if state == "blocked" else "wechat_flash_guard_unavailable"
    return ""


def source_selection_matches(directory, submitted, available):
    """Allow the exact bound selection from any positions in the verified inventory."""
    source = (directory / "wechat_article.md").read_bytes().decode()
    selected = [digest for _, _, digest in bound_reading(directory, source)]
    return submitted == selected and set(selected).issubset(available)


def headline(markdown):
    lines = markdown.lstrip().splitlines()
    if not lines or not lines[0].startswith("# ") or not lines[0][2:].strip():
        raise ValueError("Missing Flash headline")
    return lines[0][2:].strip().replace("**", "")


def draft_title(markdown):
    """Select a complete, source-written headline for the 32-character draft/add field."""
    original = headline(markdown)
    if len(original) <= 32:
        return original
    match = re.match(r"^(.{1,24}?[：:｜|])\s*(.+)$", original)
    prefix, subject = (match[1], match[2]) if match else ("", original)
    limit = 32 - len(prefix)
    # Keep the entire contrast when equivalent shorter notation makes it fit.
    compact = re.sub(r"(?<!\d)((?:19|20))(\d{2})年?(?:至|到)\1(\d{2})年", r"\1\2–\3年", subject)
    compact = re.sub(r"(从|由)\d+(?:\.\d+)?(美元|港元|元)(上调|下调)(?:到|至)(\d+(?:\.\d+)?)\2",
                     r"\3至\4\2", compact)
    if len(compact) <= limit:
        return prefix + compact
    # Try whole leading clauses, preserving numeric groups such as 4,000万元.
    for boundary in reversed(list(re.finditer(r"[，；;。！？!?]|,(?!\d{3}(?!\d))", subject))):
        clause = subject[:boundary.start()].strip()
        if 4 <= len(clause) <= limit and not re.search(r"(?:如果|假如|假设|倘若|一旦|只要|若|当).{0,16}$|(?:之前|之后|以前|以后|之际|退役前|之下|期间|时)$", clause):
            return prefix + clause
    # When the premise depends on its following clause, use a complete finding
    # already present in the story. Rank headings by overlap with the original.
    headings = [line[3:].strip().replace("**", "") for line in markdown.splitlines() if line.startswith("## ")]
    candidates = [s for s in headings if 3 <= len(s) <= limit and not re.match(r"^(?:它|这笔|这一|上述|前者|后者)", s)]
    if candidates:
        def overlap(value):
            return sum(value[i:i + 2] in subject for i in range(len(value) - 1))
        return prefix + max(candidates, key=overlap)
    # An unpunctuated long title and long section heads offer no safe cut.
    # Use a complete company/product name if the original supplies one.
    for topic in re.findall(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9.-]*(?![A-Za-z0-9])", subject):
        if len(topic) > 1 and len(topic) + len("研报解读") <= limit:
            return prefix + topic + "研报解读"
    return prefix + ("本期研报的主要判断" if limit >= 9 else "研报解读")


def article_blocks(markdown, count):
    blocks = []
    found = []
    lines = markdown.strip().splitlines()
    headline(markdown)
    for raw in lines[1:]:
        s = raw.strip()
        if not s:
            continue
        if re.fullmatch(r"\[\[FIG[1-3]\]\]", s):
            blocks.append(("image", s))
            found.append(s)
        elif s.startswith("## "):
            blocks.append(("h2", s[3:].strip()))
        elif re.match(r"^#{1,6}\s+", s):
            blocks.append(("h2", re.sub(r"^#{1,6}\s+", "", s)))
        elif s.startswith("```"):
            continue
        else:
            blocks.append(("p", s))
    if sorted(found) != [f"[[FIG{n}]]" for n in range(1, count + 1)]:
        raise ValueError("Flash paragraph placements do not match its selected exhibits")
    sizes = [len(s.replace("**", "")) if kind != "image" else 0 for kind, s in blocks]
    headings = [i for i, (kind, _) in enumerate(blocks) if kind == "h2"]
    # Short source reports can support just one or two sections.
    breaks = headings[2:4] or headings[1:2] or [i for i, (kind, _) in enumerate(blocks) if i and kind == "p"]
    if not any(kind == "p" for kind, _ in blocks):
        raise ValueError("Flash article has no body for its middle card")
    middle = min(breaks, key=lambda i: abs(2 * sum(sizes[:i]) - sum(sizes))) if breaks else len(blocks)
    blocks.insert(middle, ("image", "mid"))
    return blocks


def inline(text):
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html.escape(text, quote=False))


class CompleteLayoutTooLarge(ValueError):
    """A distinct, content-free label for the group failure report."""


def minimal_layout(content):
    """Remove decorative styles only on our generated opening tags."""
    def simplify(match):
        tag = match.group(0)
        style = ' style="max-width:100%;height:auto"' if tag.startswith("<img ") else ""
        return re.sub(r' style="[^"]*"', style, tag)

    return re.sub(r"<(?:section|p|h2|img)\b[^<>]*>", simplify, content)


def render(markdown, count, pictures, brand_header, footer, report, after_note, *, max_chars, max_bytes):
    """Use actual WeChat CDN tags, compact only spacing when the payload needs it."""
    blocks = article_blocks(markdown, count)
    if not report or not pictures.get("mid") or not pictures.get("footer"):
        raise ValueError("Flash article requires its report title and both community cards")
    for compact in (False, True):
        para = "<p>" if compact else '<p style="margin:0 0 16px">'
        heading = '<h2 style="font-size:19px;line-height:1.5;margin:24px 0 14px;color:#17594d">'
        body = [brand_header, '<section data-kc-flash="1" style="color:#202631;font-size:16px;line-height:1.8">']
        for kind, value in blocks:
            if kind == "image":
                body.append(pictures[value])
            else:
                body.append((heading if kind == "h2" else para) + inline(value) + f"</{kind}>")
        body.extend((para + INVITE + "</p></section>", footer, pictures["footer"],
                     '<p style="margin:16px 0 0;color:#A3ABB8;font-size:12px;line-height:1.55;">本期研报　'
                     + html.escape(report) + "</p>", after_note))
        content = "".join(body)
        if len(content) <= max_chars and len(content.encode()) <= max_bytes:
            return content
    # Budget the final serialized HTML, including real asset URLs. Keep
    # every paragraph, heading, figure, credit, disclosure and source.
    minimal = minimal_layout(content)
    if len(minimal) <= max_chars and len(minimal.encode()) <= max_bytes:
        return minimal
    raise CompleteLayoutTooLarge("Complete Flash article exceeds the WeChat payload limit")
