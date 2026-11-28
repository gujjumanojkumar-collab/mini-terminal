"""Desktop hands-free Jarvis (no browser needed): say "Hey Jarvis", then your question.

    pip install faster-whisper kokoro soundfile openwakeword sounddevice
    python -m voice.jarvis_local            # Ctrl+C to stop

Everything runs on this laptop. Orders still need "confirm <code>" (or a click in the
dashboard). Mic audio is processed in memory only.
"""
from __future__ import annotations

import io
import logging
import queue
import sys
import wave

from agents.orchestrator import Jarvis
from terminal import db
from terminal.config import get_settings

from . import stt, tts, wakeword

RATE, BLOCK = 16000, 1280


def play(wav: bytes) -> None:
    import numpy as np
    import sounddevice as sd

    with wave.open(io.BytesIO(wav)) as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        sd.play(data, w.getframerate())
        sd.wait()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        import sounddevice as sd
    except ImportError:
        sys.exit("pip install sounddevice  (and faster-whisper, openwakeword, kokoro)")
    s = get_settings()
    conn = db.connect(s.db_path)
    jarvis = Jarvis(s, conn)
    hands = wakeword.HandsFree(wakeword.WakeWord(s.wakeword_model, s.wakeword_threshold))
    q: queue.Queue[bytes] = queue.Queue()

    def cb(indata, frames, t, status):  # noqa: ARG001
        q.put(bytes(indata))

    print('Listening for "Hey Jarvis"... (Ctrl+C to quit)')
    with sd.RawInputStream(samplerate=RATE, blocksize=BLOCK, channels=1, dtype="int16", callback=cb):
        while True:
            for kind, pcm in hands.feed(q.get()):
                if kind == "wake":
                    print("• yes?")
                    continue
                text = stt.transcribe_pcm16(s, pcm, sorted(db.watch_symbols(conn)))
                if not text:
                    continue
                print(f"you: {text}")
                reply = jarvis.handle(text, "desktop", "voice")
                print(f"jarvis: {reply.speech}")
                wav = tts.synthesize(s, reply.speech)
                if wav:
                    while not q.empty():  # drop audio captured while we were thinking
                        q.get_nowait()
                    play(wav)


if __name__ == "__main__":
    main()
