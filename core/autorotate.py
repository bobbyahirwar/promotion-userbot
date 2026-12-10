import asyncio
import html
import io
import logging
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from pyrogram.errors import (
    ChannelInvalid,
    ChannelPrivate,
    ChatAdminRequired,
    ChatForbidden,
    ChatIdInvalid,
    ChatWriteForbidden,
    FloodWait,
    PeerIdInvalid,
    SlowmodeWait,
    UserBannedInChannel,
)

from config import OWNER_ID
from core import promotion
from core.promotion import _log_event
from database import get_db
from core.account_context import current_account_id

log = logging.getLogger(__name__)

MIN_GROUP_INTERVAL_SECONDS = 5
MIN_CUSTOM_INTERVAL_SECONDS = 10
MAX_INTERVAL_SECONDS = 86400
INTERVAL_PRESETS = {
    "5": 5,
    "10": 10,
    "20": 20,
    "30": 30,
    "1m": 60,
    "2m": 120,
    "5m": 300,
}
INTERVAL_PRESET_LABELS = {
    5: "5 seconds",
    10: "10 seconds",
    20: "20 seconds",
    30: "30 seconds",
    60: "1 minute",
    120: "2 minutes",
    300: "5 minutes",
}

_jobs: dict[str, asyncio.Task] = {}
_recovery_jobs: dict[str, asyncio.Task] = {}
_group_send_locks: dict[int, asyncio.Lock] = {}
_media_cache: dict[tuple[int, str], bytes] = {}
_PERMANENT_GROUP_ERRORS = (
    ChannelInvalid,
    ChannelPrivate,
    ChatAdminRequired,
    ChatForbidden,
    ChatIdInvalid,
    ChatWriteForbidden,
    PeerIdInvalid,
    UserBannedInChannel,
)


def parse_config_id(value: str) -> ObjectId:
    if not ObjectId.is_valid(value):
        raise ValueError("Invalid configuration ID.")
    return ObjectId(value)


def next_message_index(message_ids: list, current_index: int, last_message_id=None) -> int:
    if not message_ids:
        raise ValueError("At least one saved message must be selected.")
    index = current_index % len(message_ids)
    if len(message_ids) > 1 and message_ids[index] == last_message_id:
        index = (index + 1) % len(message_ids)
    return index


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _to_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _resolve_account_id(account_id: int | None = None) -> int:
    if account_id is not None:
        return int(account_id)
    return _current_account_id()


def _config_key(config_id, account_id: int | None = None) -> str:
    return f"{_resolve_account_id(account_id)}:{config_id}"


def _current_account_id() -> int:
    account_id = current_account_id()
    if account_id is None:
        from core.accounts import account_manager

        account_id = account_manager.selected_account_id
    if account_id is None:
        raise RuntimeError("Select a Telegram account before managing AutoRotate.")
    return int(account_id)


def _group_send_lock(account_id: int) -> asyncio.Lock:
    return _group_send_locks.setdefault(int(account_id), asyncio.Lock())


def _collection(account_id: int | None = None):
    return get_db(_resolve_account_id(account_id)).autorotate_configs


def interval_validation_error(seconds: int) -> str | None:
    if seconds == MIN_GROUP_INTERVAL_SECONDS or MIN_CUSTOM_INTERVAL_SECONDS <= seconds <= MAX_INTERVAL_SECONDS:
        return None
    if seconds < MIN_CUSTOM_INTERVAL_SECONDS:
        return "Intervals below 10 seconds are unavailable; choose the 5-second preset or use at least 10 seconds."
    return f"Intervals cannot exceed {MAX_INTERVAL_SECONDS} seconds."


async def create_config(name: str, account_id: int | None = None) -> dict:
    now = _now()
    doc = {
        "name": name or f"Rotation {now.strftime('%Y-%m-%d %H:%M')}",
        "group_ids": [],
        "message_ids": [],
        "interval_seconds": 10,
        "next_message_index": 0,
        "last_message_id": None,
        "status": "stopped",
        "test_mode": False,
        "created_at": now,
        "updated_at": now,
    }
    result = await _collection(account_id).insert_one(doc)
    doc["_id"] = result.inserted_id
    return doc


async def get_config(
    config_id: str, account_id: int | None = None
) -> dict | None:
    return await _collection(account_id).find_one({"_id": parse_config_id(config_id)})


async def edit_config(
    config_id: str,
    updates: dict,
    reset_rotation: bool = False,
    account_id: int | None = None,
) -> bool:
    object_id = parse_config_id(config_id)
    collection = _collection(account_id)
    now = _now()
    fields = {**updates, "updated_at": now}
    if "interval_seconds" in updates:
        fields["next_run_at"] = now
    update = {"$set": fields}
    config = await collection.find_one(
        {"_id": object_id, "status": {"$ne": "running"}},
        {
            "pending_message_id": 1,
            "pending_group_ids": 1,
            "pending_completed_group_ids": 1,
            "pending_group_retry_after": 1,
            "last_message_id": 1,
        },
    )
    if not config:
        return False
    if reset_rotation:
        fields.update({
            "next_message_index": 0,
            "last_message_id": (
                config.get("pending_message_id") or config.get("last_message_id")
            ),
            "pending_completed_group_ids": [],
        })
        update["$unset"] = {
            "pending_message_id": "",
            "pending_group_ids": "",
            "pending_message_index": "",
            "pending_group_retry_after": "",
        }
    elif "group_ids" in updates and config.get("pending_message_id") is not None:
        next_group_ids = updates["group_ids"]
        fields["pending_group_ids"] = next_group_ids
        fields["pending_completed_group_ids"] = [
            chat_id
            for chat_id in config.get("pending_completed_group_ids", [])
            if chat_id in next_group_ids
        ]
        fields["pending_group_retry_after"] = {
            str(chat_id): retry_after
            for chat_id, retry_after in config.get("pending_group_retry_after", {}).items()
            if int(chat_id) in next_group_ids
        }
    result = await collection.update_one(
        {"_id": object_id, "status": {"$ne": "running"}},
        update,
    )
    return result.matched_count > 0


async def _write_log(
    config: dict, action: str, account_id: int | None = None, **fields
) -> None:
    db = get_db(_resolve_account_id(account_id))
    await _log_event(db, {
        "type": "autorotate",
        "config_id": str(config["_id"]),
        "config_name": config.get("name", ""),
        "action": action,
        **fields,
    })


async def _load_selected_messages(
    config: dict, account_id: int | None = None
) -> list[dict]:
    message_ids = config.get("message_ids", [])
    if not message_ids:
        raise ValueError("No saved messages are selected.")
    docs = await get_db(_resolve_account_id(account_id)).messages.find(
        {"_id": {"$in": message_ids}}
    ).to_list(len(message_ids))
    by_id = {doc["_id"]: doc for doc in docs}
    missing = [str(message_id) for message_id in message_ids if message_id not in by_id]
    if missing:
        raise ValueError(f"Selected saved message(s) were deleted: {', '.join(missing)}")
    return [by_id[message_id] for message_id in message_ids]


async def _send_private_test(bot, message: dict) -> None:
    message_type = message.get("type")
    if message_type == "text":
        html = message.get("html")
        await bot.send_message(
            OWNER_ID,
            html or message["text"],
            parse_mode="HTML" if html else None,
        )
    elif message_type in {"photo", "video"}:
        caption_html = message.get("caption_html")
        caption = caption_html or message.get("caption") or None
        parse_mode = "HTML" if caption_html else None
        sender = bot.send_photo if message_type == "photo" else bot.send_video
        await sender(
            OWNER_ID,
            message["file_id"],
            caption=caption,
            parse_mode=parse_mode,
        )
    else:
        raise ValueError(f"Unsupported saved message type: {message_type!r}")


def _decorate_group_message(
    message: dict, symbols: tuple[str, str]
) -> dict:
    decorated = dict(message)
    prefix, suffix = symbols
    message_type = message.get("type")
    if message_type == "text":
        if message.get("html"):
            decorated["html"] = (
                f"{html.escape(prefix)} {message['html']} {html.escape(suffix)}"
            )
        else:
            decorated["text"] = f"{prefix} {message['text']} {suffix}"
    elif message_type in {"photo", "video"}:
        if message.get("caption_html"):
            decorated["caption_html"] = (
                f"{html.escape(prefix)} {message['caption_html']} "
                f"{html.escape(suffix)}"
            )
        elif message.get("caption"):
            decorated["caption"] = f"{prefix} {message['caption']} {suffix}"
    return decorated


async def _download_media(
    bot, file_id: str, account_id: int | None = None
) -> io.BytesIO:
    cache_key = (_resolve_account_id(account_id), file_id)
    data = _media_cache.get(cache_key)
    if data is None:
        telegram_file = await bot.get_file(file_id)
        buffer = io.BytesIO()
        await telegram_file.download_to_memory(buffer)
        data = buffer.getvalue()
        _media_cache[cache_key] = data
        if len(_media_cache) > 5:
            _media_cache.pop(next(iter(_media_cache)))
    result = io.BytesIO(data)
    result.name = "autorotate-media"
    result.seek(0)
    return result


async def _wait_for_group_cooldown(db) -> None:
    now = _now()
    state_docs = await db.state.find(
        {"key": "autorotate_floodwait_until"}
    ).to_list(1)
    state_by_key = {doc["key"]: doc.get("value") for doc in state_docs}
    cooldown_until = _to_datetime(state_by_key.get("autorotate_floodwait_until"))
    if cooldown_until:
        delay = (cooldown_until - now).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay)


async def _persist_floodwait_cooldown(
    wait_seconds: int,
    now: datetime | None = None,
    account_id: int | None = None,
) -> datetime:
    now = now or _now()
    resume_after = now + timedelta(seconds=max(0, int(wait_seconds)))
    await get_db(_resolve_account_id(account_id)).state.update_one(
        {"key": "autorotate_floodwait_until"},
        {"$set": {"value": resume_after, "updated_at": now}},
        upsert=True,
    )
    return resume_after


async def _send_group(
    client, bot, chat_id: int, message: dict, account_id: int | None = None
) -> None:
    account_id = _resolve_account_id(account_id)
    db = get_db(account_id)
    async with _group_send_lock(account_id):
        await _wait_for_group_cooldown(db)
        try:
            message_type = message.get("type")
            if message_type == "text":
                html = message.get("html")
                await client.send_message(
                    chat_id,
                    html or message["text"],
                    parse_mode="html" if html else None,
                )
            elif message_type in {"photo", "video"}:
                media = await _download_media(bot, message["file_id"], account_id)
                caption_html = message.get("caption_html")
                caption = caption_html or message.get("caption") or None
                parse_mode = "html" if caption_html else None
                sender = client.send_photo if message_type == "photo" else client.send_video
                await sender(
                    chat_id,
                    media,
                    caption=caption,
                    parse_mode=parse_mode,
                )
            else:
                raise ValueError(f"Unsupported saved message type: {message_type!r}")
        except FloodWait as exc:
            await _persist_floodwait_cooldown(
                int(exc.value), account_id=account_id
            )
            raise


async def _persist_group_slowmode_retry(
    config_id: ObjectId,
    chat_id: int,
    retry_after: datetime,
    account_id: int | None = None,
) -> bool:
    collection = _collection(account_id)
    config = await collection.find_one({"_id": config_id, "status": "running"})
    if not config:
        return False
    retries = dict(config.get("pending_group_retry_after", {}))
    retries[str(chat_id)] = retry_after
    result = await collection.update_one(
        {"_id": config_id, "status": "running"},
        {"$set": {"pending_group_retry_after": retries, "updated_at": _now()}},
    )
    return bool(result.matched_count)


async def _clear_group_slowmode_retry(
    config_id: ObjectId, chat_id: int, account_id: int | None = None
) -> None:
    collection = _collection(account_id)
    config = await collection.find_one({"_id": config_id})
    if not config:
        return
    retries = dict(config.get("pending_group_retry_after", {}))
    if str(chat_id) not in retries:
        return
    retries.pop(str(chat_id))
    await collection.update_one(
        {"_id": config_id},
        {"$set": {"pending_group_retry_after": retries}},
    )


async def _mark_group_complete(
    config_id: ObjectId, chat_id: int, account_id: int | None = None
) -> None:
    await _collection(account_id).update_one(
        {"_id": config_id},
        {"$addToSet": {"pending_completed_group_ids": chat_id}},
    )


async def _remove_unavailable_group(
    config: dict,
    chat_id: int,
    error: str,
    group_title: str = "",
    account_id: int | None = None,
) -> None:
    collection = _collection(account_id)
    current = await collection.find_one({"_id": config["_id"]})
    if not current:
        return

    group_ids = [item for item in current.get("group_ids", []) if item != chat_id]
    fields = {"group_ids": group_ids, "updated_at": _now()}
    if current.get("pending_group_ids") is not None:
        fields["pending_group_ids"] = [
            item for item in current.get("pending_group_ids", []) if item != chat_id
        ]
        fields["pending_completed_group_ids"] = [
            item for item in current.get("pending_completed_group_ids", []) if item != chat_id
        ]
        fields["pending_group_retry_after"] = {
            key: value
            for key, value in current.get("pending_group_retry_after", {}).items()
            if key != str(chat_id)
        }
    await collection.update_one(
        {"_id": config["_id"]},
        {"$set": fields},
    )
    await _write_log(
        config,
        "group_removed",
        account_id=account_id,
        chat_id=chat_id,
        group_title=group_title,
        reason=error,
    )
    log.warning(
        "Auto-rotation %s removed group %s from its selection: %s",
        config["_id"],
        chat_id,
        error,
    )


async def _pause_after_wait(
    config: dict,
    wait_seconds: int,
    reason: str,
    bot=None,
    account_id: int | None = None,
    client=None,
) -> None:
    now = _now()
    wait_seconds = max(0, int(wait_seconds))
    resume_after = now + timedelta(seconds=wait_seconds)
    fields = {
        "status": "paused",
        "resume_after": resume_after,
        "last_error": f"{reason}: Telegram requires waiting {wait_seconds} seconds.",
        "updated_at": now,
    }
    update = {"$set": fields}
    if reason == "FloodWait":
        fields["auto_resume"] = True
    else:
        update["$unset"] = {"auto_resume": ""}
    collection = _collection(account_id)
    result = await collection.update_one(
        {"_id": config["_id"], "status": "running"},
        update,
    )
    if reason == "FloodWait":
        await _persist_floodwait_cooldown(
            wait_seconds, now, account_id=account_id
        )
    await _write_log(
        config,
        "paused",
        account_id=account_id,
        reason=reason,
        wait_seconds=wait_seconds,
        resume_after=resume_after,
    )
    if reason == "FloodWait" and result.matched_count and bot is not None:
        config.update(fields)
        if _ensure_recovery_job(config, bot, _resolve_account_id(account_id), client):
            log.info(
                "Auto-rotation pause config_id=%s account_id=%s reason=%s "
                "resume_after=%s next_run_at=%s recovery=scheduled",
                config["_id"],
                _resolve_account_id(account_id),
                reason,
                resume_after.isoformat(),
                _to_datetime(config.get("next_run_at")).isoformat()
                if _to_datetime(config.get("next_run_at"))
                else "unset",
            )
    log.warning(
        "Auto-rotation pause config_id=%s account_id=%s reason=%s wait_seconds=%s "
        "resume_after=%s next_run_at=%s",
        config["_id"],
        _resolve_account_id(account_id),
        reason,
        wait_seconds,
        resume_after.isoformat(),
        _to_datetime(config.get("next_run_at")).isoformat()
        if _to_datetime(config.get("next_run_at"))
        else "unset",
    )


async def _pause_for_invalid_config(
    config: dict, error: str, account_id: int | None = None
) -> None:
    await _collection(account_id).update_one(
        {"_id": config["_id"]},
        {"$set": {"status": "paused", "last_error": error, "updated_at": _now()},
         "$unset": {"auto_resume": ""}},
    )
    await _write_log(config, "paused", account_id=account_id, error=error)
    log.error(
        "Auto-rotation pause config_id=%s account_id=%s reason=%s next_run_at=%s",
        config["_id"],
        _resolve_account_id(account_id),
        error,
        _to_datetime(config.get("next_run_at")).isoformat()
        if _to_datetime(config.get("next_run_at"))
        else "unset",
    )


async def _finish_cycle(
    config: dict,
    message: dict,
    selected_index: int,
    account_id: int | None = None,
) -> int:
    next_index = (selected_index + 1) % len(config["message_ids"])
    now = _now()
    interval = int(config["interval_seconds"])
    next_run_at = _to_datetime(config.get("next_run_at")) or now
    next_run_at += timedelta(seconds=interval)
    if next_run_at <= now:
        missed_intervals = int((now - next_run_at).total_seconds() // interval) + 1
        next_run_at += timedelta(seconds=interval * missed_intervals)
    await _collection(account_id).update_one(
        {"_id": config["_id"]},
        {
            "$set": {
                "next_message_index": next_index,
                "last_message_id": message["_id"],
                "next_run_at": next_run_at,
                "updated_at": now,
            },
            "$unset": {
                "pending_message_id": "",
                "pending_group_ids": "",
                "pending_completed_group_ids": "",
                "pending_message_index": "",
                "pending_group_retry_after": "",
            },
        },
    )
    log.info(
        "Auto-rotation cycle complete config_id=%s account_id=%s groups=%s "
        "next_run_at=%s",
        config["_id"],
        _resolve_account_id(account_id),
        len(config.get("pending_group_ids", config.get("group_ids", []))),
        next_run_at.isoformat(),
    )
    return interval


async def _run_private_test(
    config: dict, bot, messages: list[dict], account_id: int | None = None
) -> int:
    account_id = _resolve_account_id(account_id)
    selected_index = next_message_index(
        config["message_ids"],
        int(config.get("next_message_index", 0)),
        config.get("last_message_id"),
    )
    message = messages[selected_index]
    await _send_private_test(bot, message)
    await _write_log(
        config,
        "test_sent",
        account_id=account_id,
        message_id=str(message["_id"]),
        chat_id=OWNER_ID,
    )
    log.info("Auto-rotation %s privately tested message %s", config["_id"], message["_id"])
    return await _finish_cycle(config, message, selected_index, account_id)


async def _run_group_cycle(
    config: dict,
    bot,
    messages: list[dict],
    account_id: int | None = None,
    client=None,
) -> int:
    account_id = _resolve_account_id(account_id)
    if client is None:
        from core.accounts import account_manager

        client = account_manager.get_client(account_id)
    db = get_db(account_id)
    collection = _collection(account_id)
    config_id = config["_id"]
    group_ids = list(config.get("group_ids", []))
    pending_message_id = config.get("pending_message_id")
    pending_groups = config.get("pending_group_ids")

    if pending_message_id is not None and pending_groups is not None:
        message_by_id = {message["_id"]: message for message in messages}
        message = message_by_id.get(pending_message_id)
        if message is None:
            await _pause_for_invalid_config(
                config,
                f"Pending saved message {pending_message_id} was deleted; edit the message selection.",
                account_id,
            )
            return 0
        message_index = int(config.get("pending_message_index", 0))
    else:
        message_index = next_message_index(
            config["message_ids"],
            int(config.get("next_message_index", 0)),
            config.get("last_message_id"),
        )
        message = messages[message_index]
        pending_groups = group_ids
        await collection.update_one(
            {"_id": config_id},
            {"$set": {
                "pending_message_id": message["_id"],
                "pending_message_index": message_index,
                "pending_group_ids": pending_groups,
                "pending_completed_group_ids": [],
                "updated_at": _now(),
            }},
        )

    completed = set(config.get("pending_completed_group_ids", []))
    used_variations = set()
    group_variations = {}
    group_positions = {
        chat_id: index for index, chat_id in enumerate(pending_groups, start=1)
    }
    retry_after_by_group = dict(config.get("pending_group_retry_after", {}))
    log.info(
        "Auto-rotation cycle start config_id=%s account_id=%s message_id=%s "
        "group_count=%s completed_count=%s next_run_at=%s",
        config_id,
        account_id,
        message["_id"],
        len(pending_groups),
        len(completed),
        _to_datetime(config.get("next_run_at")).isoformat()
        if _to_datetime(config.get("next_run_at"))
        else "unset",
    )
    groups = await db.groups.find({"chat_id": {"$in": pending_groups}}).to_list(len(pending_groups))
    group_by_id = {group["chat_id"]: group for group in groups}
    inactive_docs = await db.inactive_groups.find(
        {"chat_id": {"$in": pending_groups}}, {"chat_id": 1}
    ).to_list(len(pending_groups))
    inactive = {doc["chat_id"] for doc in inactive_docs}
    blacklist_docs = await db.blacklist.find(
        {"chat_id": {"$in": pending_groups}}, {"chat_id": 1}
    ).to_list(len(pending_groups))
    blacklisted = {doc["chat_id"] for doc in blacklist_docs}

    async def deliver_group(chat_id: int) -> str:
        try:
            symbols = group_variations.get(chat_id)
            if symbols is None:
                symbols = promotion._select_decorative_symbols(
                    used_variations=used_variations,
                    symbol_count=3,
                )
                group_variations[chat_id] = symbols
            await _send_group(
                client,
                bot,
                chat_id,
                _decorate_group_message(message, symbols),
                account_id,
            )
        except FloodWait as exc:
            await _pause_after_wait(
                config, int(exc.value), "FloodWait", bot, account_id, client
            )
            log.warning(
                "Auto-rotation group progress config_id=%s account_id=%s "
                "group=%s progress=%s/%s outcome=paused reason=FloodWait",
                config_id,
                account_id,
                chat_id,
                group_positions.get(chat_id, 0),
                len(pending_groups),
            )
            return "floodwait"
        except SlowmodeWait as exc:
            wait_seconds = int(exc.value)
            retry_after = _now() + timedelta(seconds=wait_seconds)
            if not await _persist_group_slowmode_retry(
                config_id, chat_id, retry_after, account_id
            ):
                return "stopped"
            retry_after_by_group[str(chat_id)] = retry_after
            await _write_log(
                config,
                "group_slowmode_wait",
                account_id=account_id,
                chat_id=chat_id,
                wait_seconds=wait_seconds,
                retry_after=retry_after,
            )
            log.info(
                "Auto-rotation group progress config_id=%s account_id=%s "
                "group=%s progress=%s/%s outcome=waiting reason=SlowmodeWait "
                "wait_seconds=%s retry_after=%s",
                config_id,
                account_id,
                chat_id,
                group_positions.get(chat_id, 0),
                len(pending_groups),
                wait_seconds,
                retry_after.isoformat(),
            )
            return "slowmode"
        except _PERMANENT_GROUP_ERRORS as exc:
            error = f"{type(exc).__name__}: {exc}"
            await _remove_unavailable_group(
                config,
                chat_id,
                error,
                group_by_id[chat_id].get("title", ""),
                account_id,
            )
            outcome = "unavailable"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            await _write_log(
                config, "group_error", account_id=account_id,
                chat_id=chat_id, error=error,
            )
            log.exception(
                "Auto-rotation group error config_id=%s account_id=%s "
                "group=%s progress=%s/%s reason=%s",
                config_id,
                account_id,
                chat_id,
                group_positions.get(chat_id, 0),
                len(pending_groups),
                error,
            )
            outcome = "recoverable_error"
        else:
            await _write_log(
                config,
                "group_sent",
                account_id=account_id,
                chat_id=chat_id,
                group_title=group_by_id[chat_id].get("title", ""),
                message_id=str(message["_id"]),
            )
            outcome = "sent"
        await _clear_group_slowmode_retry(config_id, chat_id, account_id)
        await _mark_group_complete(config_id, chat_id, account_id)
        completed.add(chat_id)
        log.info(
            "Auto-rotation group progress config_id=%s account_id=%s "
            "group=%s progress=%s/%s outcome=%s completed=%s/%s",
            config_id,
            account_id,
            chat_id,
            group_positions.get(chat_id, 0),
            len(pending_groups),
            outcome,
            len(completed),
            len(pending_groups),
        )
        return "complete"

    for chat_id in pending_groups:
        if chat_id in completed:
            continue
        if chat_id not in group_by_id:
            error = "Group is missing from the synced group list."
            await _remove_unavailable_group(config, chat_id, error, account_id=account_id)
            await _mark_group_complete(config_id, chat_id, account_id)
            completed.add(chat_id)
            log.warning(
                "Auto-rotation group progress config_id=%s account_id=%s "
                "group=%s progress=%s/%s outcome=unavailable completed=%s/%s",
                config_id,
                account_id,
                chat_id,
                group_positions.get(chat_id, 0),
                len(pending_groups),
                len(completed),
                len(pending_groups),
            )
            continue
        if chat_id in inactive or chat_id in blacklisted:
            error = "Group is inactive or blacklisted."
            await _write_log(
                config, "group_skipped", account_id=account_id,
                chat_id=chat_id, error=error,
            )
            await _mark_group_complete(config_id, chat_id, account_id)
            completed.add(chat_id)
            log.info(
                "Auto-rotation group progress config_id=%s account_id=%s "
                "group=%s progress=%s/%s outcome=skipped completed=%s/%s",
                config_id,
                account_id,
                chat_id,
                group_positions.get(chat_id, 0),
                len(pending_groups),
                len(completed),
                len(pending_groups),
            )
            continue
        retry_after = _to_datetime(retry_after_by_group.get(str(chat_id)))
        if retry_after and retry_after > _now():
            continue
        outcome = await deliver_group(chat_id)
        if outcome in {"floodwait", "stopped"}:
            return 0

    while True:
        pending_retries = [
            (chat_id, _to_datetime(retry_after_by_group.get(str(chat_id))))
            for chat_id in pending_groups
            if chat_id not in completed
            and _to_datetime(retry_after_by_group.get(str(chat_id))) is not None
        ]
        if not pending_retries:
            break
        next_retry = min(retry_after for _, retry_after in pending_retries)
        delay = (next_retry - _now()).total_seconds()
        if delay > 0:
            await asyncio.sleep(delay)
        current = await collection.find_one({"_id": config_id}, {"status": 1})
        if not current or current.get("status") != "running":
            return 0
        now = _now()
        for chat_id, retry_after in pending_retries:
            if retry_after > now:
                continue
            outcome = await deliver_group(chat_id)
            if outcome in {"floodwait", "stopped"}:
                return 0

    interval = await _finish_cycle(config, message, message_index, account_id)
    current = await collection.find_one({"_id": config_id}, {"group_ids": 1})
    if current is not None and not current.get("group_ids"):
        result = await collection.update_one(
            {"_id": config_id, "status": "running", "group_ids": []},
            {"$set": {
                "status": "paused",
                "last_error": "No selected groups remain available for posting.",
                "updated_at": _now(),
            }},
        )
        if result.matched_count:
            await _write_log(
                config, "paused", account_id=account_id,
                reason="no_available_groups",
            )
            log.warning(
                "Auto-rotation %s paused because no selected groups remain available",
                config_id,
            )
    return interval


async def _run_config(
    account_id: int,
    client,
    config_id: ObjectId,
    bot,
) -> None:
    key = _config_key(config_id, account_id)
    retry_delay = MIN_GROUP_INTERVAL_SECONDS
    try:
        while True:
            config = None
            try:
                collection = _collection(account_id)
                config = await collection.find_one({"_id": config_id})
                if not config or config.get("status") != "running":
                    return

                retry_delay = max(
                    MIN_GROUP_INTERVAL_SECONDS,
                    int(config.get("interval_seconds", MIN_GROUP_INTERVAL_SECONDS)),
                )
                next_run_at = _to_datetime(config.get("next_run_at"))
                if next_run_at:
                    delay = (next_run_at - _now()).total_seconds()
                    if delay > 0:
                        log.info(
                            "Auto-rotation scheduler waiting config_id=%s account_id=%s "
                            "next_run_at=%s delay_seconds=%.1f",
                            config_id,
                            account_id,
                            next_run_at.isoformat(),
                            delay,
                        )
                        await asyncio.sleep(delay)

                config = await collection.find_one({"_id": config_id})
                if not config or config.get("status") != "running":
                    return

                try:
                    log.info(
                        "Auto-rotation scheduler running cycle config_id=%s account_id=%s "
                        "group_count=%s next_run_at=%s",
                        config_id,
                        account_id,
                        len(config.get("group_ids", [])),
                        _to_datetime(config.get("next_run_at")).isoformat()
                        if _to_datetime(config.get("next_run_at"))
                        else "unset",
                    )
                    messages = await _load_selected_messages(config, account_id)
                    if config.get("test_mode"):
                        await _run_private_test(config, bot, messages, account_id)
                    else:
                        await _run_group_cycle(config, bot, messages, account_id, client)
                except ValueError as exc:
                    await _pause_for_invalid_config(config, str(exc), account_id)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(
                        "Auto-rotation task %s encountered an unexpected cycle error; retrying",
                        key,
                    )
                    current = await collection.find_one(
                        {"_id": config_id, "status": "running"}
                    )
                    if not current:
                        return
                    current_deadline = _to_datetime(current.get("next_run_at"))
                    if current_deadline is None or current_deadline <= _now():
                        retry_at = _now() + timedelta(seconds=retry_delay)
                        await collection.update_one(
                            {"_id": config_id, "status": "running"},
                            {"$set": {"next_run_at": retry_at, "updated_at": _now()}},
                        )
                    continue

                refreshed = await collection.find_one({"_id": config_id}, {"status": 1})
                if not refreshed or refreshed.get("status") != "running":
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "Auto-rotation scheduler %s failed; retrying in %ss",
                    key,
                    retry_delay,
                )
                try:
                    current = await _collection(account_id).find_one(
                        {"_id": config_id, "status": "running"}
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(
                        "Could not read Auto-rotation scheduler state for %s; retrying in %ss",
                        key,
                        retry_delay,
                    )
                    await asyncio.sleep(retry_delay)
                    continue
                if not current:
                    return
                current_deadline = _to_datetime(current.get("next_run_at"))
                if current_deadline is None or current_deadline <= _now():
                    await asyncio.sleep(retry_delay)
    finally:
        if _jobs.get(key) is asyncio.current_task():
            _jobs.pop(key, None)


def _ensure_job(
    config: dict,
    bot,
    account_id: int | None = None,
    client=None,
) -> bool:
    account_id = _resolve_account_id(account_id)
    if client is None:
        from core.accounts import account_manager

        client = account_manager.get_client(account_id)
    key = _config_key(config["_id"], account_id)
    existing = _jobs.get(key)
    if existing and not existing.done():
        return False
    _jobs[key] = asyncio.create_task(
        _run_config(account_id, client, config["_id"], bot),
        name=f"autorotate-{key}",
    )
    return True


async def _cancel_job(
    config_id: ObjectId, account_id: int | None = None
) -> None:
    account_id = _resolve_account_id(account_id)
    task = _jobs.pop(_config_key(config_id, account_id), None)
    if task and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _cancel_recovery_job(
    config_id: ObjectId, account_id: int | None = None
) -> None:
    account_id = _resolve_account_id(account_id)
    task = _recovery_jobs.pop(_config_key(config_id, account_id), None)
    if task and not task.done() and task is not asyncio.current_task():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _recover_after_floodwait(
    account_id: int,
    client,
    config_id: ObjectId,
    bot,
) -> None:
    key = _config_key(config_id, account_id)
    collection = _collection(account_id)
    try:
        while True:
            config = await collection.find_one({"_id": config_id})
            if (
                not config
                or config.get("status") != "paused"
                or not config.get("auto_resume")
            ):
                log.info(
                    "Auto-rotation %s FloodWait recovery cancelled; configuration is no longer eligible",
                    key,
                )
                return

            resume_after = _to_datetime(config.get("resume_after"))
            if not resume_after:
                log.error("Auto-rotation %s FloodWait recovery has no valid resume time", key)
                return
            delay = (resume_after - _now()).total_seconds()
            if delay > 0:
                await asyncio.sleep(delay)
                continue

            # A paused config's previous scheduler task may still be unwinding.
            previous_job = _jobs.get(key)
            if previous_job and not previous_job.done() and previous_job is not asyncio.current_task():
                await asyncio.gather(previous_job, return_exceptions=True)

            config = await collection.find_one({"_id": config_id})
            if (
                not config
                or config.get("status") != "paused"
                or not config.get("auto_resume")
                or _to_datetime(config.get("resume_after")) != resume_after
            ):
                log.info("Auto-rotation %s FloodWait recovery cancelled before resume", key)
                return

            error = await _validate_for_start(
                config, bool(config.get("test_mode")), account_id
            )
            if error:
                await collection.update_one(
                    {
                        "_id": config_id,
                        "status": "paused",
                        "auto_resume": True,
                        "resume_after": resume_after,
                    },
                    {"$set": {"last_error": error, "updated_at": _now()},
                     "$unset": {"auto_resume": ""}},
                )
                await _write_log(
                    config, "recovery_failed", account_id=account_id,
                    reason="FloodWait", error=error,
                )
                log.error("Auto-rotation %s FloodWait recovery not resumed: %s", key, error)
                return

            if await _is_duplicate(config, account_id):
                error = "An identical rotation configuration already exists."
                await collection.update_one(
                    {
                        "_id": config_id,
                        "status": "paused",
                        "auto_resume": True,
                        "resume_after": resume_after,
                    },
                    {"$set": {"last_error": error, "updated_at": _now()},
                     "$unset": {"auto_resume": ""}},
                )
                await _write_log(
                    config, "recovery_failed", account_id=account_id,
                    reason="FloodWait", error=error,
                )
                log.error("Auto-rotation %s FloodWait recovery not resumed: %s", key, error)
                return

            result = await collection.update_one(
                {
                    "_id": config_id,
                    "status": "paused",
                    "auto_resume": True,
                    "resume_after": resume_after,
                },
                {"$set": {
                    "status": "running",
                    "updated_at": _now(),
                    "last_error": None,
                }, "$unset": {"auto_resume": "", "resume_after": ""}},
            )
            if not result.matched_count:
                log.info("Auto-rotation %s FloodWait recovery skipped; configuration changed", key)
                return

            config.update({"status": "running", "auto_resume": False})
            if _recovery_jobs.get(key) is asyncio.current_task():
                _recovery_jobs.pop(key, None)
            if not _ensure_job(config, bot, account_id, client):
                log.info("Auto-rotation %s FloodWait recovery continued its existing scheduler job", key)
            current = await collection.find_one({"_id": config_id}, {"status": 1})
            if current and current.get("status") != "running":
                await _cancel_job(config_id, account_id)
                log.info("Auto-rotation %s remained paused after FloodWait recovery", key)
                return

            await _write_log(
                config, "resumed", account_id=account_id,
                reason="FloodWait", resume_after=resume_after,
            )
            log.info("Auto-rotation %s resumed after FloodWait at %s", key, _now().isoformat())
            return
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Auto-rotation %s FloodWait recovery failed", key)
    finally:
        if _recovery_jobs.get(key) is asyncio.current_task():
            _recovery_jobs.pop(key, None)


def _ensure_recovery_job(
    config: dict, bot, account_id: int | None = None, client=None
) -> bool:
    account_id = _resolve_account_id(account_id)
    if client is None:
        from core.accounts import account_manager

        client = account_manager.get_client(account_id)
    key = _config_key(config["_id"], account_id)
    existing = _recovery_jobs.get(key)
    if existing and not existing.done():
        return False
    _recovery_jobs[key] = asyncio.create_task(
        _recover_after_floodwait(account_id, client, config["_id"], bot),
        name=f"autorotate-recovery-{key}",
    )
    return True


async def _validate_for_start(
    config: dict, test_mode: bool, account_id: int | None = None
) -> str | None:
    account_id = _resolve_account_id(account_id)
    if not config.get("message_ids"):
        return "Select at least one saved message before starting."
    try:
        await _load_selected_messages(config, account_id)
    except ValueError as exc:
        return str(exc)
    interval = int(config.get("interval_seconds", 0))
    interval_error = interval_validation_error(interval)
    if interval_error:
        if test_mode:
            return f"Private test interval is invalid. {interval_error}"
        return f"Group posting requires at least 5 seconds. {interval_error}"
    if test_mode:
        return None
    group_ids = config.get("group_ids", [])
    if not group_ids:
        return "Select at least one authorized group before starting."

    db = get_db(account_id)
    groups = await db.groups.find({"chat_id": {"$in": group_ids}}, {"chat_id": 1}).to_list(len(group_ids))
    known_ids = {group["chat_id"] for group in groups}
    missing = [chat_id for chat_id in group_ids if chat_id not in known_ids]
    if missing:
        return f"Group(s) no longer exist in syncgroups: {', '.join(map(str, missing))}."
    inactive_docs = await db.inactive_groups.find(
        {"chat_id": {"$in": group_ids}}, {"chat_id": 1}
    ).to_list(len(group_ids))
    if inactive_docs:
        return "Remove or reactivate inactive group(s) before starting."
    blacklist_docs = await db.blacklist.find(
        {"chat_id": {"$in": group_ids}}, {"chat_id": 1}
    ).to_list(len(group_ids))
    if blacklist_docs:
        return "Remove blacklisted group(s) from the selection before starting."
    return None


async def _is_duplicate(config: dict, account_id: int | None = None) -> bool:
    candidates = await _collection(account_id).find(
        {"_id": {"$ne": config["_id"]}}
    ).to_list(None)
    current_signature = _duplicate_signature(config)
    for candidate in candidates:
        if _duplicate_signature(candidate) == current_signature:
            return True
    return False


def _duplicate_signature(config: dict) -> tuple:
    test_mode = bool(config.get("test_mode"))
    groups = frozenset() if test_mode else frozenset(config.get("group_ids", []))
    return (
        groups,
        tuple(config.get("message_ids", [])),
        int(config.get("interval_seconds", 0)),
        test_mode,
    )


async def start_config(
    config_id: str,
    bot,
    test_mode: bool = False,
    account_id: int | None = None,
) -> tuple[bool, str]:
    account_id = _resolve_account_id(account_id)
    from core.accounts import account_manager

    client = account_manager.get_client(account_id)
    collection = _collection(account_id)
    object_id = parse_config_id(config_id)
    config = await collection.find_one({"_id": object_id})
    if not config:
        return False, "Configuration not found."
    if config.get("status") == "running":
        return False, "Configuration is already running."
    resume_after = _to_datetime(config.get("resume_after"))
    if resume_after and resume_after > _now():
        return False, f"Telegram cooldown is active until {resume_after.strftime('%Y-%m-%d %H:%M:%S UTC')}."
    error = await _validate_for_start(config, test_mode, account_id)
    if error:
        return False, error
    mode_changed = bool(config.get("test_mode")) != test_mode
    config["test_mode"] = test_mode
    if await _is_duplicate(config, account_id):
        return False, "An identical rotation configuration already exists."

    updates = {
        "status": "running",
        "test_mode": test_mode,
        "updated_at": _now(),
        "last_error": None,
    }
    has_pending_cycle = (
        config.get("pending_message_id") is not None
        and config.get("pending_group_ids") is not None
    )
    if mode_changed:
        updates.update({
            "pending_message_id": None,
            "pending_group_ids": None,
            "pending_completed_group_ids": [],
        })
    if mode_changed or not has_pending_cycle:
        updates["next_run_at"] = _now()
        updates["pending_group_retry_after"] = {}
    await collection.update_one(
        {"_id": object_id},
        {"$set": updates, "$unset": {"resume_after": "", "auto_resume": ""}},
    )
    await _cancel_recovery_job(object_id, account_id)
    config.update(updates)
    if not _ensure_job(config, bot, account_id, client):
        return False, "A scheduler job for this configuration is already running."
    await _write_log(
        config, "started", account_id=account_id, test_mode=test_mode
    )
    return True, "Private test started." if test_mode else "Group rotation started."


async def pause_config(config_id: str, account_id: int | None = None) -> bool:
    account_id = _resolve_account_id(account_id)
    collection = _collection(account_id)
    object_id = parse_config_id(config_id)
    result = await collection.update_one(
        {"_id": object_id, "status": "running"},
        {"$set": {"status": "paused", "updated_at": _now()},
         "$unset": {"auto_resume": ""}},
    )
    if result.modified_count:
        await _cancel_job(object_id, account_id)
        await _cancel_recovery_job(object_id, account_id)
        config = await collection.find_one({"_id": object_id})
        if config:
            await _write_log(config, "paused", account_id=account_id)
        return True
    result = await collection.update_one(
        {"_id": object_id, "status": "paused", "auto_resume": True},
        {"$set": {"updated_at": _now()}, "$unset": {"auto_resume": ""}},
    )
    if result.modified_count:
        await _cancel_recovery_job(object_id, account_id)
        config = await collection.find_one({"_id": object_id})
        if config:
            await _write_log(
                config, "paused", account_id=account_id, reason="manual"
            )
        log.info("Auto-rotation %s FloodWait recovery cancelled by manual pause", object_id)
        return True
    return False


async def resume_config(
    config_id: str, bot, account_id: int | None = None
) -> tuple[bool, str]:
    account_id = _resolve_account_id(account_id)
    from core.accounts import account_manager

    client = account_manager.get_client(account_id)
    collection = _collection(account_id)
    object_id = parse_config_id(config_id)
    config = await collection.find_one({"_id": object_id})
    if not config:
        return False, "Configuration not found."
    if config.get("status") != "paused":
        return False, "Configuration is not paused."
    resume_after = _to_datetime(config.get("resume_after"))
    if resume_after and resume_after > _now():
        return False, f"Telegram cooldown is active until {resume_after.strftime('%Y-%m-%d %H:%M:%S UTC')}."
    error = await _validate_for_start(
        config, bool(config.get("test_mode")), account_id
    )
    if error:
        return False, error
    config["status"] = "running"
    if await _is_duplicate(config, account_id):
        return False, "An identical rotation configuration already exists."
    await collection.update_one(
        {"_id": object_id},
        {"$set": {"status": "running", "updated_at": _now(), "last_error": None},
         "$unset": {"resume_after": "", "auto_resume": ""}},
    )
    await _cancel_recovery_job(object_id, account_id)
    if not _ensure_job(config, bot, account_id, client):
        await collection.update_one(
            {"_id": object_id},
            {"$set": {"status": "paused", "updated_at": _now()}},
        )
        return False, "A scheduler job for this configuration is already running."
    await _write_log(
        config,
        "resumed",
        account_id=account_id,
        test_mode=bool(config.get("test_mode")),
    )
    return True, "Configuration resumed."


async def stop_config(config_id: str, account_id: int | None = None) -> bool:
    account_id = _resolve_account_id(account_id)
    collection = _collection(account_id)
    object_id = parse_config_id(config_id)
    config = await collection.find_one({"_id": object_id})
    if not config:
        return False
    await collection.update_one(
        {"_id": object_id},
        {"$set": {
            "status": "stopped",
            "updated_at": _now(),
        }, "$unset": {"auto_resume": ""}},
        upsert=False,
    )
    await _cancel_job(object_id, account_id)
    await _cancel_recovery_job(object_id, account_id)
    await _write_log(config, "stopped", account_id=account_id)
    return True


async def delete_config(config_id: str, account_id: int | None = None) -> bool:
    account_id = _resolve_account_id(account_id)
    collection = _collection(account_id)
    object_id = parse_config_id(config_id)
    await _cancel_job(object_id, account_id)
    await _cancel_recovery_job(object_id, account_id)
    result = await collection.delete_one({"_id": object_id})
    return result.deleted_count > 0


async def restore_running_configs(
    bot,
    account_id: int | None = None,
    client=None,
) -> int:
    account_id = _resolve_account_id(account_id)
    if client is None:
        from core.accounts import account_manager

        client = account_manager.get_client(account_id)
    collection = _collection(account_id)
    configs = await collection.find({"status": "running"}).sort("_id", 1).to_list(None)
    restored = 0
    seen_signatures = set()
    for config in configs:
        test_mode = bool(config.get("test_mode"))
        error = await _validate_for_start(config, test_mode, account_id)
        if error:
            await _pause_for_invalid_config(config, error, account_id)
            continue
        signature = _duplicate_signature(config)
        if signature in seen_signatures:
            await _pause_for_invalid_config(
                config,
                "Duplicate running configuration; another identical configuration was restored.",
                account_id,
            )
            continue
        seen_signatures.add(signature)
        if _ensure_job(config, bot, account_id, client):
            restored += 1
            log.info("Restored auto-rotation configuration %s", config["_id"])
    pending_recoveries = await collection.find(
        {"status": "paused", "auto_resume": True}
    ).to_list(None)
    for config in pending_recoveries:
        if not _to_datetime(config.get("resume_after")):
            log.error(
                "Auto-rotation %s has FloodWait recovery enabled without a valid resume time",
                config["_id"],
            )
            continue
        if _ensure_recovery_job(config, bot, account_id, client):
            log.info(
                "Restored Auto-rotation %s FloodWait recovery for %s",
                config["_id"],
                _to_datetime(config["resume_after"]).isoformat(),
            )
    return restored


async def shutdown() -> None:
    tasks = list(_jobs.values()) + list(_recovery_jobs.values())
    _jobs.clear()
    _recovery_jobs.clear()
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _group_send_locks.clear()
    _media_cache.clear()


async def shutdown_account(account_id: int) -> None:
    account_id = int(account_id)
    prefix = f"{account_id}:"
    keys = {
        key for key in (*_jobs.keys(), *_recovery_jobs.keys())
        if key.startswith(prefix)
    }
    tasks = []
    for key in keys:
        task = _jobs.pop(key, None)
        recovery_task = _recovery_jobs.pop(key, None)
        if task:
            tasks.append(task)
        if recovery_task:
            tasks.append(recovery_task)
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await get_db(account_id).autorotate_configs.update_many(
        {"$or": [{"status": "running"}, {"auto_resume": True}]},
        {
            "$set": {
                "status": "paused",
                "last_error": "Account was disconnected or removed; review before resuming.",
                "updated_at": _now(),
            },
            "$unset": {"auto_resume": ""},
        },
    )
    _group_send_locks.pop(int(account_id), None)
    for cache_key in [key for key in _media_cache if key[0] == int(account_id)]:
        _media_cache.pop(cache_key, None)


def active_job_count() -> int:
    return sum(not task.done() for task in _jobs.values())
