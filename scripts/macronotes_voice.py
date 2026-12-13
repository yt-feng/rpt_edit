"""Jianying narration with an offline whole-episode fallback. Only replace the MP3 after checking the encoded audio."""
from difflib import SequenceMatcher
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
import wave

_RATE = 24000
_ASR_RATE = 16000
_TTS = "kokoro-multi-lang-v1_1"
_ASR = "sherpa-onnx-zipformer-ctc-zh-int8-2025-07-03"
# Keep a single narrator, adjusting the pace only on failed sentences.
_VARIANTS = ((3, 1.0), (3, 0.93), (3, 1.05), (3, 0.89))
SPEAKER = "zh_male_iclvop_surenyyypeixun"
TEMPO = 1.30
_PRIMARY = tuple((SPEAKER, speed) for speed in (TEMPO, 1.23, 1.15, 1.05))
_MIN_SIMILARITY = 0.90
_HAN = r"\u3400-\u9fff"
_DIGITS = "零一二三四五六七八九十百千万亿两兆"
_NUMBERS = re.compile(
    rf"负?(?:百分之|千分之|万分之)?[{_DIGITS}]+(?:点[{_DIGITS}]+)?"
    r"(?:个百分点|百分点|个基点|基点|美元|人民币|欧元|日元|港元|元|倍|成|年|月|日|季度)?"
)
_NORMALIZE = str.maketrans("〇0123456789", "零零一二三四五六七八九")


def _sentences(paragraph: str) -> list[str]:
    """Split on punctuation only, never bisect a quantity or proper noun."""
    clean = re.sub(r'[\s“”‘’《》「」『』（）()【】"\']', "", paragraph).replace("〇", "零")
    clean = clean.translate(str.maketrans(",;:!?", "，；：！？"))
    clean = re.sub(r"[—…]+", "，", clean)
    if not re.fullmatch(rf"[{_HAN}，。：；！？、]+", clean):
        raise ValueError("Expected a normalized Mandarin script, without Latin letters or digits")
    result = []
    for sentence in re.findall(r"[^。；！？]+[。；！？]?", clean):
        while len(sentence) > 64:
            breaks = [i for i, c in enumerate(sentence[:64]) if i and c in "，：、"]
            if not breaks:
                raise ValueError(f"Add a pause to this long sentence: {sentence[:20]}")
            # Balance clauses so the final one is not a fragment of a few syllables.
            goal = len(sentence) / math.ceil(len(sentence) / 64)
            cut = min(breaks, key=lambda i: abs(i - goal))
            result.append(sentence[:cut] + "。")
            sentence = sentence[cut + 1:]
        if re.search(rf"[{_HAN}]", sentence):
            result.append(sentence if sentence[-1] in "。！？；" else sentence + "。")
    if not result:
        raise ValueError("Each paragraph must contain speech")
    # A short lead such as "先看时间这一端。" sounds clipped in isolation.
    # Give the narrator and the recognizer the following sentence as context.
    # Keep the sentence boundary, the paragraph start and exact numeric checks.
    if (len(result) >= 2 and result[0].endswith("。") and len(result[0]) <= 10
            and 14 <= len(result[1]) <= 64 - len(result[0])):
        result[:2] = [result[0] + result[1]]
    return result


def _assess(expected: str, heard: str, phones: dict) -> dict:
    def normalize(text):
        return re.sub(rf"[^{_HAN}]", "", text.translate(_NORMALIZE))

    a, b = normalize(expected), normalize(heard)
    # A homophone in a company name is a common recognition error. Quantities,
    # including signs, decimals and scale, must still agree in the actual transcript.
    def sound(text):
        return [phones.get(c, c) for c in text]

    literal = SequenceMatcher(None, a, b, autojunk=False).ratio()
    similarity = SequenceMatcher(None, sound(a), sound(b), autojunk=False).ratio()
    numbers, recognized = _NUMBERS.findall(a), _NUMBERS.findall(b)
    return {
        "heard": heard, "numbers": numbers, "heard_numbers": recognized,
        "similarity": round(similarity, 5), "literal_similarity": round(literal, 5),
        "accepted": bool(a and b and similarity >= _MIN_SIMILARITY and
                         literal >= 0.76 and numbers == recognized),
    }


def _engines(models, offline):
    import sherpa_onnx as so

    t, a = models / _TTS, models / _ASR
    lexicon = t / "lexicon-zh.txt"
    phones = {}
    with lexicon.open(encoding="utf-8") as rows:
        for row in rows:
            word, _, pronunciation = row.strip().partition(" ")
            if len(word) == 1 and pronunciation:
                phones[word] = pronunciation
    asr = so.OfflineRecognizer.from_zipformer_ctc(
        model=str(a / "model.int8.onnx"), tokens=str(a / "tokens.txt"), num_threads=2,
    )
    if not offline:
        return None, asr, phones
    kokoro = so.OfflineTtsKokoroModelConfig(
        model=str(t / "model.onnx"), voices=str(t / "voices.bin"),
        tokens=str(t / "tokens.txt"), lexicon=str(t / "lexicon-us-en.txt") + "," + str(lexicon),
    )
    config = so.OfflineTtsConfig(
        model=so.OfflineTtsModelConfig(kokoro=kokoro, num_threads=2),
        max_num_sentences=1, silence_scale=0.45,
    )
    if not config.validate():
        raise ValueError("Invalid Kokoro model configuration")
    tts = so.OfflineTts(config)
    return tts, asr, phones


def _speak(tts, text, voice, speed):
    import numpy as np

    clip = tts.generate(text, sid=voice, speed=speed)
    samples = np.asarray(clip.samples, dtype=np.float32)
    if clip.sample_rate != _RATE or not samples.size or not np.isfinite(samples).all():
        raise RuntimeError("Voice engine returned invalid audio")
    return _prepare(samples)


def _prepare(samples):
    import numpy as np
    peak = float(np.abs(samples).max())
    if peak < 1e-4:
        raise RuntimeError("Voice engine returned silence")
    active = np.flatnonzero(np.abs(samples) > 0.005 * peak)
    samples = samples[max(0, active[0] - 1500):active[-1] + 2100].copy()
    samples *= min(0.84 / peak, 0.1 / float(np.sqrt(np.mean(samples ** 2))))
    fade = np.linspace(0, 1, min(len(samples) // 2, 120))
    if not len(fade):
        raise RuntimeError("Voice engine returned a truncated clip")
    samples[:len(fade)] *= fade
    samples[-len(fade):] *= fade[::-1]
    return samples


def _join(units, clips):
    import numpy as np

    parts, starts, bounds = [], [], []
    offset = 0
    for i, ((paragraph, _), clip) in enumerate(zip(units, clips)):
        first = not i or units[i - 1][0] != paragraph
        gap = int(_RATE * (0.12 if not i else 0.47 if first else 0.19))
        parts.extend([np.zeros(gap, dtype=np.float32), clip])
        offset += gap
        if first:
            starts.append(offset / _RATE)
        bounds.append((offset / _RATE, (offset + len(clip)) / _RATE))
        offset += len(clip)
    parts.append(np.zeros(int(0.35 * _RATE), dtype=np.float32))
    return np.concatenate(parts), starts, bounds


def _ffmpeg(args, raw=None):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-y", *args],
        input=raw, capture_output=True, timeout=240, check=True,
    )


def _master(samples, path, engine):
    """Two passes followed by metering the encoded file and decoding it for ASR."""
    import numpy as np

    source = ["-f", "f32le", "-ar", str(_RATE), "-ac", "1", "-i", "pipe:0"]
    raw = samples.astype("<f4", copy=False).tobytes()
    target = "loudnorm=I=-16:TP=-2:LRA=7"

    def measure(args, pcm=None):
        run = _ffmpeg([*args, "-af", target + ":print_format=json", "-f", "null", "-"], pcm)
        stats = json.loads(run.stderr[run.stderr.rindex(b"{"):run.stderr.rindex(b"}") + 1])
        return {k: float(stats[k]) for k in
                ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}

    m = measure(source, raw)
    if not all(map(math.isfinite, m.values())):
        raise RuntimeError("Unmeasurable loudness")
    filters = (f"{target}:measured_I={m['input_i']}:measured_TP={m['input_tp']}"
               f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
               f":offset={m['target_offset']}:linear=true")
    _ffmpeg([*source, "-af", filters, "-ar", str(_RATE), "-ac", "1",
             "-c:a", "libmp3lame", "-b:a", "96k", "-id3v2_version", "3",
             "-metadata", f"AI_GENERATED={engine}", str(path)], raw)
    encoded = ["-i", str(path)]
    result = measure(encoded)
    if not (-17.5 <= result["input_i"] <= -14.5 and result["input_tp"] <= -0.5):
        raise RuntimeError(f"Encoded narration outside loudness limits: {result}")
    audio = _ffmpeg([*encoded, "-ar", str(_ASR_RATE), "-ac", "1", "-f", "f32le", "-"]).stdout
    decoded = np.frombuffer(audio, dtype="<f4")
    if abs(len(decoded) / _ASR_RATE - len(samples) / _RATE) > 0.06:
        raise RuntimeError("MP3 duration does not match the narration")
    return decoded, {"lufs": result["input_i"], "true_peak_dbtp": result["input_tp"]}


def _transcribe(asr, decoded, bounds):
    import numpy as np

    start, end = (round(t * _ASR_RATE) for t in bounds)
    stream = asr.create_stream()
    stream.accept_waveform(_ASR_RATE, np.pad(decoded[start:end], (4800, 4800)))
    asr.decode_stream(stream)
    return stream.result.text


class VoiceFailure(RuntimeError):
    """A provider or narration failed, not a packaging error."""


def _enterprise(text, speed, work):
    """Use the same pinned renderer as the daily commentary. No mixed speakers."""
    import numpy as np
    try:
        from old_powerful.jianying_tts import synthesize_script
    except ImportError:
        raise VoiceFailure("renderer unavailable") from None
    wav = work / "segment.wav"
    try:
        meta = synthesize_script(text, wav, speaker=SPEAKER, tempo=speed, pitch_semitones=0.0,
                                 gain_db=0.0, timeout=14, cache_dir=work / "cache")
        if (meta["speaker"] != SPEAKER or not meta["timings"]
                or any(t["voice"] != SPEAKER or t["tempo"] != speed for t in meta["timings"])):
            raise VoiceFailure("Unexpected voice")
        with wave.open(str(wav), "rb") as stream:
            if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) != (_RATE, 1, 2):
                raise VoiceFailure("Unexpected WAV format")
            raw = stream.readframes(stream.getnframes())
        if not raw:
            raise VoiceFailure("Missing speech")
        return _prepare(np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768)
    except Exception as exc:
        # Never pass through renderer responses or internal request details to public logs.
        raise VoiceFailure("Primary synthesis failed: " + type(exc).__name__) from None


def _render(paragraphs, path, models, *, offline):
    variants = _VARIANTS if offline else _PRIMARY
    engine = _TTS if offline else "jianying"
    if not paragraphs or isinstance(paragraphs, str):
        raise ValueError("Expected a nonempty list of paragraphs")
    units = [(p, s) for p, paragraph in enumerate(paragraphs) for s in _sentences(paragraph)]
    tts, asr, phones = _engines(models, offline)
    path.parent.mkdir(parents=True, exist_ok=True)
    clips, attempts = [None] * len(units), [0] * len(units)
    failed = list(range(len(units)))
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "episode.mp3"
        for _ in variants:
            for i in failed:
                voice, speed = variants[attempts[i]]
                text = units[i][1]
                clips[i] = (_speak(tts, text, voice, speed) if offline
                            else _enterprise(text, speed, Path(tmp)))
                attempts[i] += 1
            samples, starts, bounds = _join(units, clips)
            decoded, levels = _master(samples, staged, engine)
            checks = []
            for i, (p, text) in enumerate(units):
                verdict = _assess(text, _transcribe(asr, decoded, bounds[i]), phones)
                voice, speed = variants[attempts[i] - 1]
                checks.append(dict(verdict, paragraph=p, text=text, start=bounds[i][0],
                                   end=bounds[i][1], voice=voice, speed=speed, attempts=attempts[i]))
            failed = [i for i, v in enumerate(checks) if not v["accepted"]]
            if failed:
                print("Voice check retry", [(i, checks[i]["text"][:18], checks[i]["heard"][:18]) for i in failed], flush=True)
            if not failed:
                score = sum(len(c["text"]) * c["similarity"] for c in checks)
                info = dict(duration=len(decoded) / _ASR_RATE, starts=starts, **levels,
                            similarity=round(score / sum(len(c["text"]) for c in checks), 5),
                            sentences=checks, tts=engine, asr=_ASR, speaker=variants[0][0],
                            tempo=variants[0][1], fallback=offline)
                staged.replace(path)
                return info
        raise VoiceFailure(f"Speech verification failed: {[checks[i] for i in failed][:4]}")

def render(paragraphs: list[str], path: Path, models: Path, *, primary_only=False) -> dict:
    """Every new edition starts with the enterprise voice, including after a fallback."""
    try:
        return _render(paragraphs, path, models, offline=False)
    except VoiceFailure as exc:
        if primary_only:
            raise
        reason = "verification" if str(exc).startswith("Speech verification") else "provider"
        print(f"Primary voice unavailable ({reason}). Rebuilding the entire episode offline.")
        result = _render(paragraphs, path, models, offline=True)
        result["fallback_reason"] = reason
        return result
