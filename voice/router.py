"""Voice endpoints: audio in -> faster-whisper -> Jarvis agents -> Kokoro audio out.

GET  /voice/status   which local engines are installed (the UI picks fallbacks from this)
POST /voice/ask      multipart: audio=<webm/wav blob>, session_id, tts=1  -> {transcript, reply, audio_b64}
WS   /voice/ws       one socket for push-to-talk, typed text, confirm clicks and hands-free streaming

WebSocket protocol
  client -> server  text  {"type":"hello","session_id":"...","tts":true}
                    bytes  push-to-talk: one complete recording (webm/opus or wav) per message
                    text  {"type":"handsfree","on":true}   then bytes = raw 16 kHz int16 PCM chunks
                    text  {"type":"text","text":"..."}     (typed, or browser Web Speech transcript)
                    text  {"type":"confirm","pending_id":"...","code":"1234"}   (UI click)
                    text  {"type":"cancel"}
  server -> client  {"type":"ready","stt":bool,"tts":bool,"wake":bool}
                    {"type":"wake"} {"type":"transcript","text":...}
                    {"type":"reply","reply":{...},"audio":bool}  followed by one binary WAV if audio
                    {"type":"error","message":...}

Hands-free audio never leaves the machine and is never written to disk.
Serverless hosts (Vercel) can't hold WebSockets or run these models: there the
dashboard uses the browser's Web Speech API + SpeechSynthesis with /agent/ask.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Callable

from fastapi import APIRouter, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect

from agents import guardrail
from agents.orchestrator import Jarvis
from terminal import db

from . import stt, tts, wakeword

log = logging.getLogger("voice")
MAX_UPLOAD = 5 * 1024 * 1024  # ~5 min of opus; protects the server


def status(settings) -> dict:
    off = settings.public_readonly or not settings.voice_enabled
    return {"enabled": bool(settings.voice_enabled), "stt": (not off) and stt.available(), "tts": (not off) and tts.available(),
            "wake": (not off) and wakeword.available(), "websocket": not off,
            "stt_model": settings.stt_model, "tts_voice": settings.tts_voice, "llm": settings.jarvis_llm}


def build(ctx: Callable[[], tuple]) -> APIRouter:
    r = APIRouter(prefix="/voice", tags=["voice"])

    @r.get("/status")
    def get_status():
        s, _ = ctx()
        return status(s)

    @r.post("/ask")
    async def ask(audio: UploadFile = File(...), session_id: str = Form("default"), tts_on: bool = Form(True, alias="tts")):
        s, conn = ctx()
        if not s.voice_enabled:
            raise HTTPException(403, "Voice is switched off (typing-only Jarvis). Set VOICE_ENABLED=1 to turn it on.")
        if not status(s)["stt"]:
            raise HTTPException(501, "Local speech-to-text not installed here; use the browser microphone mode.")
        data = await audio.read()
        if not data or len(data) > MAX_UPLOAD:
            raise HTTPException(413, "Audio missing or too long")
        text = await asyncio.to_thread(stt.transcribe, s, data, sorted(db.watch_symbols(conn)))
        if not text:
            return {"transcript": "", "reply": None, "audio_b64": None}
        reply = Jarvis(s, conn).handle(text, session_id, "voice")
        wav = await asyncio.to_thread(tts.synthesize, s, reply.speech) if tts_on else None
        return {"transcript": text, "reply": reply.model_dump(), "audio_b64": base64.b64encode(wav).decode() if wav else None}

    @r.websocket("/ws")
    async def ws(sock: WebSocket):
        s, conn = ctx()
        await sock.accept()
        st = status(s)
        if not st["websocket"]:
            await sock.send_json({"type": "error", "message": "Voice is off (typing-only Jarvis) or not available on the hosted site"})
            await sock.close()
            return
        session_id, speak, hands = "default", True, None
        await sock.send_json({"type": "ready", **st})

        async def respond(text: str, channel: str) -> None:
            await sock.send_json({"type": "transcript", "text": text})
            reply = Jarvis(s, conn).handle(text, session_id, channel)
            wav = await asyncio.to_thread(tts.synthesize, s, reply.speech) if speak and st["tts"] else None
            await sock.send_json({"type": "reply", "reply": reply.model_dump(), "audio": bool(wav)})
            if wav:
                await sock.send_bytes(wav)

        try:
            while True:
                msg = await sock.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    data = msg["bytes"]
                    if hands is not None:  # streaming PCM for wake word
                        for kind, pcm in await asyncio.to_thread(hands.feed, data):
                            if kind == "wake":
                                await sock.send_json({"type": "wake"})
                            elif pcm:
                                text = await asyncio.to_thread(stt.transcribe_pcm16, s, pcm, sorted(db.watch_symbols(conn)))
                                if text:
                                    await respond(text, "voice")
                        continue
                    if not st["stt"]:
                        await sock.send_json({"type": "error", "message": "faster-whisper not installed"})
                        continue
                    if len(data) > MAX_UPLOAD:
                        await sock.send_json({"type": "error", "message": "recording too long"})
                        continue
                    text = await asyncio.to_thread(stt.transcribe, s, data, sorted(db.watch_symbols(conn)))
                    if text:
                        await respond(text, "voice")
                    else:
                        await sock.send_json({"type": "error", "message": "I didn't catch that."})
                    continue
                m = json.loads(msg.get("text") or "{}")
                t = m.get("type")
                if t == "hello":
                    session_id = str(m.get("session_id") or "default")[:64]
                    speak = bool(m.get("tts", True))
                elif t == "text" and m.get("text"):
                    await respond(str(m["text"])[:500], m.get("channel", "text"))
                elif t == "confirm":
                    reply = guardrail.confirm(conn, s, session_id, str(m.get("code", "")), "ui_click", m.get("pending_id"))
                    wav = await asyncio.to_thread(tts.synthesize, s, reply.speech) if speak and st["tts"] else None
                    await sock.send_json({"type": "reply", "reply": reply.model_dump(), "audio": bool(wav)})
                    if wav:
                        await sock.send_bytes(wav)
                elif t == "cancel":
                    await sock.send_json({"type": "reply", "reply": guardrail.cancel(conn, session_id).model_dump(), "audio": False})
                elif t == "handsfree":
                    if m.get("on"):
                        if not (st["wake"] and st["stt"]):
                            await sock.send_json({"type": "error", "message": "openWakeWord or faster-whisper not installed"})
                            continue
                        hands = wakeword.HandsFree(await asyncio.to_thread(
                            wakeword.WakeWord, s.wakeword_model, s.wakeword_threshold))
                    else:
                        hands = None
                    await sock.send_json({"type": "handsfree", "on": hands is not None})
        except WebSocketDisconnect:
            pass

    return r
