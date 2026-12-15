"""Sending Telegram messages through the Bot API (used by web + worker)."""
import html
import logging

import httpx
from sqlalchemy import select

from .config import settings
from .models import TelegramChat

log = logging.getLogger("notify")


async def _send(token: str, chat_id: int, text: str, photo: str | None = None) -> bool:
    if not token:
        return False
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            if photo:
                with open(photo, "rb") as f:
                    r = await c.post(f"https://api.telegram.org/bot{token}/sendPhoto",
                                     data={"chat_id": chat_id, "caption": text[:1024], "parse_mode": "HTML"},
                                     files={"photo": f})
            else:
                r = await c.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                 json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                       "disable_web_page_preview": True})
            if r.status_code != 200:
                log.warning("telegram %s: %s", r.status_code, r.text[:200])
            return r.status_code == 200
    except Exception as e:  # network errors must never break monitoring
        log.warning("telegram error: %s", e)
        return False


async def notify_tenant(session, tenant_id: int, text: str, photo: str | None = None):
    chats = (await session.execute(select(TelegramChat.chat_id).where(TelegramChat.tenant_id == tenant_id))).scalars()
    for chat_id in set(chats):
        await _send(settings.client_bot_token, chat_id, text, photo)


async def notify_admins(text: str):
    token = settings.admin_bot_token or settings.client_bot_token
    for chat_id in settings.admin_chat_id_list:
        await _send(token, chat_id, text)


def esc(s) -> str:
    return html.escape(str(s or ""))
