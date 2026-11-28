import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("TERMINAL_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TERMINAL_PDFS", str(tmp_path / "pdfs"))
    monkeypatch.setenv("KILL_FILE", str(tmp_path / "KILL"))
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    monkeypatch.setenv("MAX_ORDERS_PER_SEC", "8")
    monkeypatch.delenv("ENABLE_LIVE_TRADING", raising=False)
    from terminal.config import get_settings

    return get_settings()


@pytest.fixture
def conn(settings):
    from terminal import db

    return db.connect(settings.db_path)
