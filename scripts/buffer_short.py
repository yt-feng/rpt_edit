"""Turn published Chinese article excerpts into a portrait, captioned KC short."""
from __future__ import annotations

from functools import lru_cache
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import wave

import numpy as np
from PIL import Image, ImageDraw, ImageFont

W, H, FPS, RATE = 720, 1280, 24, 24000
LEFT, RIGHT = 56, 606  # leave space for the Shorts controls
MINT, WHITE, GOLD = "#61eed9", "#f3f5f1", "#ffcf80"
NUMBER = re.compile(
    r"[+−-]?\d+(?:[,.]\d+)*(?:[%％]|(?:万亿|亿|万|千|吉|兆)?"
    r"(?:美元|港元|元|小时|吨|瓦|人|家|台|片|股|个百分点|点|倍|年|月|日|个)|万亿|亿|万)?"
)
TOKEN = re.compile(
    NUMBER.pattern + r"|[a-zA-Z]{1,12}|上调|下调|达到|增长|下降|新增|同比|环比|供给|全球|数据|中心|展望|预计|美国|中国|."
)
BREAK = re.compile(r"(?<=[，、；：。！？])|(?<=——)")


def _pages(paragraphs: list[str]) -> list[str]:
    """Use the opening argument verbatim. Stop at a sentence boundary."""
    sentences: list[str] = []
    length = 0
    for p in paragraphs:
        p = re.sub(r"^(?:导语|摘要)[:：]\s*", "", p.strip())
        for sentence in re.findall(r".+?(?:[。！？!?]+[”’」』）]*|$)", p):
            if length >= 120 or length + len(sentence) > 188:
                break
            sentences.append(sentence)
            length += len(sentence)
        else:
            continue
        break
    if not sentences:
        raise ValueError("No complete opening sentence fits a short")
    pages = []
    for sentence in sentences:
        # Avoid single-word pages, even when a sentence contains many pauses.
        while len(sentence) > 48:
            stops = [m.end() for m in BREAK.finditer(sentence)
                     if 13 <= m.end() <= 58 and len(sentence) - m.end() >= 12
                     and sentence[:m.end()].count("《") == sentence[:m.end()].count("》")]
            if not stops and len(sentence) <= 64:
                break
            if not stops:
                stops = [i for i in range(18, 56) if re.fullmatch(r"[一-龥]{2}", sentence[i-1:i+1])]
            end = min(stops, key=lambda i: abs(i - min(38, len(sentence) / 2)), default=36)
            pages.append(sentence[:end])
            sentence = sentence[end:]
        if pages and len(sentence) < 15 and len(pages[-1]) + len(sentence) <= 48:
            pages[-1] += sentence
        else:
            pages.append(sentence)
    return pages


@lru_cache(maxsize=40)
def _font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    weight = "Bold" if bold else "Regular"
    for path, index in ((f"/usr/share/fonts/opentype/noto/NotoSansCJK-{weight}.ttc", 2),
                        ("/System/Library/Fonts/STHeiti Medium.ttc", 1)):
        if Path(path).is_file():
            return ImageFont.truetype(path, size, index=index)
    raise RuntimeError("Install fonts-noto-cjk to render Chinese Shorts")


def _layout(text: str, hero: bool) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """Balance Chinese lines, keeping quantities, units and punctuation together."""
    tokens = TOKEN.findall(text)
    words: list[str] = []
    for token in tokens:
        if words and (token in " 、，。！？；：”’》）】」" or words[-1][-1] in "“‘《（【「"):
            words[-1] += token
        else:
            words.append(token)
    width = RIGHT - LEFT
    for size in range(64 if hero else 52, 23, -2):
        font = _font(size)
        lengths = [font.getlength(w) for w in words]
        # Dynamic programming discourages awkward one-character last lines.
        cost, stop = [float("inf")] * len(words) + [0.], [0] * len(words)
        for i in reversed(range(len(words))):
            length = 0.
            for j in range(i, len(words)):
                length += lengths[j]
                if length > width:
                    break
                penalty = 0 if words[j][-1] in "，：。！？；" else .085
                score = cost[j + 1] + ((width - length) / width) ** 2 + penalty
                if score < cost[i]:
                    cost[i], stop[i] = score, j + 1
        if not stop or not stop[0]:
            continue
        lines, i = [], 0
        while i < len(words):
            lines.append("".join(words[i:stop[i]]).strip())
            i = stop[i]
        if len(lines) * int(size * 1.32) <= 400:
            return font, lines
    raise ValueError("Caption does not fit the video safe area")


def _background(label: str) -> Image.Image:
    # Light scattering at the limb of a tilted, gridded sphere.
    y, x = np.ogrid[:H, :W]
    r = np.hypot(x - 320, y - 1180) - 377
    glow = np.exp(-np.abs(r) / np.where(r < 0, 110, 72)) * (.58 + .42 * x / W)
    sky = np.exp(-np.hypot(x - 30, y - 120) / 475)
    rgb = ((8, 12, 24) + sky[..., None] * (7, 28, 34)
           + glow[..., None] * (0, 94, 95) + np.exp(-abs(r)[..., None] / 3) * (70, 140, 140))
    rng = np.random.default_rng(413)
    rgb += rng.normal(0, 1.2, (H, W, 1))
    image = Image.fromarray(rgb.clip(0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(image, "RGBA")
    for px, py, opacity in rng.integers([0, 0, 15], [W, 1120, 115], (420, 3)):
        draw.point((int(px), int(py)), fill=(172, 221, 243, int(opacity)))
    grid = Image.new("RGBA", (2 * W, 2 * H))
    lines = ImageDraw.Draw(grid)

    def project(lat, lon):
        a, b = np.radians(lat), np.radians(lon)
        u, v = np.cos(a) * np.sin(b), np.sin(a) + 0 * b
        return list(zip(640 + 754 * (.94 * u + .341 * v), 2360 + 754 * (.341 * u - .94 * v)))

    angles = np.linspace(-90, 90, 150)
    for degree in range(-80, 90, 10):
        lines.line(project(degree, angles), fill=(127, 243, 224, 100), width=1)
        lines.line(project(angles, degree), fill=(127, 243, 224, 90), width=1)
    for a in range(-88, 90, 4):
        for px, py in project(a, np.arange(-90, 91, max(2, round(2 / math.cos(math.radians(a)))))):
            lines.ellipse((px - 2, py - 2, px + 2, py + 2), (162, 246, 234, 150))
    grid = grid.resize((W, H), Image.Resampling.LANCZOS)
    image.paste(grid, mask=grid)
    draw.text((LEFT, 134), label, font=_font(32), fill=WHITE, anchor="lm")
    draw.text((201, 134), "研 报 速 读", font=_font(22, False), fill=MINT, anchor="lm")
    draw.line((LEFT, 176, RIGHT, 176), fill=(175, 248, 255, 68))
    return image


def _caption(text: str, hero: bool) -> Image.Image:
    font, lines = _layout(text, hero)
    panel = Image.new("RGBA", (W, 460))
    draw = ImageDraw.Draw(panel)
    spacing = int(font.size * 1.32)
    y = (440 - len(lines) * spacing) // 2
    for line in lines:
        x = LEFT
        # The text remains complete at all times, including the first frame.
        for part in re.split(f"({NUMBER.pattern})", line):
            colour = GOLD if NUMBER.fullmatch(part) else WHITE
            draw.text((x, y + font.size * .90), part, font=font, fill=colour, anchor="ls")
            x += font.getlength(part)
        y += spacing
    return panel


def _pulse(frame: Image.Image, t: float) -> None:
    draw = ImageDraw.Draw(frame, "RGBA")
    for k, (x, y, end_x, end_y, lift) in enumerate(((5, 1050, 475, 882, 190),
                                                    (191, 928, 650, 1025, 210),
                                                    (88, 1030, 541, 1100, 163))):
        def point(u):
            return (x + (end_x - x) * u, y + (end_y - y) * u - lift * 4 * u * (1 - u))

        draw.line([point(i / 80) for i in range(81)], (145, 252, 239, 106), width=1)
        phase = (t / (4.5 + k * .5) + k * .34) % 1
        for n in range(16):
            draw.line([point(max(0, phase - (n + i) / 80)) for i in (0, 1)],
                      fill=(129, 254, 237, 250 - 15 * n), width=2)
        cx, cy = point(phase)
        for radius, opacity in ((21, 10), (13, 19), (8, 40), (5, 112), (3, 255)):
            draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius),
                         fill=(214, 252, 243, opacity))


def _score(seconds: float) -> np.ndarray:
    """Original soft electric piano arpeggios, no samples or external music."""
    audio = np.zeros(round(seconds * RATE))
    chords = [(38, 57, 61, 66, 69), (33, 56, 59, 61, 64),
              (35, 54, 57, 62, 66), (31, 55, 59, 62, 69)]
    beat = 60 / 78
    t = np.arange(4 * RATE) / RATE
    for i, start in enumerate(np.arange(0, seconds, beat / 2)):
        step = i % 8
        if step in (1, 5):
            continue
        midi = chords[(i // 8) % len(chords)][[0, 0, 2, 3, 1, 0, 4, 3][step]]
        phase = 2 * np.pi * 440 * 2 ** ((midi - 69) / 12) * t
        signal = np.sin(phase) + .23 * np.sin(2.001 * phase) + .08 * np.sin(3 * phase)
        signal *= (1 - np.exp(-t * 90)) * np.exp(-t * (.85 if step == 0 else 1.72))
        offset = int(start * RATE)
        segment = audio[offset:offset + len(t)]
        segment += signal[:len(segment)] * (.11 if step in (0, 2, 6) else .062)
    delay = round(beat * .75 * RATE)
    audio[delay:] += .16 * audio[:-delay]
    audio[-RATE:] *= np.linspace(1, 0, RATE)
    return audio


def _speech(pages: list[str], folder: Path) -> list[np.ndarray]:
    """When installed, use Edge's Mandarin voice only for the public excerpt."""
    edge = shutil.which("edge-tts")
    if not edge:
        return []
    audio = []
    for index, page in enumerate(pages):
        path = folder / f"speech-{index}.mp3"
        try:
            subprocess.run([edge, "--voice", "zh-CN-XiaoxiaoNeural", "--text", page,
                            "--write-media", str(path)], check=True, timeout=14, capture_output=True)
            result = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le",
                                     "-ac", "1", "-ar", str(RATE), "-"], check=True, timeout=10, capture_output=True)
            clip = np.frombuffer(result.stdout, dtype="<i2") / 32768.
            if len(clip) < RATE // 3 or np.max(np.abs(clip)) < .005:
                return []
            audio.append(clip)
        except (OSError, subprocess.SubprocessError):
            return []
    return audio


def _soundtrack(pages: list[str], folder: Path) -> list[int]:
    clips = _speech(pages, folder)
    counts = [math.ceil(FPS * max(3.2, .6 + len(page) / 5.8)) for page in pages]
    if clips:
        counts = [max(n, math.ceil((.55 + len(clip) / RATE) * FPS)) for n, clip in zip(counts, clips)]
    music = _score(sum(counts) / FPS)
    if clips:
        music *= .31
        start = RATE // 6
        for n, clip in zip(counts, clips):
            music[start:start + len(clip)] += clip * (.76 / np.max(np.abs(clip)))
            start += n * RATE // FPS
    with wave.open(str(folder / "sound.wav"), "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", ""))
        wav.writeframes((music.clip(-1, 1) * 32767).astype("<i2").tobytes())
    return counts


def can_render_short(title: str, paragraphs: list[str]) -> bool:
    """Reject unsuitable excerpts before choosing a slot or making any upload."""
    try:
        pages = [title, *_pages(paragraphs)]
        for index, page in enumerate(pages):
            if not re.search("[一-龥]", page):
                return False
            _layout(page, index == 0)
    except ValueError:
        return False
    return True


def render_short(title: str, paragraphs: list[str], output: Path, *, label: str | None = None) -> None:
    """Render an H.264/AAC MP4, publishing the file only after encoding finishes."""
    pages = [title, *_pages(paragraphs)]
    if not title.strip() or not all(re.search("[一-龥]", p) for p in pages):
        raise ValueError("A Chinese title and excerpt are required")
    if not label:
        from buffer_articles import BRAND
        label = BRAND
    background = _background(label)
    source, sep, headline = title.partition("：")
    if sep and 1 < len(source) <= 16 and headline:
        ImageDraw.Draw(background).text((LEFT, 205), source, fill=MINT, font=_font(28))
        hero = headline
    else:
        hero = title
    panels = [_caption(hero if i == 0 else text, i == 0) for i, text in enumerate(pages)]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        folder = Path(temporary)
        counts = _soundtrack(pages, folder)
        result = folder / "short.mp4"
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-s", f"{W}x{H}",
               "-pix_fmt", "rgb24", "-framerate", str(FPS), "-i", "-", "-i", str(folder / "sound.wav"),
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-b:a", "112k", "-ar", "48000", "-movflags", "+faststart", str(result)]
        tick = 0
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as process:
            for i, (count, panel) in enumerate(zip(counts, panels)):
                card = background.copy()
                draw = ImageDraw.Draw(card)
                draw.text((RIGHT, 134), f"{i + 1:02d} / {len(pages):02d}", font=_font(22), fill=WHITE, anchor="rm")
                if i == len(pages) - 1:
                    draw.text((LEFT, 723), "在 kcdesk.com 阅读完整解读", font=_font(25), fill=GOLD)
                for n in range(count):
                    frame = card.copy()
                    shift = round(23 * max(0, 1 - n / 8) ** 3) if i else 0
                    frame.paste(panel, (0, 252 + shift), panel)
                    draw = ImageDraw.Draw(frame)
                    width = (RIGHT - LEFT + 8) / len(pages)
                    for j in range(len(pages)):
                        x = LEFT + j * width
                        draw.rectangle((x, 685, x + width - 8, 688), MINT if j < i else "#285056")
                        if j == i:
                            draw.rectangle((x, 685, x + (width - 8) * (n + 1) / count, 688), MINT)
                    _pulse(frame, tick / FPS)
                    process.stdin.write(frame.tobytes())
                    tick += 1
        if process.returncode:
            raise RuntimeError(f"ffmpeg exited with status {process.returncode}")
        result.replace(output)
