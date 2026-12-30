import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

if os.environ.get("QUEUE_MEDIA_READY", "true") != "true":
    raise unittest.SkipTest("media disabled for text-only checks")

import numpy as np

import buffer_short as short


HEADLINE = "全球数据中心新增供给上调至33吉瓦，美国总容量将达70吉瓦"
LEAD = ("全球数据中心新增供给上调到33吉瓦，年底总容量达到114吉瓦，同比增长40%。"
        "美国新增供给上调到22吉瓦，年底总容量70吉瓦，同比增长46%。")


class TestShort(unittest.TestCase):
    def test_excerpt_preserves_claims_and_ends_on_sentence_boundary(self):
        pages = short._pages(["导语：" + LEAD, LEAD, "余下这一段不应被截断后展示。" * 10])
        self.assertEqual("".join(pages), LEAD * 2)
        self.assertTrue(all(len(page) <= 64 for page in pages))
        self.assertIn("《Global Gaming Report 2027》", "\n".join(short._pages([
            "波士顿咨询在2026年12月发布的《Global Gaming Report 2027》里算了一笔账，"
            "美国15岁及以上人群每天打游戏的时间已增加。"
        ])))

    def test_no_non_chinese_or_empty_video(self):
        with self.assertRaises(ValueError):
            short.render_short("English article", [LEAD], Path("unused.mp4"))
        with self.assertRaises(ValueError):
            short.render_short(HEADLINE, [], Path("unused.mp4"))

    def test_figure_layout_and_safe_area(self):
        for value in [HEADLINE, "年底总容量达到114吉瓦，同比增长40%。", "上海市场成交量同比增加20.15个百分点。" * 3]:
            font, lines = short._layout(value, True)
            self.assertEqual("".join(lines), value)
            for quantity in short.NUMBER.findall(value):
                self.assertIn(quantity, "\n".join(lines))
            panel = short._caption(value, True)
            x, y, right, bottom = panel.getbbox()
            self.assertGreaterEqual(font.size, 32)
            self.assertGreaterEqual(x, short.LEFT - 2)
            self.assertLessEqual(right, short.RIGHT + 2)
            self.assertGreater(y, 0)
            self.assertLess(bottom, 432)
            self.assertTrue(all(line[0] not in "，。！？”" for line in lines))

    @patch("buffer_short.shutil.which", return_value="edge-tts")
    @patch("buffer_short.subprocess.run", side_effect=subprocess.TimeoutExpired("edge-tts", 14))
    def test_voice_failure_keeps_original_music(self, run, which):
        with tempfile.TemporaryDirectory() as temp:
            counts = short._soundtrack([HEADLINE, LEAD], Path(temp))
            run.assert_called_once()
            with wave.open(f"{temp}/sound.wav", "rb") as audio:
                self.assertEqual(audio.getnframes(), sum(counts) * short.RATE // short.FPS)
                pcm = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")
                self.assertLess(np.max(np.abs(pcm)), 32767)
                self.assertGreater(np.std(pcm), 500)

    def test_caption_stays_until_voice_finishes(self):
        clip = np.full(9 * short.RATE, .1)
        with tempfile.TemporaryDirectory() as temp, patch("buffer_short._speech", return_value=[clip]):
            count, = short._soundtrack(["这是一条短标题"], Path(temp))
            self.assertGreater(count / short.FPS, len(clip) / short.RATE)

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "ffmpeg suite required")
    def test_offline_encode(self):
        with tempfile.TemporaryDirectory() as temp, patch("buffer_short._speech", return_value=[]):
            path = Path(temp) / "short.mp4"
            short.render_short("研报速读：" + HEADLINE, [LEAD], path)
            streams = json.loads(subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)]
            ))["streams"]
            video, audio = streams
            self.assertEqual((video["codec_name"], audio["codec_name"]), ("h264", "aac"))
            self.assertEqual(video["width"] * 16, video["height"] * 9)
            self.assertEqual(video["pix_fmt"], "yuv420p")
            self.assertAlmostEqual(float(video["duration"]), float(audio["duration"]), delta=.1)
            self.assertLess(float(video["duration"]), 60)
            self.assertEqual(list(Path(temp).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
