import asyncio
import logging
import re
from datetime import datetime, timezone

from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import FloodWait
from pyrogram.handlers import MessageHandler

from database import get_db

log = logging.getLogger(__name__)

_SETTINGS_KEY = "autoreply"
_REPLIED_KEY_PREFIX = "autoreply_replied:"
_HANDLER_GROUP = 1
_account_locks: dict[int, asyncio.Lock] = {}


def pyrogram_html(text: str) -> str:
    """Translate Bot API HTML forms that Pyrogram's HTML parser does not accept."""
    text = re.sub(r'<span class="tg-spoiler">', "<spoiler>", text)
    text = text.replace("</span>", "</spoiler>")
    text = re.sub(
        r'<tg-emoji emoji-id="(\d+)">',
        r'<emoji id="\1">',
        text,
    )
    text = text.replace("</tg-emoji>", "</emoji>")
    text = re.sub(r"<blockquote expandable>", "<blockquote>", text)
    text = re.sub(
        r'<pre><code class="([^"]*)">',
        r'<pre language="\1">',
        text,
    ).replace("</code></pre>", "</pre>")
    text = re.sub(r"<tg-time\b[^>]*>", "", text).replace("</tg-time>", "")
    return text


async def get_settings(account_id: int) -> dict:
    return await get_db(int(account_id)).state.find_one({"key": _SETTINGS_KEY}) or {}


async def set_enabled(account_id: int, enabled: bool) -> None:
    await get_db(int(account_id)).state.update_one(
        {"key": _SETTINGS_KEY},
        {"$set": {"enabled": bool(enabled), "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )


async def set_reply_message(account_id: int, text: str, html: str) -> None:
    await get_db(int(account_id)).state.update_one(
        {"key": _SETTINGS_KEY},
        {
            "$set": {
                "reply_text": text,
                "reply_html": html,
                "updated_at": datetime.now(timezone.utc),
            },
            "$setOnInsert": {"enabled": False},
        },
        upsert=True,
    )


async def on_private_message(client, message, account_id: int) -> None:
    stage = "incoming message processing"
    try:
        if not message.chat or message.chat.type != ChatType.PRIVATE:
            return
        if message.outgoing or message.service:
            return

        log.info("Incoming private DM received for account %s.", account_id)
        log.info("AutoReply identified receiving account ID %s.", account_id)
        sender = message.from_user
        if not sender or sender.is_bot or int(sender.id) == int(account_id):
            return

        account_id = int(account_id)
        lock = _account_locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            stage = "replied sender lookup"
            replied_key = f"{_REPLIED_KEY_PREFIX}{int(sender.id)}"
            state = get_db(account_id).state
            if await state.find_one({"key": replied_key}):
                return

            stage = "settings lookup"
            settings = await get_settings(account_id)
            log.info("AutoReply settings fetched for account %s.", account_id)
            enabled = settings.get("enabled") is True
            log.info(
                "AutoReply is %s for account %s.",
                "enabled" if enabled else "disabled",
                account_id,
            )
            reply_text = settings.get("reply_text")
            has_reply = isinstance(reply_text, str) and bool(reply_text)
            log.info(
                "AutoReply reply message %s for account %s.",
                "found" if has_reply else "missing",
                account_id,
            )
            if not enabled or not has_reply:
                return

            reply_html = settings.get("reply_html")
            stage = "Telegram send"
            if isinstance(reply_html, str):
                await client.send_message(
                    chat_id=message.chat.id,
                    text=reply_html,
                    parse_mode=ParseMode.HTML,
                )
            else:
                await client.send_message(
                    chat_id=message.chat.id,
                    text=reply_text,
                    parse_mode=None,
                )
            log.info("Telegram send succeeded for AutoReply account %s.", account_id)

            stage = "replied sender persistence"
            await state.update_one(
                {"key": replied_key},
                {
                    "$setOnInsert": {
                        "key": replied_key,
                        "sender_id": int(sender.id),
                        "replied_at": datetime.now(timezone.utc),
                    }
                },
                upsert=True,
            )
    except FloodWait as exc:
        log.warning(
            "Telegram send failed for AutoReply account %s: rate-limited for %s "
            "seconds; the rejected reply will not be retried.",
            account_id,
            exc.value,
        )
    except Exception:
        if stage == "Telegram send":
            log.exception("Telegram send failed for AutoReply account %s.", account_id)
        else:
            log.exception(
                "AutoReply failed for account %s during %s.", account_id, stage
            )


def register_client_handler(client, account_id: int) -> None:
    """Register one account-bound listener on a connected Pyrogram client."""
    registered_account_id = getattr(client, "_autoreply_account_id", None)
    if registered_account_id is not None:
        if int(registered_account_id) != int(account_id):
            raise RuntimeError(
                "AutoReply handler is already bound to a different Telegram account."
            )
        return
    if not callable(getattr(client, "add_handler", None)):
        return

    async def handle_message(_client, message):
        await on_private_message(_client, message, int(account_id))

    client.add_handler(MessageHandler(handle_message), group=_HANDLER_GROUP)
    client._autoreply_account_id = int(account_id)
    log.info("Registered AutoReply handler for account %s.", account_id)
