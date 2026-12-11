import asyncio
import base64
import logging
import re
import time
import uuid
from urllib.parse import urlsplit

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

_log = logging.getLogger(__name__)
_CALLBACK_PREFIX = "autojoin"
_LINK_PATTERN = re.compile(
    r"(?:(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)(?:/[^\s]*)?)",
    re.IGNORECASE,
)
_USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_]{5,32}\Z")
_INVITE_PATTERN = re.compile(r"[A-Za-z0-9_-]+\Z")
_operations: dict[str, dict] = {}
_active_by_owner: dict[int, str] = {}


def _button(text: str, action: str, operation: dict, account_id: int = 0):
    return InlineKeyboardButton(
        text,
        callback_data=f"{_CALLBACK_PREFIX}:{action}:{operation['id']}:{account_id}",
    )


def _cancel_keyboard(operation: dict) -> InlineKeyboardMarkup:
    account_id = operation.get("account_id") or 0
    return InlineKeyboardMarkup([[
        _button("Cancel AutoJoin", "cancel", operation, account_id)
    ]])


def _parse_links(text: str) -> tuple[list[dict], int]:
    links: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for match in _LINK_PATTERN.finditer(text):
        raw_link = match.group(0).rstrip(".,;:!?)]}")
        candidate = raw_link if "://" in raw_link else f"https://{raw_link}"
        parsed = urlsplit(candidate)
        hostname = (parsed.hostname or "").lower()
        if hostname.startswith("www."):
            hostname = hostname[4:]
        path_parts = [part for part in parsed.path.split("/") if part]
        kind = "invalid"
        target = ""
        key_value = raw_link

        if hostname in {"t.me", "telegram.me"} and len(raw_link) <= 2048:
            if len(path_parts) == 1 and path_parts[0].startswith("+"):
                invite_hash = path_parts[0][1:]
                if invite_hash and _INVITE_PATTERN.fullmatch(invite_hash):
                    kind = "invite"
                    target = f"https://t.me/+{invite_hash}"
                    key_value = invite_hash
            elif (
                len(path_parts) == 2
                and path_parts[0].lower() == "joinchat"
                and _INVITE_PATTERN.fullmatch(path_parts[1])
            ):
                kind = "invite"
                target = f"https://t.me/joinchat/{path_parts[1]}"
                key_value = path_parts[1]
            else:
                username_parts = path_parts
                if (
                    len(path_parts) in {2, 3}
                    and path_parts[0].lower() == "s"
                    and (len(path_parts) == 2 or path_parts[2].isdigit())
                ):
                    username_parts = path_parts[1:]
                    if len(username_parts) == 2:
                        username_parts = username_parts[:1]
                elif len(path_parts) == 2 and path_parts[1].isdigit():
                    username_parts = path_parts[:1]
                if (
                    len(username_parts) == 1
                    and _USERNAME_PATTERN.fullmatch(username_parts[0])
                ):
                    kind = "public"
                    target = username_parts[0]
                    key_value = target.lower()

        dedupe_key = (kind, key_value if kind == "invite" else key_value.lower())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        display_link = raw_link if len(raw_link) <= 500 else raw_link[:497] + "..."
        links.append({"link": display_link, "kind": kind, "target": target})

    return links, sum(link["kind"] != "invalid" for link in links)


def _identity(record: dict) -> str:
    name = record.get("name") or record.get("first_name") or str(record["account_id"])
    username = record.get("username")
    return f"{name} (@{username})" if username else str(name)


async def _connected_accounts() -> list[tuple[dict, object]]:
    records = await account_manager.list_accounts()
    return [
        (record, account_manager.clients[int(record["account_id"])])
        for record in records
        if (
            int(record["account_id"]) in account_manager.clients
            and account_manager.clients[int(record["account_id"])].is_connected
        )
    ]


async def _show_account_picker(message, operation: dict) -> None:
    accounts = await _connected_accounts()
    if not accounts:
        _cleanup(operation)
        await message.reply_text("No connected Telegram accounts are available for AutoJoin.")
        return

    rows = []
    for record, _client in accounts:
        account_id = int(record["account_id"])
        operation["available_account_ids"].add(account_id)
        identity = _identity(record)
        rows.append([_button(
            identity[:64],
            "select",
            operation,
            account_id,
        )])
    rows.append([_button("Cancel", "cancel", operation)])
    operation["phase"] = "selecting_account"
    await message.reply_text(
        "AutoJoin\n\nSelect the Telegram account to use. You must select an account "
        "before sending links.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def cmd_autojoin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        return
    message = update.effective_message
    if not message or message.chat.type != "private":
        if message:
            await message.reply_text("Use /autojoin in a private chat with the control bot.")
        return

    owner_id = int(update.effective_user.id)
    existing_id = _active_by_owner.get(owner_id)
    existing = _operations.get(existing_id) if existing_id else None
    if existing:
        await message.reply_text(
            "An AutoJoin operation is already active. Cancel it before starting another.",
            reply_markup=_cancel_keyboard(existing),
        )
        return

    operation = {
        "id": base64.urlsafe_b64encode(uuid.uuid4().bytes).decode("ascii").rstrip("="),
        "owner_id": owner_id,
        "chat_id": message.chat_id,
        "phase": "selecting_account",
        "available_account_ids": set(),
        "account_id": None,
        "account_name": "Not selected",
        "client": None,
        "links": [],
        "valid_links": 0,
        "outcomes": [],
        "counts": {
            "joined": 0,
            "already": 0,
            "expired": 0,
            "invalid": 0,
            "approval": 0,
            "failed": 0,
            "not_processed": 0,
        },
        "cancel_requested": False,
        "stop_reason": None,
        "progress_message": None,
        "prompt_message": None,
        "task": None,
        "last_progress": 0.0,
        "last_progress_count": 0,
    }
    _operations[operation["id"]] = operation
    _active_by_owner[owner_id] = operation["id"]
    try:
        await _show_account_picker(message, operation)
    except Exception:
        _cleanup(operation)
        _log.exception("Could not start AutoJoin account selection.")
        await message.reply_text("Could not load connected accounts for AutoJoin.")


def _get_operation(query, operation_id: str, user_id: int) -> dict | None:
    operation = _operations.get(operation_id)
    if (
        operation is None
        or operation["owner_id"] != user_id
        or operation["chat_id"] != query.message.chat_id
    ):
        return None
    return operation


async def _account_record(account_id: int) -> dict | None:
    return next(
        (
            record
            for record in await account_manager.list_accounts()
            if int(record["account_id"]) == account_id
        ),
        None,
    )


async def _select_account(query, operation: dict, account_id: int) -> None:
    if operation["phase"] != "selecting_account":
        await query.answer("This account selection is no longer active.", show_alert=True)
        return
    if account_id not in operation["available_account_ids"]:
        await query.answer("This account was not offered for this operation.", show_alert=True)
        return

    record = await _account_record(account_id)
    client = account_manager.clients.get(account_id)
    if not record or not client or not client.is_connected:
        await query.answer("This account is no longer connected.", show_alert=True)
        await query.edit_message_text(
            "The selected account is no longer connected. Start /autojoin again "
            "after reconnecting it."
        )
        _cleanup(operation)
        return

    operation["account_id"] = account_id
    operation["account_name"] = _identity(record)
    operation["client"] = client
    operation["phase"] = "waiting_links"
    await query.answer()
    await query.edit_message_text(
        f"Selected account: {operation['account_name']} (Account {account_id}).\n\n"
        "Send one or more Telegram group/channel links, one per line. Public links "
        "and private invite links are supported.",
        reply_markup=_cancel_keyboard(operation),
    )
    operation["prompt_message"] = query.message


def _cleanup(operation: dict) -> None:
    _operations.pop(operation["id"], None)
    if _active_by_owner.get(operation["owner_id"]) == operation["id"]:
        _active_by_owner.pop(operation["owner_id"], None)


def _record_outcome(operation: dict, link: dict, outcome: str, reason: str = "") -> None:
    operation["counts"][outcome] += 1
    operation["outcomes"].append({
        "link": link["link"],
        "outcome": outcome,
        "reason": reason,
    })


def _exception_name(exc: Exception) -> str:
    return type(exc).__name__


def _classify_error(exc: Exception) -> tuple[str, str, bool]:
    name = _exception_name(exc)
    reason = str(exc).strip() or name
    if len(reason) > 400:
        reason = reason[:397] + "..."
    if name in {"FloodWait", "Flood"}:
        seconds = getattr(exc, "value", None)
        if seconds is None:
            seconds = getattr(exc, "x", None)
        wait_note = f" ({seconds}s)" if seconds is not None else ""
        return "failed", f"Telegram FloodWait{wait_note}; stopped to respect the cooldown.", True
    if name == "UserAlreadyParticipant":
        return "already", reason, False
    if name == "InviteRequestSent":
        return "approval", "Join request submitted; approval is pending.", False
    if name in {"PeerFlood", "UserRestricted", "ChannelsTooMuch", "UserChannelsTooMuch"}:
        return (
            "failed",
            f"{reason}; stopped to respect Telegram's account restrictions.",
            True,
        )
    if name in {"InviteHashExpired", "InviteHashRevoked"}:
        return "expired", reason or "Invite expired or revoked.", False
    if name in {
        "InviteHashInvalid", "UsernameInvalid", "UsernameNotOccupied",
        "ChannelInvalid", "ChatIdInvalid", "PeerIdInvalid", "ChannelPrivate",
        "UserBannedInChannel", "UserKicked",
    }:
        return "invalid", reason or "Invalid or inaccessible link.", False
    return "failed", reason, False


def _progress_text(operation: dict) -> str:
    counts = operation["counts"]
    total = len(operation["links"])
    processed = len(operation["outcomes"]) - counts["not_processed"]
    remaining = max(0, total - len(operation["outcomes"]))
    return (
        "AutoJoin Progress\n\n"
        f"Selected Account: {operation['account_name']} ({operation['account_id']})\n"
        f"Total Links: {total}\n"
        f"Valid Links: {operation['valid_links']}\n"
        f"Processed: {processed}\n"
        f"Successfully Joined: {counts['joined']}\n"
        f"Already Joined: {counts['already']}\n"
        f"Expired Links: {counts['expired']}\n"
        f"Invalid Links: {counts['invalid']}\n"
        f"Approval Required: {counts['approval']}\n"
        f"Failed: {counts['failed']}\n"
        f"Not Processed: {counts['not_processed']}\n"
        f"Remaining: {remaining}"
    )


async def _update_progress(operation: dict, force: bool = False) -> None:
    now = time.monotonic()
    processed = len(operation["outcomes"])
    if not force and processed - operation["last_progress_count"] < 5 and now - operation["last_progress"] < 3:
        return
    try:
        await operation["progress_message"].edit_text(
            _progress_text(operation),
            reply_markup=_cancel_keyboard(operation),
        )
        operation["last_progress"] = now
        operation["last_progress_count"] = processed
    except Exception:
        _log.exception("Could not update AutoJoin progress for operation %s.", operation["id"])


def _mark_remaining(operation: dict, reason: str) -> None:
    processed = len(operation["outcomes"])
    for link in operation["links"][processed:]:
        operation["counts"]["not_processed"] += 1
        operation["outcomes"].append({
            "link": link["link"],
            "outcome": "not_processed",
            "reason": reason,
        })


def _report_lines(operation: dict) -> list[str]:
    counts = operation["counts"]
    status = "AUTOJOIN CANCELLED" if operation["cancel_requested"] else (
        "AUTOJOIN STOPPED" if operation["stop_reason"] else "AUTOJOIN COMPLETED"
    )
    lines = [
        status,
        "",
        f"Selected Account: {operation['account_name']} ({operation['account_id'] or '—'})",
        f"Total Links: {len(operation['links'])}",
        f"Valid Links: {operation['valid_links']}",
        "",
        f"Successfully Joined: {counts['joined']}",
        f"Already Joined: {counts['already']}",
        f"Expired Links: {counts['expired']}",
        f"Invalid Links: {counts['invalid']}",
        f"Approval Required: {counts['approval']}",
        f"Failed: {counts['failed']}",
        f"Not Processed: {counts['not_processed']}",
    ]
    if operation["stop_reason"]:
        lines.extend(["", f"Stopped: {operation['stop_reason']}"])
    details = [
        outcome for outcome in operation["outcomes"]
        if outcome["outcome"] not in {"joined", "already"}
    ]
    if details:
        lines.extend(["", "Details:"])
        for outcome in details:
            reason = outcome["reason"] or outcome["outcome"].replace("_", " ")
            lines.append(f"- {outcome['link']} — {reason}")
    return lines


def _report_chunks(lines: list[str], limit: int = 3500) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]


async def _send_final_report(operation: dict, bot) -> None:
    chunks = _report_chunks(_report_lines(operation))
    progress_message = operation.get("progress_message")
    if progress_message is not None:
        try:
            await progress_message.edit_text(chunks[0], reply_markup=None)
        except Exception:
            _log.exception("Could not publish AutoJoin report for operation %s.", operation["id"])
            try:
                await bot.send_message(chat_id=operation["chat_id"], text=chunks[0])
            except Exception:
                _log.exception("Could not send AutoJoin report for operation %s.", operation["id"])
    elif operation.get("prompt_message") is not None:
        try:
            await operation["prompt_message"].edit_text(chunks[0], reply_markup=None)
        except Exception:
            _log.exception("Could not publish AutoJoin cancellation for operation %s.", operation["id"])
    else:
        try:
            await bot.send_message(chat_id=operation["chat_id"], text=chunks[0])
        except Exception:
            _log.exception("Could not send AutoJoin report for operation %s.", operation["id"])
    for chunk in chunks[1:]:
        try:
            await bot.send_message(chat_id=operation["chat_id"], text=chunk)
        except Exception:
            _log.exception("Could not send AutoJoin report continuation for operation %s.", operation["id"])


async def _run_operation(operation: dict, bot) -> None:
    operation["phase"] = "processing"
    try:
        for link in operation["links"]:
            if operation["cancel_requested"]:
                break

            client = operation["client"]
            if (
                not client
                or account_manager.clients.get(operation["account_id"]) is not client
                or not client.is_connected
            ):
                operation["stop_reason"] = "Selected account disconnected; remaining links were not attempted."
                break

            if link["kind"] == "invalid":
                _record_outcome(operation, link, "invalid", "Invalid Telegram link format.")
                await _update_progress(operation)
                continue

            try:
                await client.join_chat(link["target"])
            except Exception as exc:
                outcome, reason, stop = _classify_error(exc)
                _record_outcome(operation, link, outcome, reason)
                if outcome == "failed":
                    _log.warning(
                        "AutoJoin failed for account %s and link %s (%s: %s).",
                        operation["account_id"], link["link"], type(exc).__name__, exc,
                    )
                if stop:
                    operation["stop_reason"] = reason
                    await _update_progress(operation, force=True)
                    break
            else:
                _record_outcome(operation, link, "joined")

            await _update_progress(operation)
            await asyncio.sleep(1)

        if operation["cancel_requested"]:
            _mark_remaining(operation, "Cancelled before this link was attempted.")
        elif operation["stop_reason"]:
            _mark_remaining(operation, operation["stop_reason"])
        await _update_progress(operation, force=True)
        await _send_final_report(operation, bot)
    except Exception:
        _log.exception("AutoJoin operation %s failed unexpectedly.", operation["id"])
        operation["stop_reason"] = "An unexpected internal error stopped processing."
        _mark_remaining(operation, operation["stop_reason"])
        await _send_final_report(operation, bot)
    finally:
        operation["phase"] = "finished"
        _cleanup(operation)


async def _receive_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        return
    message = update.effective_message
    if not message or not message.text:
        return
    operation_id = _active_by_owner.get(int(update.effective_user.id))
    operation = _operations.get(operation_id) if operation_id else None
    if not operation:
        return
    if message.chat.type != "private" or message.chat_id != operation["chat_id"]:
        return
    if operation["phase"] == "selecting_account":
        await message.reply_text("Select a Telegram account before sending links.")
        return
    if operation["phase"] != "waiting_links":
        return

    links, valid_count = _parse_links(message.text)
    if not links:
        await message.reply_text("No Telegram links found. Send one or more links, one per line.")
        return

    operation["links"] = links
    operation["valid_links"] = valid_count
    operation["phase"] = "processing"
    if operation.get("prompt_message") is not None:
        try:
            await operation["prompt_message"].edit_reply_markup(reply_markup=None)
        except Exception:
            _log.exception("Could not remove AutoJoin prompt buttons for operation %s.", operation["id"])

    operation["progress_message"] = await message.reply_text(
        _progress_text(operation),
        reply_markup=_cancel_keyboard(operation),
    )
    operation["last_progress"] = time.monotonic()
    operation["task"] = asyncio.create_task(_run_operation(operation, context.bot))


async def callback_autojoin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not update.effective_user or not is_admin(update.effective_user.id):
        await query.answer("Only the bot owner can use AutoJoin.", show_alert=True)
        return

    parts = (query.data or "").split(":")
    if len(parts) != 4 or parts[0] != _CALLBACK_PREFIX:
        await query.answer("Invalid AutoJoin action.", show_alert=True)
        return
    _, action, operation_id, account_text = parts
    try:
        account_id = int(account_text)
    except ValueError:
        await query.answer("Invalid account identifier.", show_alert=True)
        return
    operation = _get_operation(query, operation_id, update.effective_user.id)
    if not operation:
        await query.answer("This AutoJoin operation is no longer active.", show_alert=True)
        return

    if action == "select":
        await _select_account(query, operation, account_id)
        return
    if action != "cancel":
        await query.answer("Unknown AutoJoin action.", show_alert=True)
        return
    expected_account_id = operation.get("account_id") or 0
    if account_id != expected_account_id:
        await query.answer("This cancellation button is no longer valid.", show_alert=True)
        return

    await query.answer("AutoJoin cancellation requested.")
    operation["cancel_requested"] = True
    if operation["phase"] in {"selecting_account", "waiting_links"}:
        operation["phase"] = "finished"
        await _send_final_report(operation, context.bot)
        _cleanup(operation)


def register(app) -> None:
    app.add_handler(CommandHandler("autojoin", cmd_autojoin))
    app.add_handler(CallbackQueryHandler(callback_autojoin, pattern=r"^autojoin:"))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, _receive_links),
        group=3,
    )
