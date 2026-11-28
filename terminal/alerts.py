"""Telegram alerts (free). Without a bot token, alerts are printed instead."""
from __future__ import annotations

import logging

import requests

log = logging.getLogger(__name__)


def send(settings, text: str) -> bool:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        print(f"[ALERT] {text}")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
            json={"chat_id": settings.telegram_chat_id, "text": text[:4000], "disable_web_page_preview": True},
            timeout=10,
        )
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        log.warning("Telegram send failed: %s", e)
        return False
