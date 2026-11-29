import logging
import re
from datetime import datetime, timezone

from pyrogram.enums import ChatType
from pyrogram.errors import FloodWait
from pyrogram.handlers import MessageHandler

from database import get_db

log = logging.getLogger(__name__)

_SETTINGS_KEY = "autoreply"
_HANDLER_GROUP = 1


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
    try:
        if not message.chat or message.chat.type != ChatType.PRIVATE:
            return
        if message.outgoing or message.service:
            return

        log.info("AutoReply received an incoming private DM for account %s.", account_id)
        sender = message.from_user
        if not sender or sender.is_bot or int(sender.id) == int(account_id):
            return

        settings = await get_settings(account_id)
        enabled = settings.get("enabled") is True
        reply_text = settings.get("reply_text")
        has_reply = isinstance(reply_text, str) and bool(reply_text)
        log.info(
            "AutoReply configuration for account %s: enabled=%s, reply_message_found=%s.",
            account_id,
            enabled,
            has_reply,
        )
        if not enabled:
            return

        if not has_reply:
            return

        reply_html = settings.get("reply_html")
        if isinstance(reply_html, str):
            await client.send_message(
                chat_id=message.chat.id,
                text=reply_html,
                parse_mode="html",
            )
        else:
            await client.send_message(
                chat_id=message.chat.id,
                text=reply_text,
                parse_mode=None,
            )
        log.info("AutoReply successfully sent a reply for account %s.", account_id)
    except FloodWait as exc:
        log.warning(
            "AutoReply for account %s was rate-limited by Telegram for %s seconds; "
            "the rejected reply will not be retried.",
            account_id,
            exc.value,
        )
    except Exception:
        log.exception("AutoReply failed for account %s.", account_id)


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
