"""Provider-independent Telegram Rich message transport."""
from __future__ import annotations

import asyncio
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen



class RichDeliveryHold(RuntimeError):
    """A stable, sanitized delivery code, never a raw token-bearing URL."""


class RichBotAPI:
    """Narrow async Bot API adapter, with injected request for offline tests."""

    def __init__(self, bot_token, *, transport=None):
        if not isinstance(bot_token, str) or not bot_token or any(
                character.isspace() for character in bot_token):
            raise RichDeliveryHold("BOT_TOKEN_UNAVAILABLE")
        self._token = bot_token
        self._transport = transport or self._post

    def _post(self, method, data):
        url = "https://api.telegram.org/bot" + self._token + "/" + method
        body = json.dumps(data, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        try:
            with urlopen(Request(
                    url, data=body, method="POST",
                    headers={"Content-Type": "application/json"}), timeout=15
            ) as response:
                result = json.load(response)
        except HTTPError as exc:
            # Do not expose URLs, response body or the bot token in logs.
            if exc.code == 429:
                raise RichDeliveryHold("TELEGRAM_RATE_LIMITED") from None
            if exc.code in (400, 403, 404):
                raise RichDeliveryHold("TELEGRAM_MESSAGE_UNAVAILABLE") from None
            raise RichDeliveryHold("TELEGRAM_HTTP_UNCERTAIN") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise RichDeliveryHold("TELEGRAM_DELIVERY_UNCERTAIN") from None
        if not isinstance(result, dict):
            raise RichDeliveryHold("TELEGRAM_RESPONSE_UNVERIFIED")
        if result.get("ok") is not True:
            raise RichDeliveryHold("TELEGRAM_RESPONSE_UNVERIFIED")
        return result["result"]

    async def send(self, *, chat_id, rich_message):
        result = await asyncio.to_thread(
            self._transport, "sendRichMessage", {
                "chat_id": chat_id,
                "rich_message": rich_message,
                "protect_content": True,
            }
        )
        if not isinstance(result, dict) or type(result.get("message_id")) is not int:
            raise RichDeliveryHold("TELEGRAM_SEND_RECEIPT_UNVERIFIED")
        return result["message_id"]

    async def edit(self, *, chat_id, message_id, rich_message):
        result = await asyncio.to_thread(
            self._transport, "editMessageText", {
                "chat_id": chat_id, "message_id": message_id,
                "rich_message": rich_message,
            }
        )
        # For chat-id edits Telegram returns a Message; no inline edit is used.
        if not isinstance(result, dict) or result.get("message_id") != message_id:
            raise RichDeliveryHold("TELEGRAM_EDIT_RECEIPT_UNVERIFIED")
        return True
