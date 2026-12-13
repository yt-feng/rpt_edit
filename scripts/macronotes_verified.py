"""Read a verified, non-preview MacroNotes edition without installing files."""
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
import re
import subprocess
import time
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

if __package__:
    from .macronotes_history import NAME, find_artifacts
else:
    from macronotes_history import NAME, find_artifacts


_FILES = {"episode.json", "episode.mp3", "transcript.txt", "shownotes.txt"}
_PILOT_DAY = "20261213"
_PILOT_KEY = "a8918547fe6d864ed06bf001"
_PILOT_V1 = "5e9b2effbfead1fee4eaa00dc3b11b382866c6fe94c37eaff6b20bedd7cfa592"
_SPEAKER = "zh_male_iclvop_surenyyypeixun"
_NOTICE = re.compile(
    r"(?:本期|本集|本节目|本段|本音频).{0,12}(?:人工智能|AI).{0,10}(?:语音|合成|播报|朗读|配音)"
    r"|(?:人工智能|AI)合成语音", re.I)


def _download(repo: str, artifact: dict) -> bytes:
    if (artifact["expired"] is not False or type(artifact["id"]) is not int or artifact["id"] <= 0
            or not 800_000 < artifact["size_in_bytes"] < 10_000_000):
        raise RuntimeError("MacroNotes artifact unavailable or outside size limits")
    endpoint = f"repos/{repo}/actions/artifacts/{artifact['id']}/zip"
    for attempt in range(3):
        try:
            result = subprocess.run(["gh", "api", "--method", "GET", endpoint],
                                    capture_output=True, check=True, timeout=80)
            raw = result.stdout
            digest = artifact.get("digest")
            if digest and digest != "sha256:" + sha256(raw).hexdigest():
                raise ValueError("Archive checksum mismatch")
            return raw
        except (OSError, subprocess.SubprocessError, ValueError):
            if attempt == 2:
                raise RuntimeError("MacroNotes archive download or checksum failed") from None
            time.sleep(2 ** attempt)


def _verify(raw: bytes, day: str, key: str) -> tuple[dict, bytes]:
    with ZipFile(BytesIO(raw)) as archive:
        files = archive.infolist()
        if (len(files) != len(_FILES) or set(archive.namelist()) != _FILES
                or sum(f.file_size for f in files) > 12_000_000):
            raise ValueError("Unexpected archive")
        record = json.loads(archive.read("episode.json"))
        mp3 = archive.read("episode.mp3")
        transcript = archive.read("transcript.txt").decode("utf-8")
        notes = archive.read("shownotes.txt").decode("utf-8")

    audio = record["audio"]
    title, duration = record["title"], audio["duration"]
    digest = sha256(mp3).hexdigest()
    sentences = audio["sentences"]
    if (record["edition_version"] != 2 or record["day"] not in (day, f"{day[:4]}-{day[4:6]}-{day[6:]}")
            or record["source_key"] != key or record.get("preview") or record.get("preview_slug")
            or (day == _PILOT_DAY and (key != _PILOT_KEY or digest == _PILOT_V1))
            or not isinstance(title, str) or not title.strip()
            or not re.fullmatch(re.escape("https://kcdesk.com/blog/") + r"[0-9]{8}-[a-f0-9]+\.html", record["url"])
            or not mp3 or record["sha256"] != digest
            or type(duration) not in (int, float) or not 70 <= duration <= 420
            or not (audio["tts"] == "kokoro-multi-lang-v1_1"
                    or (audio["tts"] == "jianying" and audio.get("speaker") == _SPEAKER))
            or not isinstance(record["paragraphs"], list) or not record["paragraphs"]
            or transcript != "\n\n".join(record["paragraphs"]) + "\n"
            or "AI 合成" not in notes
            or not isinstance(sentences, list) or not sentences
            or not all(s["accepted"] is True and isinstance(s["numbers"], list)
                       and s["numbers"] == s["heard_numbers"] for s in sentences)):
        raise ValueError("Invalid MacroNotes edition")
    # The notice belongs in show notes only. Check both script and speech audit.
    for text in (title, transcript, *(s["text"] for s in sentences),
                 *(s.get("heard", "") for s in sentences)):
        if _NOTICE.search(re.sub(r"\s+", "", text)):
            raise ValueError("Unexpected spoken notice")
    return dict(title=title, notes=notes, duration=duration, size=len(mp3),
                sha256=digest, source_key=key), mp3


def fetch_verified(repo: str, day: date, source_key: str = "") -> tuple[dict, bytes]:
    """Select only the requested day and optional key. Never downgrade a failed redub."""
    try:
        stamp = day.strftime("%Y%m%d")
        # The history reader verifies repository, branch and workflow origin, skips
        # previews and selects the newest available official artifact for the day.
        artifact = find_artifacts(repo, day).get(stamp)
        match = NAME.fullmatch(artifact["name"]) if artifact else None
        if not match or match[1] != stamp or source_key not in ("", match[2]):
            raise RuntimeError("No matching official MacroNotes edition")
        return _verify(_download(repo, artifact), stamp, match[2])
    except (KeyError, ValueError, AttributeError, TypeError, BadZipFile, EOFError,
            OSError, ZlibError, NotImplementedError):
        raise RuntimeError("Cannot verify MacroNotes edition") from None
