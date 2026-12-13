"""Build the private MacroNotes RSS document. The public Worker gates each item by pubDate."""
from datetime import datetime, timezone
from email.utils import format_datetime
import math
import re
from uuid import NAMESPACE_URL, uuid5
import xml.etree.ElementTree as ET


_HOME = "https://kcdesk.com/"
_BASE = _HOME + "macronotes/"
_FEED = _BASE + "feed.xml"
_COVER = _BASE + "cover.jpg"
_NAME = "MacroNotes"
_AUTHOR = "KC桌面"
_DESCRIPTION = "从日常生活和产业案例出发，解读宏观经济数据和统计口径。节目采用人工智能合成语音播报。"
_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _text(parent, tag, value, **attrs):
    if not isinstance(value, str) or not value.strip() or _INVALID_XML.search(value):
        raise ValueError(f"Invalid RSS text for {tag}")
    ET.SubElement(parent, tag, attrs).text = value


def _channel(owner_email):
    # Keep the channel independent of every edition. In particular, no count,
    # lastBuildDate, or newest-episode URL may survive filtering scheduled items.
    root = ET.Element("rss", {
        "version": "2.0",
        "xmlns:itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
        "xmlns:atom": "http://www.w3.org/2005/Atom",
    })
    channel = ET.SubElement(root, "channel")
    _text(channel, "title", _NAME)
    _text(channel, "link", _HOME)
    _text(channel, "description", _DESCRIPTION)
    _text(channel, "language", "zh-cn")
    ET.SubElement(channel, "atom:link", href=_FEED, rel="self", type="application/rss+xml")
    image = ET.SubElement(channel, "image")
    _text(image, "url", _COVER)
    _text(image, "title", _NAME)
    _text(image, "link", _HOME)
    _text(channel, "itunes:author", _AUTHOR)
    _text(channel, "itunes:type", "episodic")
    _text(channel, "itunes:explicit", "false")
    ET.SubElement(channel, "itunes:image", href=_COVER)
    ET.SubElement(channel, "itunes:category", text="Business")
    if not isinstance(owner_email, str):
        raise ValueError("Invalid feed owner email")
    email = owner_email.strip()
    if email:
        if not re.fullmatch(r"[^<>@\s]+@[^<>@\s]+", email):
            raise ValueError("Invalid feed owner email")
        owner = ET.SubElement(channel, "itunes:owner")
        _text(owner, "itunes:name", _AUTHOR)
        _text(owner, "itunes:email", email)
    return root, channel


def build_feed(items: list[dict], owner_email: str = "") -> bytes:
    """Serialize all editions, including scheduled ones, with no clock or network access."""
    root, channel = _channel(owner_email)
    days, keys = set(), set()
    for row in items:
        day, key = row.get("day"), row.get("source_key")
        if not isinstance(day, str) or not re.fullmatch(r"[0-9]{8}", day):
            raise ValueError("Invalid day")
        datetime.strptime(day, "%Y%m%d")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{24}", key):
            raise ValueError("Invalid source_key")
        if day in days:
            raise ValueError("Duplicate day")
        if key.lower() in keys:
            raise ValueError("Duplicate source_key")
        days.add(day)
        keys.add(key.lower())
        if type(row.get("release")) is not int:
            raise ValueError("Invalid release")

    for row in sorted(items, key=lambda x: (x["release"], x["day"]), reverse=True):
        day, digest = row["day"], row.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError("Invalid sha256")
        if type(row.get("size")) is not int or row["size"] <= 0:
            raise ValueError("Invalid MP3 size")
        duration = row.get("duration")
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
            raise ValueError("Invalid MP3 duration")
        released = datetime.fromtimestamp(row["release"], timezone.utc)
        item = ET.SubElement(channel, "item")
        _text(item, "title", row.get("title"))
        _text(item, "description", row.get("notes"))
        _text(item, "pubDate", format_datetime(released, usegmt=True))
        # Replacing audio changes its immutable URL but never the episode identity.
        _text(item, "guid", uuid5(NAMESPACE_URL, _FEED + "#" + day).urn, isPermaLink="false")
        ET.SubElement(item, "enclosure", url=f"{_BASE}episodes/{day}-{digest}.mp3",
                      length=str(row["size"]), type="audio/mpeg")
        _text(item, "itunes:duration", str(max(1, round(duration))))
        _text(item, "itunes:episodeType", "full")
        _text(item, "itunes:explicit", "false")
    # No inter-item whitespace: removing a scheduled item leaves the same bytes
    # as building a feed without it. ElementTree escapes titles and notes.
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
