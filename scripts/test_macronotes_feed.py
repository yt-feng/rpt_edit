"""Verify RSS metadata, item framing, and publication date filtering offline."""
from datetime import datetime, timezone
import re
import unittest
import xml.etree.ElementTree as ET

if __package__:
    from .macronotes_feed import build_feed
else:
    from macronotes_feed import build_feed


NS = {"i": "http://www.itunes.com/dtds/podcast-1.0.dtd", "a": "http://www.w3.org/2005/Atom"}
BASE = "https://kcdesk.com/macronotes/"
FIRST = {
    "day": "20261214", "title": "一笔出口账 & 本地增加值",
    "notes": "本期使用 AI 合成语音。\n\n00:00  <开场>\nhttps://example.org/?a=1&b=2",
    "duration": 135.71, "size": 52189, "sha256": "a" * 64,
    "release": int(datetime(2026, 12, 14, 0, 30, tzinfo=timezone.utc).timestamp()),
    "source_key": "b" * 24,
}
SECOND = dict(FIRST, day="20261215", source_key="c" * 24, sha256="d" * 64,
              title="尚未发布的第二集", notes="未公开简介", release=FIRST["release"] + 86400)


class FeedTests(unittest.TestCase):
    def test_empty_channel_no_owner(self):
        raw = build_feed([])
        root = ET.fromstring(raw)
        self.assertEqual((root.tag, root.get("version")), ("rss", "2.0"))
        channel = root.find("channel")
        self.assertEqual(channel.findtext("title"), "MacroNotes")
        self.assertEqual(channel.findtext("link"), "https://kcdesk.com/")
        self.assertEqual(channel.findtext("language"), "zh-cn")
        self.assertTrue(channel.findtext("description"))
        self.assertEqual(channel.findtext("image/url"), BASE + "cover.jpg")
        self.assertEqual(channel.find("a:link", NS).attrib,
                         {"href": BASE + "feed.xml", "rel": "self", "type": "application/rss+xml"})
        self.assertEqual(channel.find("i:author", NS).text, "KC桌面")
        self.assertEqual(channel.find("i:category", NS).get("text"), "Business")
        self.assertEqual(channel.find("i:image", NS).get("href"), BASE + "cover.jpg")
        for tag in ("item", "pubDate", "lastBuildDate", "i:owner", "i:email"):
            self.assertIsNone(channel.find(tag, NS))
        self.assertEqual(raw, build_feed([], "  "))

    def test_owner_is_explicit(self):
        address = "podcast+rss@example.org"
        raw = build_feed([FIRST], address)
        owner = ET.fromstring(raw).find("channel/i:owner", NS)
        self.assertEqual(owner.find("i:email", NS).text, address)
        self.assertEqual(owner.find("i:name", NS).text, "KC桌面")
        self.assertEqual(raw.count(address.encode()), 1)
        self.assertNotIn(b"itunes:owner", build_feed([FIRST]))
        self.assertNotIn(b"itunes:email", build_feed([FIRST]))

    def test_escaped_text_duration_and_enclosure(self):
        row = dict(FIRST, notes=FIRST["notes"] + "\n</item><item><pubDate>foo</pubDate>]]>",
                   private_field="internal-only")
        raw = build_feed([row])
        self.assertIsInstance(raw, bytes)
        self.assertNotIn(b"CDATA", raw)
        self.assertNotIn(b"internal-only", raw)
        self.assertNotIn(row["source_key"].encode(), raw)
        self.assertEqual(raw.count(b"<item>"), 1)
        self.assertEqual(raw.count(b"</item>"), 1)
        self.assertIn(b"<pubDate>Mon, 14 Dec 2026 00:30:00 GMT</pubDate>", raw)
        item = ET.fromstring(raw).find("channel/item")
        self.assertEqual(item.findtext("title"), row["title"])
        self.assertEqual(item.findtext("description"), row["notes"])
        self.assertEqual(item.find("i:duration", NS).text, "136")
        self.assertEqual(item.find("enclosure").attrib, {
            "type": "audio/mpeg", "length": "52189",
            "url": BASE + "episodes/20261214-" + "a" * 64 + ".mp3",
        })

    def test_worker_removal_erases_all_future_metadata(self):
        raw = build_feed([FIRST, SECOND])
        self.assertEqual(raw, build_feed([SECOND, FIRST]))
        entries = re.findall(rb"<item>.*?</item>", raw, re.S)
        self.assertEqual(len(entries), 2)
        self.assertIn(SECOND["title"].encode(), entries[0])
        self.assertEqual(raw.replace(entries[0], b""), build_feed([FIRST]))
        self.assertEqual(re.sub(rb"<item>.*?</item>", b"", raw, flags=re.S), build_feed([]))
        earlier = dict(SECOND, release=FIRST["release"] - 1)
        self.assertEqual(ET.fromstring(build_feed([earlier, FIRST])).findtext("channel/item/title"),
                         FIRST["title"])

    def test_redub_keeps_guid(self):
        def identity(row):
            item = ET.fromstring(build_feed([row])).find("channel/item")
            self.assertEqual(item.find("guid").get("isPermaLink"), "false")
            return item.findtext("guid"), item.find("enclosure").get("url")

        guid, original = identity(FIRST)
        new_guid, redub = identity(dict(FIRST, sha256="f" * 64, release=1, title="修订版"))
        self.assertEqual(guid, new_guid)
        self.assertNotEqual(original, redub)
        self.assertNotEqual(guid, identity(SECOND)[0])

    def test_bad_rows(self):
        for changed in ({"day": "20250229"}, {"day": "2026121"}, {"sha256": "../bad"},
                        {"size": False}, {"size": 0}, {"release": 2.1}, {"duration": float("inf")},
                        {"duration": 0}, {"source_key": "xx"}, {"notes": "有\x00字符"}, {"title": ""}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                build_feed([dict(FIRST, **changed)])
        with self.assertRaisesRegex(ValueError, "Duplicate day"):
            build_feed([FIRST, dict(SECOND, day=FIRST["day"])])
        with self.assertRaisesRegex(ValueError, "Duplicate source_key"):
            build_feed([FIRST, dict(SECOND, source_key=FIRST["source_key"].upper())])


if __name__ == "__main__":
    unittest.main()
