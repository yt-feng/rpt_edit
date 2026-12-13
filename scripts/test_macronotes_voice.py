"""Model-free tests for the Macronotes audio release gate."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

if __package__:
    from . import macronotes_voice as voice
else:
    import macronotes_voice as voice


class NarrationTests(TestCase):
    def test_units(self):
        self.assertEqual(voice._sentences("“一百美元。” 究竟是谁赚的？"), ["一百美元。", "究竟是谁赚的？"])
        long = "上个月，" * 16 + "一百美元。"
        self.assertEqual("".join(voice._sentences(long)).replace("。", "，"), long.replace("。", "，"))
        for invalid in ("", "。", "谢谢ABC", "进口100美元。", "一" * 65):
            with self.subTest(text=invalid), self.assertRaises(ValueError):
                voice._sentences(invalid)

    def test_short_lead_gets_the_next_sentence_for_context(self):
        lead = "先看时间这一端。"
        explanation = "报告附图的统计口径是美国十五岁以上人口，按性别拆分每天的总游戏时长。"
        self.assertEqual(voice._sentences(lead + explanation), [lead + explanation])
        self.assertEqual(voice._sentences(lead), [lead])
        self.assertEqual(voice._sentences(lead + "长" * 56 + "。"), [lead, "长" * 56 + "。"])
        changed = explanation.replace("十五岁", "五十岁")
        self.assertFalse(voice._assess(lead + explanation, lead + changed, {})["accepted"])

    def test_numbers_override_fuzzy_acceptance(self):
        for source, mistaken in [("一百美元", "一美元"), ("百分之十一", "百分之十亿"),
                                  ("负三点一", "三点一"), ("一百美元", "一百元"),
                                  ("百分之二点五", "百分之二五"), ("千分之三", "百分之三")]:
            text = "根据最新一期公开的统计数据，进口商品的平均价格变化是"
            verdict = voice._assess(text + source, text + mistaken, {})
            self.assertGreaterEqual(verdict["similarity"], voice._MIN_SIMILARITY)
            self.assertFalse(verdict["accepted"])
        self.assertFalse(voice._assess("欢迎收听今天的节目。", "欢迎收听", {})["accepted"])
        self.assertTrue(voice._assess("八月份，增幅为百分之十。", "八月份增幅为百分之十", {})["accepted"])

    def test_homophones_are_distinct_from_numeric_substitution(self):
        phones = {"账": "zhang4", "帐": "zhang4", "一": "yi", "亿": "yi"}
        self.assertTrue(voice._assess("我们把三本账翻开", "我们把三本帐翻开", phones)["accepted"])
        self.assertFalse(voice._assess("每件定价为十一美元", "每件定价为十亿美元", phones)["accepted"])

    def _render(self, path, responses):
        def encode(_samples, staged, _engine):
            staged.write_bytes(b"new")
            return range(32000), {"lufs": -16, "true_peak_dbtp": -2}

        with patch.object(voice, "_engines", return_value=(None, None, {})), \
             patch.object(voice, "_speak") as speaker, \
             patch.object(voice, "_join", return_value=(None, [0.1, 1.1], [(0.1, 1), (1.1, 2)])), \
             patch.object(voice, "_master", side_effect=encode), \
             patch.object(voice, "_transcribe", side_effect=responses):
            result = voice._render(["一百美元。", "今天下雨。"], path, Path("unused"), offline=True)
        return result, speaker.call_args_list

    def test_retry_only_failure_and_recheck_whole_mp3(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "episode.mp3"
            result, calls = self._render(path, ["十美元", "今天下雨"] * 2 + ["一百美元", "今天下雨"])
            self.assertEqual(len(calls), 4)
            self.assertEqual(calls[0].args[2], calls[-1].args[2])
            self.assertNotEqual(calls[0].args[3], calls[-1].args[3])
            self.assertEqual([s["attempts"] for s in result["sentences"]], [3, 1])
            self.assertEqual(result["duration"], 2.0)
            self.assertEqual(result["starts"], [0.1, 1.1])
            self.assertEqual(result["similarity"], 1.0)
            json.dumps(result, allow_nan=False)
            self.assertEqual(path.read_bytes(), b"new")

    def test_reject_without_overwriting(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "episode.mp3"
            path.write_bytes(b"old")
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                self._render(path, ["一千美元", "今天下雨"] * len(voice._VARIANTS))
            self.assertEqual(list(Path(d).iterdir()), [path])
            self.assertEqual(path.read_bytes(), b"old")


class ReleaseVoiceTests(TestCase):
    def test_primary_first_even_after_an_outage(self):
        attempts = [voice.VoiceFailure("unavailable"), {"tts": voice._TTS}, {"tts": "jianying"}]
        with patch.object(voice, "_render", side_effect=attempts) as renderer:
            calls = [voice.render(["今天关注就业。"], Path("out"), Path("models")) for _ in range(2)]
        self.assertEqual([call.kwargs["offline"] for call in renderer.call_args_list], [False, True, False])
        self.assertEqual(calls[0]["fallback_reason"], "provider")
        self.assertEqual(calls[1]["tts"], "jianying")

    def test_quality_fallback_restarts_every_sentence(self):
        with patch.object(voice, "_render", side_effect=[voice.VoiceFailure("Speech verification failed"), {}]) as synth:
            result = voice.render(["欢迎收听。", "今天关注贸易。"], Path("a"), Path("b"))
            self.assertEqual(result["fallback_reason"], "verification")
            self.assertEqual(synth.call_args_list[0].args, synth.call_args_list[1].args)

    def test_manual_redub_cannot_silently_fall_back(self):
        with patch.object(voice, "_render", side_effect=voice.VoiceFailure) as renderer:
            with self.assertRaises(voice.VoiceFailure):
                voice.render(["欢迎收听。"], Path("a"), Path("b"), primary_only=True)
        renderer.assert_called_once()

    def test_primary_checks_final_mp3(self):
        def encode(_, staged, engine):
            self.assertEqual(engine, "jianying")
            staged.write_bytes(b"checked")
            return range(32000), {"lufs": -16, "true_peak_dbtp": -2}
        with TemporaryDirectory() as d, patch.object(voice, "_engines", return_value=(None, None, {})), \
             patch.object(voice, "_enterprise") as speaker, patch.object(voice, "_speak") as backup, \
             patch.object(voice, "_join", return_value=(None, [0.1], [(0.1, 1)])), \
             patch.object(voice, "_master", side_effect=encode), \
             patch.object(voice, "_transcribe", side_effect=["十美元", "一百美元"]):
            result = voice.render(["一百美元。"], Path(d) / "episode.mp3", Path(d))
            self.assertEqual(result["speaker"], "zh_male_iclvop_surenyyypeixun")
            self.assertFalse(result["fallback"])
            self.assertEqual(speaker.call_args_list[0].args[1], 1.3)
            self.assertEqual(speaker.call_count, 2)
            backup.assert_not_called()


if __name__ == "__main__":
    main()
