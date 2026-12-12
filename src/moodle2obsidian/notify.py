"""Optional Telegram report after a sync: what is new this week and the deadlines of the next 7 days."""

from __future__ import annotations

import logging

import httpx

from .auth.store import get_secret
from .errors import M2OError
from .log import register_secret

log = logging.getLogger(__name__)
API = "https://api.telegram.org"
LIMIT = 4000  # Telegram allows 4096 characters per message


def _token() -> str:
    token = get_secret("telegram_api_key")
    if not token:
        raise M2OError(
            "Нет токена Telegram-бота (@BotFather) — выполните: m2o set-key telegram",
            "No Telegram bot token (from @BotFather) — run: m2o set-key telegram",
        )
    register_secret(token)  # it is part of the URL: keep it out of logs and tracebacks
    return token


def _call(method: str, payload: dict[str, object]) -> dict[str, object]:
    try:
        response = httpx.post(f"{API}/bot{_token()}/{method}", json=payload, timeout=30, follow_redirects=False)
        data: dict[str, object] = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        name = type(exc).__name__
        raise M2OError(f"Telegram недоступен: {name}", f"Telegram unreachable: {name}") from None
    if not data.get("ok"):
        reason = str(data.get("description") or response.status_code)
        raise M2OError(f"Telegram: {reason}", f"Telegram: {reason}")
    return data


def detect_chat_id() -> str:
    """The chat of the latest message sent to the bot (the user writes /start to it first)."""
    updates = _call("getUpdates", {"limit": 20}).get("result") or []
    for update in reversed(updates if isinstance(updates, list) else []):
        chat = ((update.get("message") or {}).get("chat") or {}) if isinstance(update, dict) else {}
        if chat.get("id") is not None:
            return str(chat["id"])
    raise M2OError(
        "Напишите боту любое сообщение (например /start) и повторите.",
        "Send any message (e.g. /start) to your bot, then retry.",
    )


def send(chat_id: str, text: str) -> None:
    if len(text) > LIMIT:
        text = text[: LIMIT - 1] + "…"
    # plain text, no parse_mode: course titles cannot inject formatting or links
    _call("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})


def report_text(stats: list[str], new_this_week: list[str], upcoming: list[str], language: str) -> str:
    uk = language == "uk"
    parts = ["📚 Moodle → Obsidian", "\n".join(stats)]
    if new_this_week:
        lines = new_this_week[:15] + ([f"… +{len(new_this_week) - 15}"] if len(new_this_week) > 15 else [])
        head = "🆕 Нове за тиждень:" if uk else "🆕 New this week:"
        parts.append(head + "\n" + "\n".join(f"• {x}" for x in lines))
    if upcoming:
        head = "⏰ Дедлайни (7 днів):" if uk else "⏰ Deadlines (7 days):"
        parts.append(head + "\n" + "\n".join(f"• {x}" for x in upcoming))
    return "\n\n".join(parts)
