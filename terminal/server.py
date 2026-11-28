"""Full local terminal in one process: dashboard + API + Jarvis voice.

    uvicorn terminal.server:app --port 8000      ->  http://localhost:8000

Same page as the Vercel site, but writable (paper orders, jobs) and with local voice
(faster-whisper / Kokoro / openWakeWord) when installed. Bind to localhost only:
there is no login, so never expose this port to the internet.
"""
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .api import app as api_app

ROOT = Path(__file__).resolve().parent.parent

app = FastAPI(title="Mini Terminal (local)", docs_url=None)
app.mount("/api", api_app)
app.mount("/", StaticFiles(directory=ROOT / "public", html=True), name="dashboard")
