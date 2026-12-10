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
        guard = status["wechat_flash_guard"]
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
        elif "[[" in s or "]]" in s or s.startswith(("#", "```")):
            raise ValueError("Unexpected markup in Flash article")
        else:
            blocks.append(("p", s))
    if sorted(found) != [f"[[FIG{n}]]" for n in range(1, count + 1)]:
        raise ValueError("Flash paragraph placements do not match its selected exhibits")
    sizes = [len(s.replace("**", "")) if kind != "image" else 0 for kind, s in blocks]
    headings = [i for i, (kind, _) in enumerate(blocks) if kind == "h2"]
    if len(headings) < 3:
        raise ValueError("Flash article missing section for its middle card")
    middle = min(headings[2:4], key=lambda i: abs(2 * sum(sizes[:i]) - sum(sizes)))
    blocks.insert(middle, ("image", "mid"))
    return blocks


def inline(text):
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html.escape(text, quote=False))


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
    raise ValueError("Complete Flash article exceeds the WeChat payload limit")
