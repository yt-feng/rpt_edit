"""In-memory artifacts and mocked GitHub calls. Requires no token or media tools."""
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
import subprocess
import unittest
from unittest.mock import patch
from zipfile import ZipFile

if __package__:
    from . import macronotes_verified as verified
    from . import macronotes_history as history
else:
    import macronotes_verified as verified
    import macronotes_history as history


REPO = "example/news"
DAY, STAMP = date(2026, 12, 14), "20261214"
KEY = "ab" * 12
NAME = f"macronotes-{STAMP}-{KEY}"
MP3 = b"ID3" + b"m" * 820_000
NOTES = "本期使用 AI 合成语音。\n\n00:00 开场\n"
SENTENCE = "欢迎收听宏观笔记。"


def bundle(*, record=None, audio=None, sentence=None, files=None):
    check = dict(text=SENTENCE, heard="欢迎收听宏观笔记", accepted=True, numbers=[], heard_numbers=[])
    check.update(sentence or {})
    voice = dict(tts="jianying", speaker="zh_male_iclvop_surenyyypeixun",
                 duration=123.5, sentences=[check])
    voice.update(audio or {})
    metadata = dict(edition_version=2, day=DAY.isoformat(), source_key=KEY,
                    title="统计口径", url="https://kcdesk.com/blog/20261212-abc678.html",
                    paragraphs=[SENTENCE], audio=voice, sha256=sha256(MP3).hexdigest())
    metadata.update(record or {})
    data = {"episode.json": json.dumps(metadata), "episode.mp3": MP3,
            "shownotes.txt": NOTES, "transcript.txt": SENTENCE + "\n"}
    data.update(files or {})
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        for name, content in data.items():
            if content is not None:
                archive.writestr(name, content)
    return buf.getvalue()


def artifact(raw, **updates):
    values = dict(name=NAME, expired=False, id=81, size_in_bytes=len(raw),
                  digest="sha256:" + sha256(raw).hexdigest())
    values.update(updates)
    return values


class VerifiedTests(unittest.TestCase):
    def setUp(self):
        self.run = self.start_patch(verified.subprocess, "run")
        self.pause = self.start_patch(verified.time, "sleep")
        self.find = self.start_patch(verified, "find_artifacts")

    def start_patch(self, module, name):
        p = patch.object(module, name)
        self.addCleanup(p.stop)
        return p.start()

    def provide(self, raw, **updates):
        self.find.return_value = {STAMP: artifact(raw, **updates)}
        self.run.return_value = subprocess.CompletedProcess([], 0, raw)

    def test_verified_fields_and_voices(self):
        for engine in ("jianying", "kokoro-multi-lang-v1_1"):
            self.provide(bundle(audio={"tts": engine}))
            row, mp3 = verified.fetch_verified(REPO, DAY, KEY)
            self.assertEqual(row, dict(title="统计口径", notes=NOTES, duration=123.5,
                                       size=len(MP3), sha256=sha256(MP3).hexdigest(), source_key=KEY))
            self.assertEqual(mp3, MP3)
            self.find.assert_called_with(REPO, DAY)
            self.assertEqual(self.run.call_args.args[0],
                             ["gh", "api", "--method", "GET", "repos/example/news/actions/artifacts/81/zip"])

    def test_exact_day_key_official_only(self):
        self.find.return_value = {}
        with self.assertRaises(RuntimeError):
            verified.fetch_verified(REPO, DAY)
        for changes in ({"name": "macronotes-preview-" + STAMP + "-" + KEY},
                        {"name": NAME.replace(STAMP, "20261215")}, {"expired": True},
                        {"size_in_bytes": 1}, {"size_in_bytes": 11_000_000}, {}):
            self.provide(bundle(), **changes)
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                verified.fetch_verified(REPO, DAY, "" if changes else "c" * 24)
        self.run.assert_not_called()

    def test_bad_archives_and_records(self):
        cases = [
            {"files": {"other": "extra"}}, {"files": {"shownotes.txt": None}},
            {"files": {"shownotes.txt": "未声明"}}, {"files": {"episode.mp3": MP3 + b"x"}},
            {"files": {"transcript.txt": SENTENCE}}, {"files": {"episode.json": b"broken"}},
            {"record": {"edition_version": 1}}, {"record": {"preview": True}},
            {"record": {"day": "2026-12-15"}}, {"record": {"source_key": "2" * 24}},
            {"record": {"url": "https://example.org/missing"}},
            {"audio": {"speaker": "other"}}, {"audio": {"tts": "unknown"}},
            {"audio": {"sentences": []}}, {"audio": {"duration": float("nan")}},
            {"sentence": {"accepted": False}}, {"sentence": {"numbers": ["一万"]}},
            {"sentence": {"text": "本集由 人工智能 合成语音播报。"}},
            {"sentence": {"heard": "本期使用人工智能合成语音"}},
            {"record": {"title": "本期 AI 合成语音"}},
            {"record": {"paragraphs": [NOTES]}, "files": {"transcript.txt": NOTES + "\n"}},
        ]
        for index, kwargs in enumerate(cases):
            self.provide(bundle(**kwargs))
            with self.subTest(index=index), self.assertRaises(RuntimeError):
                verified.fetch_verified(REPO, DAY)
        self.provide(b"bad zip", size_in_bytes=900_000)
        with self.assertRaises(RuntimeError):
            verified.fetch_verified(REPO, DAY)

    def test_pilot_key_pin(self):
        raw = bundle(record={"day": "2026-12-13"})
        self.find.return_value = {"20261213": artifact(raw, name=NAME.replace(STAMP, "20261213"))}
        self.run.return_value = subprocess.CompletedProcess([], 0, raw)
        with self.assertRaises(RuntimeError):
            verified.fetch_verified(REPO, date(2026, 12, 13))

    def test_bounded_retries_and_archive_checksum(self):
        raw = bundle()
        self.provide(raw)
        success = subprocess.CompletedProcess([], 0, raw)
        self.run.side_effect = [subprocess.TimeoutExpired("gh", 80),
                                subprocess.CompletedProcess([], 0, raw + b"x"), success]
        self.assertEqual(verified.fetch_verified(REPO, DAY)[1], MP3)
        self.assertEqual([c.args[0] for c in self.pause.call_args_list], [1, 2])
        self.run.side_effect = None
        self.provide(raw, digest="sha256:" + "0" * 64)
        with self.assertRaises(RuntimeError):
            verified.fetch_verified(REPO, DAY)
        self.assertEqual(self.run.call_count, 6)


class HistoryIntegrationTests(unittest.TestCase):
    def test_latest_official_redub_only(self):
        raw = bundle()
        repo = {"full_name": REPO, "id": 42}
        run = dict(id=1, event="workflow_dispatch", head_branch="main", repository=repo,
                   head_repository=repo, path=".github/workflows/macronotes-daily.yml",
                   created_at="2026-12-14T00:00:00Z")
        origin = dict(id=1, repository_id=42, head_repository_id=42, head_branch="main")
        rows = [artifact(raw, id=i, workflow_run=origin) for i in (4, 7, 3)]
        rows.append({"id": 8, "name": f"macronotes-preview-{STAMP}-{KEY}"})
        pages = [{"total_count": 1, "workflow_runs": [run]}, {"total_count": 4, "artifacts": rows}]
        with patch.object(history, "_get", side_effect=pages), \
             patch.object(verified.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, raw)) as get:
            self.assertEqual(verified.fetch_verified(REPO, DAY)[1], MP3)
            self.assertEqual(get.call_count, 1)
            self.assertTrue(get.call_args.args[0][-1].endswith("/artifacts/7/zip"))


if __name__ == "__main__":
    unittest.main()
