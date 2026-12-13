from datetime import date
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import macronotes as m
import macronotes_voice as voice

DAY = date(2026, 12, 13)
PILOT = json.loads(m.PILOT.read_text(encoding="utf-8"))


def article(slug=PILOT["slug"], seed="source"):
    return m.Article(slug, "f" * 64, "世界银行：农产品出口研究",
                     ["一笔订单可以由国内企业完成，也可以由跨国企业完成。" * 6] * 5, seed)


class DailyTests(unittest.TestCase):
    def test_read_dates_and_ranges(self):
        self.assertEqual(m.spoken("2020—2025年，增长3.5%至5%。"), "二零二零年到二零二五年，增长百分之三点五到百分之五。")
        self.assertEqual(m.spoken("12月9日，-0.02%。"), "十二月九日，负百分之零点零二。")
        self.assertEqual(m.spoken("2,005万，1.0%—2.25%。"), "二千零五万，百分之一点零到百分之二点二五。")
        self.assertEqual(m.quantity("100010"), "十万零一十")
        for text in ["Q3", "5/6", "1.2.4", "2024010101", "5+6", "https://example.org/"]:
            with self.assertRaises(ValueError):
                m.spoken(text)

    def test_exclusions_and_speech(self):
        a = article("20261213-1234567890abcdef")
        narration = m.article_script(a)
        for line in narration["paragraphs"]:
            self.assertTrue(voice._sentences(line))
        self.assertIn("进出口贸易", narration["title"])
        for bad in ["见图2。", "下文另有说明。", "买入评级。", "UNUSUAL。", "图表1。", "昨天的数据。"]:
            self.assertIsNone(m.article_script(m.Article(a.slug, a.fingerprint, a.title, [bad] + a.paragraphs)))

    def test_pilot_needs_a_verified_live_source(self):
        pilot = article()
        other = article("20261213-1111111111111111", "other")
        self.assertEqual(m.select(DAY, {}, [other, pilot], lambda _: True)["title"], PILOT["title"])
        for para in PILOT["paragraphs"]:
            self.assertTrue(voice._sentences(para))
        self.assertEqual(m.select(DAY, {}, [pilot, other], lambda a: a == other)["slug"], other.slug)
        with self.assertRaises(RuntimeError):
            m.select(DAY, {}, [pilot], lambda _: False)
        with self.assertRaises(RuntimeError):
            m.select(DAY, {}, [article("20261206-1234"), article("20261214-1234")], lambda _: True)

    def test_daily_and_report_idempotency(self):
        with self.assertRaises(ValueError):
            m.select(DAY, {"20261213": "another"}, [article()], lambda _: True)
        first = article()
        rewrite = article("20261213-1234567890123456")
        with self.assertRaises(RuntimeError):
            m.select(DAY, {"20261212": m.key(first)}, [rewrite], lambda _: True)
        self.assertRegex(m.key(first), "^[a-f0-9]{24}$")

    def test_bundle(self):
        def simulated(paragraphs, path, _, **kwargs):
            path.write_bytes(b"audio")
            return dict(duration=210, starts=[30 * i for i in range(len(paragraphs))])
        with TemporaryDirectory() as tmp, patch.object(voice, "render", side_effect=simulated):
            dest = Path(tmp)
            m.write_bundle(m.select(DAY, {}, [article()], lambda _: True), dest, dest)
            episode = json.loads((dest / "episode.json").read_text())
            self.assertEqual(episode["sha256"], hashlib.sha256(b"audio").hexdigest())
            notes = (dest / "shownotes.txt").read_text()
            for text in ("00:30", "AI 合成", "nso.gov.vn", "kcdesk.com", "假设"):
                self.assertIn(text, notes)
            self.assertIn("一百美元", (dest / "transcript.txt").read_text())


class VoiceEditionTests(unittest.TestCase):
    def test_no_spoken_credit_both_templates(self):
        daily = m.article_script(article("20261213-1234567890abcdef"))
        for script in (PILOT, daily):
            self.assertTrue(script["paragraphs"][0].startswith("欢迎收听宏观笔记。"))
            self.assertNotRegex("".join(script["paragraphs"]), r"(人工智能|AI).{0,6}(合成语音|语音播报)")
        self.assertIn("AI 合成语音", m.DISCLAIMER)

    def test_revoice_pins_original_and_rechecks_publication(self):
        first, second = article(), article("20261213-1111111111111111", "other")
        ledger = {"20261213": m.key(first)}
        select = lambda k, slug, verify: m.choose_replacement(DAY, ledger, [second, first], k, slug, verify)
        self.assertEqual(select(m.key(first), "", lambda _: True)["slug"], first.slug)
        self.assertEqual(select("", second.slug, lambda _: True)["slug"], second.slug)
        with self.assertRaises(ValueError):
            select(m.key(second), "", lambda _: True)
        with self.assertRaises(RuntimeError):
            select(m.key(first), "", lambda item: item == second)
        self.assertEqual(ledger, {"20261213": m.key(first)})


if __name__ == "__main__":
    unittest.main()
