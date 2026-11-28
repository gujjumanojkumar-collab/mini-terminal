"""Text-to-speech ("voice"): Kokoro-82M, open-weights, runs locally on CPU (24 kHz).

Returns WAV bytes, or None when Kokoro isn't installed; the browser then speaks
the same text with its built-in SpeechSynthesis (free, a bit more robotic).

Install: pip install kokoro soundfile   (+ espeak-ng from your OS package manager)
Voices:  TTS_LANG=b TTS_VOICE=bm_george (British male), bf_emma (British female);
         TTS_LANG=a for US voices such as af_heart.
"""
from __future__ import annotations

import io
import logging
import re
import threading
import wave

log = logging.getLogger("voice.tts")
SAMPLE_RATE = 24000

_pipe = None
_lock = threading.Lock()


def available() -> bool:
    try:
        import kokoro  # noqa: F401

        return True
    except ImportError:
        return False


def speakable(text: str) -> str:
    """Make text sound right: '₹1,23,456' -> '1,23,456 rupees', 'GTT' -> 'G T T', '%' -> 'percent'."""
    t = re.sub(r"₹\s?([\d,]+(?:\.\d+)?)", r"\1 rupees", text)
    t = re.sub(r"\bGTT\b", "G T T", t)
    t = re.sub(r"\bNSE\b", "N S E", t)
    t = re.sub(r"\bBSE\b", "B S E", t)
    t = t.replace("%", " percent").replace("×", " times ")
    return t


def _load(settings):
    global _pipe
    with _lock:
        if _pipe is None:
            from kokoro import KPipeline

            log.info("loading Kokoro (lang %s)", settings.tts_lang)
            _pipe = KPipeline(lang_code=settings.tts_lang)
    return _pipe


def synthesize(settings, text: str) -> bytes | None:
    if not text or not available():
        return None
    import numpy as np

    pipe = _load(settings)
    chunks = []
    for result in pipe(speakable(text), voice=settings.tts_voice, speed=settings.tts_speed, split_pattern=r"(?<=[.!?])\s+"):
        audio = result.audio if hasattr(result, "audio") else result[2]
        if audio is not None:
            chunks.append(audio.detach().cpu().numpy() if hasattr(audio, "detach") else np.asarray(audio))
    if not chunks:
        return None
    return to_wav(np.concatenate(chunks), SAMPLE_RATE)


def to_wav(samples, rate: int) -> bytes:
    import numpy as np

    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()
