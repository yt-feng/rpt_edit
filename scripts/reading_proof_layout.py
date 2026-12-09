"""Offline WeChat proof with optional report metadata. Never trim the copy."""

import base64
import hashlib
import html
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re

from PIL import Image

REPORT = "摩根士丹利｜Semiconductor Capital Equipment 2027 Outlook: Do we need cuts?（2026年12月2日）"
INVITE = "欢迎扫码加入知识星球，阅读更多投行研报原文。"
NOTICE = "——人工智能免责声明（部分内容由人工智能工具辅助生成）"
CREDITS = ("撰稿：Mia", "责编：KC", "排版：胡桃")
UPDATE = "更新信息参见" + "".join(("kc", "desk", ".com"))
FILES = {
    "FIG1": "chart1.png",
    "FIG2": "chart2.png",
    "FIG3": "chart3.png",
    "mid": "mid.jpg",
    "footer": "footer.jpg",
}
ALT = {
    "FIG1": "图1　设备三巨头的股价、盈利预测与市盈率",
    "FIG2": "图2　2028年三种情景下的设备支出与估值",
    "FIG3": "图3　不同设备市场的支出增速",
    "mid": "KC桌面·知识星球",
    "footer": "KC桌面",
}
URL_CHARS = 247
BYTE_LIMIT, CHAR_LIMIT = 18000, 19500


def inline(text):
    marked = re.sub(
        r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html.escape(text, quote=False)
    )
    if "**" in marked:
        raise ValueError("Unpaired bold marker")
    return marked


def metadata(root):
    path = root / "meta.json"
    if not path.exists():
        return REPORT, CREDITS, ALT, FILES
    meta = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(meta, dict):
        raise ValueError("Expected an object in meta.json")
    figures = meta.get("figures")
    if not isinstance(figures, list) or not 1 <= len(figures) <= 5:
        raise ValueError("Expected one to five figure captions")
    report, author = meta.get("report"), meta.get("author")
    for value in (report, author, *figures):
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError("Expected non-empty report, author and figure captions")
    alt = {f"FIG{i}": label for i, label in enumerate(figures, 1)}
    files = {f"FIG{i}": f"chart{i}.png" for i in range(1, len(figures) + 1)}
    for key in ("mid", "footer"):
        files[key], alt[key] = FILES[key], ALT[key]
    return report, ("撰稿：" + author, *CREDITS[1:]), alt, files


def parse(source, figure_count=3):
    lines = [line.strip() for line in source.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("# "):
        raise ValueError("Expected a Markdown article title")
    title, blocks = lines[0][2:].strip(), []
    for line in lines[1:]:
        figure = re.fullmatch(r"\[\[(FIG[1-5])\]\]", line)
        if figure:
            blocks.append(("img", figure[1]))
        elif "[[" in line or "]]" in line or re.search(r"https?://|^```", line, re.I):
            raise ValueError("Unexpected marker, link or review notes in article")
        elif line.startswith("## "):
            blocks.append(("h2", line[3:].strip()))
        elif line.startswith("#"):
            raise ValueError("Unexpected heading")
        else:
            blocks.append(("p", line))
    expected = [f"FIG{i}" for i in range(1, figure_count + 1)]
    if sorted(value for tag, value in blocks if tag == "img") != expected:
        raise ValueError("Each figure must appear exactly once")
    if "[[" in title or "]]" in title or not title.replace("**", "").strip():
        raise ValueError("Invalid title")
    headings = [i for i, (tag, _) in enumerate(blocks) if tag == "h2"]
    lengths = [
        len(value.replace("**", "")) if tag != "img" else 0 for tag, value in blocks
    ]
    choices = [
        (abs(2 * sum(lengths[:i]) - sum(lengths)), section, i)
        for section, i in enumerate(headings)
        if section in (2, 3)
        and any(t == "p" for t, _ in blocks[:i])
        and any(t == "p" for t, _ in blocks[i:])
    ]
    if not choices:
        raise ValueError(
            "Need a section boundary after section two or three with prose on both sides"
        )
    _, section, at = min(choices)
    blocks.insert(at, ("img", "mid"))
    return title, blocks, section


def picture(key, urls, alt):
    return (
        f'<p style="text-align:center"><img src="{urls[key]}" alt="{html.escape(alt[key])}" '
        'style="display:block;width:100%;height:auto;margin:auto"></p>'
    )


def render(blocks, urls, compact, report, credits, alt):
    # Use standard paragraph spacing in compact mode. No article words or images
    # are exchanged for a smaller estimate.
    para = "<p>" if compact else '<p style="margin:0 0 16px">'
    heading = (
        '<h2 style="font-size:19px;line-height:1.5;margin:24px 0 14px;color:#17594d">'
    )
    body = ['<section style="color:#202631;font-size:16px;line-height:1.8">']
    for tag, value in blocks:
        if tag == "img":
            body.append(picture(value, urls, alt))
        else:
            body.append(
                (heading if tag == "h2" else para) + inline(value) + f"</{tag}>"
            )
    body.append(para + INVITE + "</p>")
    body.extend(
        [
            '</section><section style="margin:28px 0 0;padding-top:12px;border-top:1px solid #D9DEE7;'
            'color:#737D8C;font-size:12px;line-height:1.75;">',
            f'<p style="margin:0 0 8px;">{NOTICE}</p><p style="margin:0;">'
            + "<br />".join(map(html.escape, credits))
            + "</p></section>",
            picture("footer", urls, alt),
            '<p style="margin:16px 0 0;color:#A3ABB8;font-size:12px;line-height:1.55;">本期研报　'
            + html.escape(report)
            + "</p>",
            '<p style="margin:16px 0 0;padding:14px 16px;background:#EAF2FB;border-left:4px solid #2E6FB7;'
            'color:#152033;font-size:15px;line-height:1.75;font-weight:600;">'
            + UPDATE
            + "</p>",
        ]
    )
    return "".join(body)


class Check(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text, self.images = [], []

    def handle_data(self, data):
        self.text.append(data)

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            attributes = dict(attrs)
            self.images.append((attributes["src"], attributes["alt"]))


def build(root):
    report, credits, alt, files = metadata(root)
    source = (root / "article.md").read_text(encoding="utf-8-sig")
    if "知识星球" in source or "扫码加入" in source:
        raise ValueError("Leave the community invitation to the layout")
    title, blocks, section = parse(source, sum(key.startswith("FIG") for key in files))
    plain_title = title.replace("**", "")
    order = [v for t, v in blocks if t == "img"] + ["footer"]
    data, urls, hashes = {}, {}, {}
    for key, filename in files.items():
        raw = (root / filename).read_bytes()
        fmt = "PNG" if filename.endswith(".png") else "JPEG"
        with Image.open(io.BytesIO(raw)) as image:
            if image.format != fmt:
                raise ValueError(f"Unexpected image format for {filename}")
            image.verify()
        hashes[key] = hashlib.sha256(raw).hexdigest()
        data[key] = (
            "data:image/"
            + fmt.lower()
            + ";base64,"
            + base64.b64encode(raw).decode("ascii")
        )
        urls[key] = ("https://mmbiz.qpic.cn/" + key + "/").ljust(URL_CHARS, "x")
    if len(set(hashes.values())) != len(files):
        raise ValueError("Duplicate image files")

    estimated = render(blocks, urls, False, report, credits, alt)
    compact = len(estimated.encode()) > BYTE_LIMIT or len(estimated) > CHAR_LIMIT
    if compact:
        estimated = render(blocks, urls, True, report, credits, alt)
    label = "KC桌面　微信排版预览 · 未发布"
    page = (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(plain_title)}</title></head>"
        '<body style="font-family:-apple-system,BlinkMacSystemFont,PingFang SC,sans-serif;'
        'max-width:650px;margin:auto;padding:24px 20px 48px;overflow-wrap:anywhere">'
        f'<h1 style="font-size:23px;line-height:1.45;font-weight:600;margin:0 0 12px">{inline(title)}</h1>'
        f'<p style="font-size:14px;color:#637891;margin:0 0 24px">{label}</p>'
        + render(blocks, data, compact, report, credits, alt)
        + "</body></html>"
    )
    prose = "".join(v.replace("**", "") for t, v in blocks if t != "img")
    expected = prose + INVITE + NOTICE + "".join(credits) + "本期研报　" + report + UPDATE
    for document, text, images in (
        (estimated, expected, urls),
        (page, plain_title * 2 + label + expected, data),
    ):
        check = Check()
        check.feed(document)
        check.close()
        if "".join(check.text) != text:
            raise ValueError("Text differs from source or required footer")
        if check.images != [(images[key], alt[key]) for key in order]:
            raise ValueError("Image order or content mismatch")
    for key, uri in data.items():
        if (
            hashlib.sha256(
                base64.b64decode(uri.split(",", 1)[1], validate=True)
            ).hexdigest()
            != hashes[key]
        ):
            raise ValueError("Embedded image bytes changed")
    size = len(estimated.encode())
    result = dict(
        text_verified=True,
        images_verified=True,
        truncated=False,
        body_chars=len(prose),
        title_chars=len(plain_title),
        sections=sum(t == "h2" for t, _ in blocks),
        image_order=[files[key] for key in order],
        image_sha256=hashes,
        mid_after_section=section,
        compact=compact,
        simulated_url_chars=URL_CHARS,
        wechat_chars=len(estimated),
        wechat_bytes=size,
        byte_limit=BYTE_LIMIT,
        char_limit=CHAR_LIMIT,
        within_limits=size <= BYTE_LIMIT and len(estimated) <= CHAR_LIMIT,
    )
    (root / "article.html").write_text(page, encoding="utf-8")
    (root / "layout.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    return result


if __name__ == "__main__":
    print("Verified sealed proof", build(Path("review"))["body_chars"])
