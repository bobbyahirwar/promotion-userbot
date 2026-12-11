import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import is_admin
from core.accounts import account_manager
from core.autoreply import (
    get_settings,
    pyrogram_html,
    set_enabled,
    set_reply_message,
)

_log = logging.getLogger(__name__)
_CALLBACK_PREFIX = "autoreply"
_PENDING_KEY = "autoreply_pending_account_id"


def _button(text: str, action: str, account_id: int | None = None):
    callback_data = (
        f"{_CALLBACK_PREFIX}:{action}:{account_id}"
        if account_id is not None
        else f"{_CALLBACK_PREFIX}:{action}"
    )
    return InlineKeyboardButton(text, callback_data=callback_data)


async def _account_picker_content() -> tuple[str, InlineKeyboardMarkup]:
    records = await account_manager.list_accounts()
    if not records:
        return (
            "💬 AutoReply Manager\n\nNo Telegram accounts are configured.",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Main Menu", callback_data="acct:home")]
            ]),
        )

    rows = []
    lines = ["💬 AutoReply Manager", "", "Select an account:"]
    for record in records:
        account_id = int(record["account_id"])
        settings = await get_settings(account_id)
        client = account_manager.clients.get(account_id)
        connection = "Connected" if client and client.is_connected else "Disconnected"
        status = "ON" if settings.get("enabled") is True else "OFF"
        name = record.get("name") or record.get("first_name") or str(account_id)
        lines.append(
            f"• {name} ({account_id}) — {connection}; AutoReply {status}"
        )
        rows.append([_button(
            f"{'✅' if client and client.is_connected else '⚠️'} {name} — {status}",
            "select",
            account_id,
        )])
    rows.append([InlineKeyboardButton("⬅️ Main Menu", callback_data="acct:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _dashboard_content(account_id: int, name: str):
    settings = await get_settings(account_id)
    enabled = settings.get("enabled") is True
    reply_text = settings.get("reply_text")
    if isinstance(reply_text, str) and reply_text:
        preview = " ".join(reply_text.split())
        if len(preview) > 240:
            preview = preview[:239] + "…"
    else:
        preview = "No reply message configured."

    status = "ON" if enabled else "OFF"
    text = (
        f"💬 AutoReply — {name} ({account_id})\n"
        f"Status: {status}\n\n"
        f"Current reply message:\n{preview}"
    )
    rows = [
        [_button("✏️ Set Reply Message", "set", account_id)],
        [_button("👁 View Current Reply Message", "view", account_id)],
        [
            _button("✅ Enable AutoReply", "enable", account_id),
            _button("⏸ Disable AutoReply", "disable", account_id),
        ],
        [_button("⬅️ Back", "manager")],
    ]
    return text, InlineKeyboardMarkup(rows)


async def cmd_autoreply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        return
    context.user_data.pop(_PENDING_KEY, None)
    text, keyboard = await _account_picker_content()
    await update.effective_message.reply_text(text, reply_markup=keyboard)


async def _receive_reply_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        return
    account_id = context.user_data.get(_PENDING_KEY)
    if account_id is None:
        return

    message = update.effective_message
    if not message or not message.text:
        return
    if message.chat.type != "private":
        await message.reply_text("Please send the AutoReply message in a private chat.")
        return
    if not message.text.strip():
        await message.reply_text("The reply message cannot be empty. Send the message again.")
        return

    try:
        account_id = int(account_id)
        records = await account_manager.list_accounts()
        record = next(
            (item for item in records if int(item["account_id"]) == account_id),
            None,
        )
        if not record:
            context.user_data.pop(_PENDING_KEY, None)
            await message.reply_text("This account is no longer available.")
            return
        await set_reply_message(
            account_id,
            message.text,
            pyrogram_html(message.text_html),
        )
    except Exception:
        _log.exception("Could not save AutoReply message for account %s.", account_id)
        await message.reply_text("Could not save the AutoReply message. Please try again.")
        return

    context.user_data.pop(_PENDING_KEY, None)
    name = record.get("name") or str(account_id)
    text, keyboard = await _dashboard_content(account_id, name)
    await message.reply_text(f"✅ Reply message saved.\n\n{text}", reply_markup=keyboard)


async def callback_autoreply(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query:
        return
    if not update.effective_user or not is_admin(update.effective_user.id):
        await query.answer("Only the bot owner can manage AutoReply.", show_alert=True)
        return

    parts = (query.data or "").split(":")
    if len(parts) < 2 or parts[0] != _CALLBACK_PREFIX:
        await query.answer("Invalid AutoReply action.", show_alert=True)
        return
    action = parts[1]

    if action == "manager" and len(parts) == 2:
        context.user_data.pop(_PENDING_KEY, None)
        text, keyboard = await _account_picker_content()
        await query.answer()
        await query.edit_message_text(text, reply_markup=keyboard)
        return
    if action != "select" and len(parts) != 3:
        await query.answer("Invalid AutoReply account action.", show_alert=True)
        return
    if action == "select" and len(parts) != 3:
        await query.answer("Invalid account selection.", show_alert=True)
        return
    try:
        account_id = int(parts[2])
    except (ValueError, IndexError):
        await query.answer("Invalid account identifier.", show_alert=True)
        return

    try:
        records = await account_manager.list_accounts()
        record = next(
            (item for item in records if int(item["account_id"]) == account_id),
            None,
        )
        if not record:
            await query.answer("This account is no longer available.", show_alert=True)
            text, keyboard = await _account_picker_content()
            await query.edit_message_text(text, reply_markup=keyboard)
            return

        name = record.get("name") or str(account_id)
        if action == "select":
            context.user_data.pop(_PENDING_KEY, None)
        elif action == "set":
            context.user_data[_PENDING_KEY] = account_id
            await query.answer("Send the reply message in this chat.")
            await query.edit_message_text(
                f"Send the automatic reply message for {name} ({account_id}).\n"
                "You can send formatted text. Use Back to cancel.",
                reply_markup=InlineKeyboardMarkup([
                    [_button("⬅️ Back", "select", account_id)]
                ]),
            )
            return
        elif action == "view":
            settings = await get_settings(account_id)
            reply_text = settings.get("reply_text")
            if not isinstance(reply_text, str) or not reply_text:
                reply_text = "No reply message configured."
            await query.answer()
            await query.edit_message_text(
                reply_text,
                reply_markup=InlineKeyboardMarkup([
                    [_button("⬅️ Back", "select", account_id)]
                ]),
            )
            return
        elif action in {"enable", "disable"}:
            await set_enabled(account_id, action == "enable")
            await query.answer(
                f"AutoReply {'enabled' if action == 'enable' else 'disabled'}."
            )
        else:
            await query.answer("Unknown AutoReply action.", show_alert=True)
            return

        text, keyboard = await _dashboard_content(account_id, name)
        if action == "select":
            await query.answer()
        await query.edit_message_text(text, reply_markup=keyboard)
    except Exception:
        _log.exception("AutoReply callback failed for account %s.", account_id)
        await query.answer("AutoReply action failed. Please try again.", show_alert=True)


def register(app) -> None:
    app.add_handler(CommandHandler("autoreply", cmd_autoreply))
    app.add_handler(CallbackQueryHandler(callback_autoreply, pattern=r"^autoreply:"))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, _receive_reply_message),
        group=2,
    )
