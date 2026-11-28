"""Hands-free mode: "Hey Jarvis" wake word (openWakeWord) + end-of-speech detection.

The mic is only listened to when you switch hands-free ON in the dashboard (or run
voice/jarvis_local.py). Audio is processed in memory on your machine and never stored.

Input: 16 kHz mono int16 PCM in any chunk size. The detector re-blocks it into the
80 ms (1280-sample) frames openWakeWord expects.

Install: pip install openwakeword   (first run downloads the small hey_jarvis model)
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

log = logging.getLogger("voice.wake")
FRAME = 1280  # 80 ms @ 16 kHz


def available() -> bool:
    try:
        import openwakeword  # noqa: F401

        return True
    except ImportError:
        return False


class WakeWord:
    def __init__(self, model_name: str = "hey_jarvis", threshold: float = 0.5, model=None):
        if model is None:
            from openwakeword.model import Model
            from openwakeword.utils import download_models

            try:
                download_models([model_name])  # ~1 MB, once; plus the shared feature models
            except Exception as e:  # noqa: BLE001 - offline: use what's installed
                log.info("wake-word model download skipped: %s", e)
            model = Model(wakeword_models=[model_name], inference_framework="onnx")
        self.model, self.name, self.threshold = model, model_name, threshold

    def detect(self, frame: np.ndarray) -> bool:
        scores = self.model.predict(frame)
        return any(v >= self.threshold for k, v in scores.items() if self.name in k)

    def reset(self) -> None:
        if hasattr(self.model, "reset"):
            self.model.reset()


@dataclass
class Endpointer:
    """Collects the utterance after the wake word; ends after `silence_ms` of quiet."""
    silence_ms: int = 900
    max_ms: int = 12000
    min_ms: int = 600
    level: float = 500.0  # int16 RMS treated as speech
    buf: bytearray = field(default_factory=bytearray)
    quiet_ms: int = 0
    total_ms: int = 0

    def push(self, frame: np.ndarray) -> bool:
        """Add an 80 ms frame; return True when the utterance is complete."""
        self.buf += frame.astype("<i2").tobytes()
        self.total_ms += 80
        rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))) if len(frame) else 0.0
        self.quiet_ms = self.quiet_ms + 80 if rms < self.level else 0
        return self.total_ms >= self.max_ms or (self.total_ms >= self.min_ms and self.quiet_ms >= self.silence_ms)


class HandsFree:
    """State machine: LISTENING (for wake word) -> RECORDING (utterance) -> returns PCM."""

    def __init__(self, wake: WakeWord):
        self.wake = wake
        self.state = "LISTENING"
        self.pending = np.zeros(0, dtype=np.int16)
        self.ep: Endpointer | None = None

    def feed(self, pcm16: bytes) -> list[tuple[str, bytes | None]]:
        """Returns events: ('wake', None) and ('utterance', pcm_bytes)."""
        events = []
        self.pending = np.concatenate([self.pending, np.frombuffer(pcm16, dtype=np.int16)])
        while len(self.pending) >= FRAME:
            frame, self.pending = self.pending[:FRAME], self.pending[FRAME:]
            if self.state == "LISTENING":
                if self.wake.detect(frame):
                    self.state, self.ep = "RECORDING", Endpointer()
                    events.append(("wake", None))
            elif self.ep.push(frame):
                events.append(("utterance", bytes(self.ep.buf)))
                self.state, self.ep = "LISTENING", None
                self.wake.reset()
        return events
