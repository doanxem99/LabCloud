"""Telegram notifier: best-effort delivery of alerts to one chat."""

from __future__ import annotations

import logging

import httpx

from labcloud.config import Settings

log = logging.getLogger(__name__)

SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"
TIMEOUT_S = 10


def send_telegram(settings: Settings, text: str) -> bool:
    """Post one message. Never raises; a missing config disables sending."""
    token = settings.telegram_bot_token
    chat_id = settings.telegram_chat_id
    if not token or not chat_id:
        log.warning("telegram disabled: bot token or chat id is not configured")
        return False
    try:
        response = httpx.post(
            SEND_URL.format(token=token),
            json={"chat_id": chat_id, "text": text},
            timeout=TIMEOUT_S,
        )
        payload = response.json()
        ok = payload.get("ok") is True
    except Exception as error:
        log.error("telegram failed: %s", error)
        return False
    if not ok:
        log.error(
            "telegram failed: %s",
            payload.get("description") or "api rejected the message",
        )
        return False
    log.info("telegram sent")
    return True
