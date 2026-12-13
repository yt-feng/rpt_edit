"""Offline Mandarin narration. Only replace the MP3 after checking the encoded audio."""
from difflib import SequenceMatcher
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile

_RATE = 24000
_ASR_RATE = 16000
_TTS = "kokoro-multi-lang-v1_1"
_ASR = "sherpa-onnx-zipformer-ctc-zh-int8-2025-07-03"
# Keep a single narrator, adjusting the pace only on failed sentences.
_VARIANTS = ((3, 1.0), (3, 0.93), (3, 1.05), (3, 0.89))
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


def _engines(models):
    import sherpa_onnx as so

    t, a = models / _TTS, models / _ASR
    lexicon = t / "lexicon-zh.txt"
    phones = {}
    with lexicon.open(encoding="utf-8") as rows:
        for row in rows:
            word, _, pronunciation = row.strip().partition(" ")
            if len(word) == 1 and pronunciation:
                phones[word] = pronunciation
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
    asr = so.OfflineRecognizer.from_zipformer_ctc(
        model=str(a / "model.int8.onnx"), tokens=str(a / "tokens.txt"), num_threads=2,
    )
    return tts, asr, phones


def _speak(tts, text, voice, speed):
    import numpy as np

    clip = tts.generate(text, sid=voice, speed=speed)
    samples = np.asarray(clip.samples, dtype=np.float32)
    if clip.sample_rate != _RATE or not samples.size or not np.isfinite(samples).all():
        raise RuntimeError("Kokoro returned invalid audio")
    peak = float(np.abs(samples).max())
    if peak < 1e-4:
        raise RuntimeError("Kokoro returned silence")
    active = np.flatnonzero(np.abs(samples) > 0.005 * peak)
    samples = samples[max(0, active[0] - 1500):active[-1] + 2100].copy()
    samples *= min(0.84 / peak, 0.1 / float(np.sqrt(np.mean(samples ** 2))))
    fade = np.linspace(0, 1, min(len(samples) // 2, 120))
    if not len(fade):
        raise RuntimeError("Kokoro returned a truncated clip")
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


def _master(samples, path):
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
             "-metadata", "comment=本期使用 AI 合成语音播报。",
             "-metadata", "AI_GENERATED=Kokoro v1.1 synthetic speech", str(path)], raw)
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


def render(paragraphs: list[str], path: Path, models: Path) -> dict:
    """Synthesize one episode and return JSON-safe timings and per-sentence checks."""
    if not paragraphs or isinstance(paragraphs, str):
        raise ValueError("Expected a nonempty list of paragraphs")
    units = [(p, s) for p, paragraph in enumerate(paragraphs) for s in _sentences(paragraph)]
    tts, asr, phones = _engines(models)
    path.parent.mkdir(parents=True, exist_ok=True)
    clips, attempts = [None] * len(units), [0] * len(units)
    failed = list(range(len(units)))
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "episode.mp3"
        for _ in _VARIANTS:
            for i in failed:
                clips[i] = _speak(tts, units[i][1], *_VARIANTS[attempts[i]])
                attempts[i] += 1
            samples, starts, bounds = _join(units, clips)
            decoded, levels = _master(samples, staged)
            checks = []
            for i, (p, text) in enumerate(units):
                verdict = _assess(text, _transcribe(asr, decoded, bounds[i]), phones)
                voice, speed = _VARIANTS[attempts[i] - 1]
                checks.append(dict(verdict, paragraph=p, text=text, start=bounds[i][0],
                                   end=bounds[i][1], voice=voice, speed=speed, attempts=attempts[i]))
            failed = [i for i, v in enumerate(checks) if not v["accepted"]]
            if failed:
                print("Voice check retry", [(i, checks[i]["text"][:18], checks[i]["heard"][:18]) for i in failed], flush=True)
            if not failed:
                score = sum(len(c["text"]) * c["similarity"] for c in checks)
                info = dict(duration=len(decoded) / _ASR_RATE, starts=starts, **levels,
                            similarity=round(score / sum(len(c["text"]) for c in checks), 5),
                            sentences=checks, tts=_TTS, asr=_ASR)
                staged.replace(path)
                return info
        raise RuntimeError(f"Speech verification failed: {[checks[i] for i in failed][:4]}")
