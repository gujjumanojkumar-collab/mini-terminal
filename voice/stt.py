"""Speech-to-text ("ears"): faster-whisper, running locally on CPU.

* `small.en` (~460 MB, int8) handles Indian-English accents well on a normal laptop;
  `base.en` is faster, `medium.en` more accurate. The model downloads once from
  Hugging Face on first use, then works offline.
* A domain prompt (watchlist symbols + trading words) nudges recognition toward
  "COALINDIA", "GTT", "stop-loss" instead of look-alike words.
* If faster-whisper isn't installed, the dashboard falls back to the browser's
  Web Speech API (free, no install, but Chrome sends that audio to Google).
"""
from __future__ import annotations

import io
import logging
import threading

log = logging.getLogger("voice.stt")

_model = None
_lock = threading.Lock()


def available() -> bool:
    try:
        import faster_whisper  # noqa: F401

        return True
    except ImportError:
        return False


def _load(settings):
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel

            log.info("loading faster-whisper %s on %s/%s", settings.stt_model, settings.stt_device, settings.stt_compute)
            _model = WhisperModel(settings.stt_model, device=settings.stt_device, compute_type=settings.stt_compute)
    return _model


def hint_prompt(symbols: list[str]) -> str:
    return ("Indian stock market. NSE, BSE, GTT order, stop-loss, target, delivery percentage, bulk deal, "
            "board meeting, ex-dividend, rupees. Symbols: " + ", ".join(sorted(symbols)[:40]) + ".")


def transcribe(settings, audio: bytes | io.BytesIO, symbols: list[str] | None = None) -> str:
    """`audio`: any container ffmpeg/PyAV can decode (webm/opus from the browser, wav, mp3...)."""
    model = _load(settings)
    src = io.BytesIO(audio) if isinstance(audio, (bytes, bytearray)) else audio
    segments, _info = model.transcribe(
        src, language="en", beam_size=5, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 400},
        initial_prompt=hint_prompt(symbols or []),
        condition_on_previous_text=False,
    )
    return " ".join(s.text.strip() for s in segments).strip()


def transcribe_pcm16(settings, pcm: bytes, symbols: list[str] | None = None, rate: int = 16000) -> str:
    """Raw 16-bit mono PCM (from the wake-word stream)."""
    import numpy as np

    model = _load(settings)
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if rate != 16000:
        raise ValueError("expects 16 kHz PCM")
    segments, _ = model.transcribe(audio, language="en", beam_size=5, vad_filter=True,
                                   initial_prompt=hint_prompt(symbols or []), condition_on_previous_text=False)
    return " ".join(s.text.strip() for s in segments).strip()
