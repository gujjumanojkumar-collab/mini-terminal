"""Vercel serverless entry point (Python runtime, ASGI).

The hosted site is a READ-ONLY window onto a data snapshot:
* web/snapshot.db (committed by you with scripts/export_snapshot.py) if present, else
* freshly generated MADE-UP demo data.
No scraping and no orders run here: Vercel's US-based serverless IPs are often blocked
by NSE, there is no long-running scheduler, and SEBI requires orders from your
registered static IP. Run jobs + execution on your PC or an Indian VPS.
"""
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path("/tmp/mini-terminal")
TMP.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("TERMINAL_DB", str(TMP / "terminal.db"))
os.environ.setdefault("TERMINAL_CACHE", str(TMP / "cache"))
os.environ.setdefault("TERMINAL_PDFS", str(TMP / "pdfs"))
os.environ.setdefault("KILL_FILE", str(TMP / "KILL_SWITCH"))
os.environ.setdefault("MACRO_CSV", str(TMP / "macro_manual.csv"))
os.environ.setdefault("PUBLIC_READONLY", "1")
os.environ["TRADING_MODE"] = "PAPER"
sys.path.insert(0, str(ROOT))

db_file = Path(os.environ["TERMINAL_DB"])
if not db_file.exists():
    snap = ROOT / "web" / "snapshot.db"
    if snap.exists():
        shutil.copy(snap, db_file)
    else:
        from scripts.demo_data import main as make_demo

        make_demo(days=600, db_path=str(db_file))

from fastapi import FastAPI  # noqa: E402

from terminal.api import app as terminal_app  # noqa: E402

app = FastAPI(docs_url=None, redoc_url=None)
app.mount("/api", terminal_app)
