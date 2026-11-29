import asyncio
import io
import logging
import random
from datetime import datetime, timedelta, timezone

from pyrogram.enums import ChatType
from pyrogram.errors import (
    FloodWait,
    SlowmodeWait,           # correct Pyrogram name (lowercase 'm')
    ChatWriteForbidden,
    UserBannedInChannel,
    PeerIdInvalid,
    ChatAdminRequired,
    ChannelPrivate,
    UserNotParticipant,
)

# Errors that mean this account is no longer a member of its group.
_MEMBERSHIP_ERRORS = (
    UserBannedInChannel,
    PeerIdInvalid,
    ChannelPrivate,
    UserNotParticipant,
)
_PERMISSION_ERRORS = (ChatWriteForbidden, ChatAdminRequired)
_SYNC_INTERVAL_SECONDS = 60

from config import (
    PROMOTION_INTERVAL_SECONDS,
    PROMOTION_INTERVAL_VARIATION_SECONDS,
    PROMOTION_DECORATIVE_VARIATION,
    PROMOTION_MIN_DELAY_SECONDS,
    PROMOTION_MAX_DELAY_SECONDS,
    PROMOTION_COOLDOWN_SECONDS,
    PROMOTION_MAX_CONSECUTIVE_ERRORS,
    PROMOTION_MAX_FAILURE_RATE,
    PROMOTION_MIN_GROUPS_FOR_FAILURE_RATE,
    OWNER_ID,
    PROMOTION_MAX_CONTINUOUS_RUNTIME_SECONDS,
    PROMOTION_REST_DURATION_SECONDS,
    PROMOTION_LONG_FLOODWAIT_THRESHOLD_SECONDS,
    EXTRA_LONG_FLOODWAIT_BUFFER_SECONDS,
)
from database import get_db
from core.account_context import account_context, current_account_id

_tasks: dict[int, asyncio.Task] = {}
_sync_tasks: dict[int, asyncio.Task] = {}
_running: dict[int, bool] = {}
_lifecycle_locks: dict[int, asyncio.Lock] = {}
log = logging.getLogger(__name__)

_DECORATIVE_SYMBOLS = tuple("™®©=∆×÷π•|`~¥^°{}%✓<>*\"':;!?/)(+-&_#@")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _select_decorative_symbols(
    used_variations: set | None = None,
    symbol_count: int | None = None,
) -> tuple[str, str]:
    """Select a prefix and suffix, avoiding pairs already used in this cycle."""
    for _ in range(10):
        count = symbol_count if symbol_count is not None else random.randint(1, 3)
        prefix = "".join(random.choices(_DECORATIVE_SYMBOLS, k=count))
        suffix = "".join(random.choices(_DECORATIVE_SYMBOLS, k=count))
        combination = (prefix, suffix)
        if used_variations is None or combination not in used_variations:
            if used_variations is not None:
                used_variations.add(combination)
            return combination
    return combination


def _decorate_text(text: str, used_variations: set | None = None) -> str:
    """Return text with a random 1-3 symbol prefix and suffix."""
    prefix, suffix = _select_decorative_symbols(used_variations)
    return f"{prefix} {text} {suffix}"


async def _download(bot, file_id: str) -> io.BytesIO:
    """Download a Bot-API file into memory and return a seeked BytesIO buffer."""
    f = await bot.get_file(file_id)
    buf = io.BytesIO()
    await f.download_to_memory(buf)
    buf.seek(0)
    return buf


async def _send_one(
    client,
    bot,
    chat_id: int,
    msg: dict,
    used_variations: set | None = None,
):
    """Send a single stored message to chat_id through the account client."""
    caption = msg.get("caption") or None
    if msg["type"] == "text":
        if PROMOTION_DECORATIVE_VARIATION:
            await client.send_message(
                chat_id,
                _decorate_text(msg["text"], used_variations),
                parse_mode=None,
            )
        else:
            await client.send_message(chat_id, msg["text"])
    elif msg["type"] == "photo":
        buf = await _download(bot, msg["file_id"])
        if PROMOTION_DECORATIVE_VARIATION and caption:
            caption = _decorate_text(caption, used_variations)
            await client.send_photo(chat_id, buf, caption=caption, parse_mode=None)
        else:
            await client.send_photo(chat_id, buf, caption=caption)
    elif msg["type"] == "video":
        buf = await _download(bot, msg["file_id"])
        if PROMOTION_DECORATIVE_VARIATION and caption:
            caption = _decorate_text(caption, used_variations)
            await client.send_video(chat_id, buf, caption=caption, parse_mode=None)
        else:
            await client.send_video(chat_id, buf, caption=caption)


async def _inc_stat(db, key: str, amount: int = 1):
    """Atomically increment a stats counter."""
    await db.stats.update_one(
        {"key": key},
        {"$inc": {"value": amount}},
        upsert=True,
    )


async def _set_stat(db, key: str, value):
    """Set a stats value."""
    await db.stats.update_one(
        {"key": key},
        {"$set": {"value": value}},
        upsert=True,
    )


async def _get_current_message_index(db) -> int:
    """Return persisted message index from state or stats collection."""
    doc = await db.state.find_one({"key": "current_message_index"})
    if not doc or doc.get("value") is None:
        doc = await db.stats.find_one({"key": "current_message_index"})
    if doc and doc.get("value") is not None:
        try:
            return int(doc["value"])
        except (TypeError, ValueError):
            return 0
    return 0


async def _set_current_message_index(db, index: int):
    """Persist message index for the next cycle across state and stats collections."""
    idx = max(0, int(index))
    await db.state.update_one(
        {"key": "current_message_index"},
        {"$set": {"value": idx}},
        upsert=True,
    )
    await db.stats.update_one(
        {"key": "current_message_index"},
        {"$set": {"value": idx}},
        upsert=True,
    )


async def _notify(bot, text: str):
    """Send a Telegram message to the owner. Never raises — log failures only."""
    try:
        await bot.send_message(OWNER_ID, text)
    except Exception as e:
        print(f"⚠️  Owner notify failed: {e}")


async def _log_event(db, event: dict):
    """
    Insert one event into promotion_logs and trim to the last 200 entries.
    Never raises — errors are printed only.
    """
    try:
        event.setdefault("timestamp", datetime.now(timezone.utc))
        await db.promotion_logs.insert_one(event)
        # Keep only the most recent 200 log entries
        count = await db.promotion_logs.count_documents({})
        if count > 200:
            oldest_cursor = (
                db.promotion_logs.find({}, {"_id": 1})
                .sort("_id", 1)
                .limit(count - 200)
            )
            oldest = await oldest_cursor.to_list(count - 200)
            ids = [d["_id"] for d in oldest]
            await db.promotion_logs.delete_many({"_id": {"$in": ids}})
    except Exception as e:
        print(f"⚠️  Log event failed: {e}")


async def _is_debug_mode(db) -> bool:
    """Return True if debug mode is currently enabled in MongoDB."""
    try:
        doc = await db.state.find_one({"key": "debug_mode"})
        return bool(doc and doc.get("value"))
    except Exception:
        return False


def _normalize_datetime(dt) -> datetime | None:
    """Safely convert naive or aware datetime/ISO string into timezone-aware UTC datetime."""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    if isinstance(dt, (int, float)):
        try:
            return datetime.fromtimestamp(dt, tz=timezone.utc)
        except Exception:
            return None
    if isinstance(dt, str):
        try:
            parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except Exception:
            return None
    return None


def _cycle_failure_rate(successful: int, failed: int) -> float:
    attempted_sends = successful + failed
    return failed / attempted_sends if attempted_sends else 0.0


def _should_pause_for_failure_rate(
    total_groups: int, successful: int, failed: int
) -> bool:
    return (
        total_groups >= PROMOTION_MIN_GROUPS_FOR_FAILURE_RATE
        and total_groups > 0
        and _cycle_failure_rate(successful, failed) >= PROMOTION_MAX_FAILURE_RATE
    )


async def _get_consecutive_error_count(db) -> int:
    """Return the persisted consecutive temporary-error counter."""
    doc = await db.state.find_one({"key": "promotion_consecutive_errors"})
    if not doc or doc.get("value") is None:
        return 0
    try:
        return int(doc["value"])
    except (TypeError, ValueError):
        return 0


async def _set_consecutive_error_count(db, value: int):
    """Persist the consecutive temporary-error count for future cycles."""
    await db.state.update_one(
        {"key": "promotion_consecutive_errors"},
        {"$set": {"value": max(0, int(value))}},
        upsert=True,
    )


async def _get_cooldown_state(db):
    """Return the active cooldown document if the promotion is paused."""
    doc = await db.state.find_one({"key": "promotion_cooldown_until"})
    if not doc or not doc.get("value"):
        return None
    until = _normalize_datetime(doc.get("value"))
    if not until:
        return None
    return {"until": until, "reason": await db.state.find_one({"key": "promotion_cooldown_reason"})}


async def _has_active_cooldown(db) -> bool:
    """True when the promo loop is globally paused by a FloodWait cooldown."""
    cooldown = await _get_cooldown_state(db)
    if not cooldown or not cooldown.get("until"):
        return False
    now = datetime.now(timezone.utc)
    return now < cooldown["until"]


async def _get_cooldown_remaining_seconds(db) -> float:
    """Return remaining cooldown seconds; 0 when no active cooldown exists."""
    cooldown = await _get_cooldown_state(db)
    if not cooldown or not cooldown.get("until"):
        return 0.0
    now = datetime.now(timezone.utc)
    remaining = (cooldown["until"] - now).total_seconds()
    return max(0.0, remaining)


async def _clear_cooldown(db):
    """Clear FloodWait / error cooldown state from MongoDB when the pause has ended."""
    await db.state.delete_many({
        "key": {
            "$in": [
                "promotion_cooldown_until",
                "promotion_cooldown_reason",
                "promotion_cooldown_started_at",
                "promotion_cooldown_duration",
            ]
        }
    })


async def _is_safety_pause_active(db) -> bool:
    """True when a cycle-level safety pause is active in MongoDB."""
    doc = await db.state.find_one({"key": "promotion_safety_paused"})
    return bool(doc and doc.get("value"))


async def _trigger_safety_pause(db, cycle_summary: dict, bot=None):
    """Persist a cycle-level automatic safety pause when failures are too high."""
    now = datetime.now(timezone.utc)
    await db.state.update_one(
        {"key": "promotion_safety_paused"},
        {"$set": {"value": True, "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_safety_pause_reason"},
        {"$set": {"value": "Cycle failure rate exceeded threshold", "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_safety_pause_snapshot"},
        {"$set": {"value": cycle_summary, "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_safety_pause_started_at"},
        {"$set": {"value": now, "updated_at": now}},
        upsert=True,
    )

    await _log_event(db, {
        "type": "safety_pause",
        "reason": "Cycle failure rate exceeded threshold",
        "total_groups": cycle_summary.get("total_groups"),
        "successful": cycle_summary.get("successful"),
        "failed": cycle_summary.get("failed"),
        "skipped": cycle_summary.get("skipped"),
        "deactivated": cycle_summary.get("deactivated"),
        "failure_rate": cycle_summary.get("failure_rate"),
        "timestamp": now,
    })

    if bot and await _is_debug_mode(db):
        await _notify(
            bot,
            "🛑 Promotion Safety Pause\n\n"
            "Cycle completed with unusually high failures.\n\n"
            f"👥 Groups: {cycle_summary.get('total_groups', 0)}\n"
            f"✅ Successful: {cycle_summary.get('successful', 0)}\n"
            f"❌ Failed: {cycle_summary.get('failed', 0)}\n"
            f"⏭ Skipped: {cycle_summary.get('skipped', 0)}\n"
            f"🚫 Deactivated: {cycle_summary.get('deactivated', 0)}\n\n"
            f"📉 Failure Rate: {cycle_summary.get('failure_rate_display', '0%')}\n\n"
            "Promotion has been automatically paused for safety.",
        )

    print(
        f"🛑 Promotion safety pause activated: failure_rate={cycle_summary.get('failure_rate_display', '0%')} "
        f"groups={cycle_summary.get('total_groups', 0)}"
    )


async def _clear_safety_pause(db):
    """Clear cycle safety pause state from MongoDB when the operator resets it."""
    await db.state.delete_many({
        "key": {
            "$in": [
                "promotion_safety_paused",
                "promotion_safety_pause_reason",
                "promotion_safety_pause_snapshot",
                "promotion_safety_pause_started_at",
            ]
        }
    })


FLOODWAIT_SAFETY_BUFFER_SECONDS = 5


async def _check_group_eligibility(
    db, group: dict, account_id: int, client
) -> tuple[str, str]:
    """Recheck account-scoped authorization, membership, and posting rights."""
    chat_id = group["chat_id"]
    stored = await db.groups.find_one({"chat_id": chat_id})
    if (
        not stored
        or stored.get("active") is False
        or await db.blacklist.find_one({"chat_id": chat_id})
        or await db.inactive_groups.find_one({"chat_id": chat_id})
    ):
        return "skipped", "Group is inactive or not managed by this account"

    slowmode_key = f"promotion_slowmode_until:{chat_id}"
    slowmode_doc = await db.state.find_one({"key": slowmode_key})
    slowmode_until = _normalize_datetime((slowmode_doc or {}).get("value"))
    if slowmode_until and slowmode_until > datetime.now(timezone.utc):
        return "skipped", "Slowmode cooldown is active"
    if slowmode_doc:
        await db.state.delete_one({"key": slowmode_key})

    try:
        chat = await client.get_chat(chat_id)
        member = await client.get_chat_member(chat_id, account_id)
    except _MEMBERSHIP_ERRORS as exc:
        from handlers.sync_groups import mark_membership_inactive

        await mark_membership_inactive(chat_id, type(exc).__name__)
        return "inactive", type(exc).__name__
    except _PERMISSION_ERRORS as exc:
        return "skipped", type(exc).__name__
    except ValueError as exc:
        if "peer id invalid" in str(exc).lower() or "peer_id_invalid" in str(exc).lower():
            from handlers.sync_groups import mark_membership_inactive

            await mark_membership_inactive(chat_id, "PeerIdInvalid")
            return "inactive", "PeerIdInvalid"
        raise

    status = getattr(member.status, "value", member.status)
    status = str(status).upper().rsplit(".", 1)[-1]
    if status in {"LEFT", "BANNED"} or status not in {
        "MEMBER",
        "ADMINISTRATOR",
        "OWNER",
        "RESTRICTED",
    } or (
        status == "RESTRICTED"
        and getattr(member, "is_member", True) is False
    ):
        from handlers.sync_groups import mark_membership_inactive

        reason = status.lower() if status in {"LEFT", "BANNED"} else "not_a_member"
        await mark_membership_inactive(chat_id, reason)
        return "inactive", reason

    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return "skipped", "Chat is not a group or supergroup"

    permissions = getattr(chat, "permissions", None)
    if permissions and getattr(permissions, "can_send_messages", True) is False:
        return "skipped", "Group does not allow sending messages"
    if (
        getattr(member, "can_send_messages", None) is False
        or getattr(member, "can_post_messages", None) is False
    ):
        return "skipped", "Account lacks posting permissions"

    return "eligible", ""


async def _trigger_floodwait_cooldown(
    db,
    flood_wait_seconds: int,
    safety_buffer_seconds: int = FLOODWAIT_SAFETY_BUFFER_SECONDS,
    bot=None,
    chat_id: int | None = None,
    group_index: int | None = None,
    total_groups: int | None = None,
):
    """
    Persist real Telegram FloodWait cooldown.
    Calculates cooldown strictly from Telegram's e.value + safety buffer.
    Never escalates to a fixed 30-minute cooldown.
    """
    now = datetime.now(timezone.utc)
    wait_duration = max(1, int(flood_wait_seconds)) + max(0, int(safety_buffer_seconds))
    cooldown_until = now + timedelta(seconds=wait_duration)

    await db.state.update_one(
        {"key": "promotion_cooldown_until"},
        {"$set": {"value": cooldown_until, "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_cooldown_reason"},
        {"$set": {"value": "FloodWait", "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_cooldown_started_at"},
        {"$set": {"value": now, "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_cooldown_duration"},
        {"$set": {"value": wait_duration, "updated_at": now}},
        upsert=True,
    )

    payload = {
        "type": "flood_wait",
        "category": "REAL TELEGRAM FLOODWAIT",
        "reason": "FloodWait",
        "telegram_wait_seconds": int(flood_wait_seconds),
        "safety_buffer_seconds": int(safety_buffer_seconds),
        "cooldown_seconds": wait_duration,
        "cooldown_until": cooldown_until,
        "chat_id": chat_id,
        "group_index": group_index,
        "total_groups": total_groups,
        "started_at": now,
    }
    await _log_event(db, payload)

    if bot and await _is_debug_mode(db):
        pos_line = f"Paused at Group: {group_index}/{total_groups}\n" if (group_index and total_groups) else ""
        next_line = f"Next Group on Resume: #{group_index + 1}\n" if (group_index and total_groups and group_index < total_groups) else ""
        await _notify(
            bot,
            "🚨 REAL TELEGRAM FLOODWAIT\n\n"
            f"Telegram Wait: {int(flood_wait_seconds)} seconds\n"
            f"Safety Buffer: {int(safety_buffer_seconds)} seconds\n"
            f"Total Cooldown: {wait_duration} seconds\n"
            f"Resume Time: {cooldown_until.strftime('%H:%M:%S UTC')}\n"
            f"{pos_line}{next_line}\n"
            "Promotion cycle stopped safely. Loop will resume automatically after Telegram wait expires.",
        )

    print(
        f"🚨 REAL TELEGRAM FLOODWAIT: Telegram required {int(flood_wait_seconds)}s (+{safety_buffer_seconds}s buffer). "
        f"Paused until {cooldown_until.strftime('%H:%M:%S UTC')} ({wait_duration}s total)."
    )


async def _trigger_error_pause(
    db,
    reason: str,
    consecutive_errors: int,
    pause_seconds: int = 60,
    bot=None,
    group_index: int | None = None,
    total_groups: int | None = None,
):
    """
    Temporary pause when consecutive non-FloodWait errors occur (e.g. network outage).
    Does NOT label this as FloodWait and does NOT use 30-minute escalation.
    """
    now = datetime.now(timezone.utc)
    cooldown_until = now + timedelta(seconds=pause_seconds)

    await db.state.update_one(
        {"key": "promotion_cooldown_until"},
        {"$set": {"value": cooldown_until, "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_cooldown_reason"},
        {"$set": {"value": reason, "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_cooldown_started_at"},
        {"$set": {"value": now, "updated_at": now}},
        upsert=True,
    )
    await db.state.update_one(
        {"key": "promotion_cooldown_duration"},
        {"$set": {"value": pause_seconds, "updated_at": now}},
        upsert=True,
    )

    payload = {
        "type": "error_pause",
        "category": "OTHER SEND ERROR",
        "reason": reason,
        "consecutive_errors": int(consecutive_errors),
        "cooldown_seconds": pause_seconds,
        "cooldown_until": cooldown_until,
        "group_index": group_index,
        "total_groups": total_groups,
        "started_at": now,
    }
    await _log_event(db, payload)

    if bot and await _is_debug_mode(db):
        await _notify(
            bot,
            "⚠️ PROMOTION AUTO-PAUSED (NON-FLOODWAIT)\n\n"
            f"Category: OTHER SEND ERROR\n"
            f"Reason: {reason}\n"
            f"Consecutive Errors: {int(consecutive_errors)}\n"
            f"Pause Duration: {pause_seconds} seconds\n\n"
            "Promotion temporarily paused.",
        )

    print(
        f"⚠️ Promotion auto-paused (OTHER SEND ERROR): {reason}, "
        f"consecutive errors={int(consecutive_errors)}, "
        f"pause={pause_seconds}s until {cooldown_until.strftime('%H:%M:%S UTC')}"
    )


async def _trigger_cooldown(
    db,
    reason: str,
    bot=None,
    flood_wait_seconds: int | None = None,
    consecutive_errors: int | None = None,
):
    """Routing helper to trigger appropriate cooldown without 30-minute escalation."""
    if reason == "FloodWait" and flood_wait_seconds is not None:
        await _trigger_floodwait_cooldown(
            db,
            flood_wait_seconds=flood_wait_seconds,
            bot=bot,
        )
    else:
        await _trigger_error_pause(
            db,
            reason=reason,
            consecutive_errors=consecutive_errors or 0,
            pause_seconds=60,
            bot=bot,
        )


async def _get_long_floodwait_resume_until(db):
    """Return the persisted long FloodWait resume time, if present."""
    doc = await db.state.find_one({"key": "promotion_long_floodwait_resume_until"})
    if not doc or not doc.get("value"):
        return None
    return _normalize_datetime(doc.get("value"))


async def _clear_long_floodwait_pause(db):
    await db.state.delete_one({"key": "promotion_long_floodwait_resume_until"})


async def _get_continuous_runtime_seconds(db) -> float:
    accumulated_doc = await db.state.find_one({"key": "promotion_continuous_runtime_seconds"})
    active_since_doc = await db.state.find_one({"key": "promotion_continuous_runtime_active_since"})
    try:
        accumulated = float((accumulated_doc or {}).get("value", 0))
    except (TypeError, ValueError):
        accumulated = 0.0
    active_since = _normalize_datetime((active_since_doc or {}).get("value"))
    if active_since:
        accumulated += max(0.0, (datetime.now(timezone.utc) - active_since).total_seconds())
    return accumulated


async def _start_continuous_runtime(db):
    now = datetime.now(timezone.utc)
    await db.state.update_one(
        {"key": "promotion_continuous_runtime_active_since"},
        {"$set": {"value": now, "updated_at": now}},
        upsert=True,
    )


async def _pause_continuous_runtime(db):
    runtime = await _get_continuous_runtime_seconds(db)
    now = datetime.now(timezone.utc)
    await db.state.update_one(
        {"key": "promotion_continuous_runtime_seconds"},
        {"$set": {"value": runtime, "updated_at": now}},
        upsert=True,
    )
    await db.state.delete_one({"key": "promotion_continuous_runtime_active_since"})


async def _reset_continuous_runtime(db):
    await db.state.delete_many({
        "key": {
            "$in": [
                "promotion_continuous_runtime_seconds",
                "promotion_continuous_runtime_active_since",
            ]
        }
    })


async def _get_promotion_rest_until(db):
    doc = await db.state.find_one({"key": "promotion_rest_until"})
    return _normalize_datetime((doc or {}).get("value"))


async def _clear_promotion_rest(db):
    await db.state.delete_one({"key": "promotion_rest_until"})


# ── Promotion loop ────────────────────────────────────────────────────────────

async def _loop(bot, account_id: int, client):
    try:
        with account_context(account_id):
            await _run_account_loop(bot, account_id, client)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("Promotion loop failed for account %s.", account_id)
        _running[account_id] = False
        db = get_db(account_id)
        await db.state.update_one(
            {"key": "promotion_running"},
            {"$set": {"value": False}},
            upsert=True,
        )
        await _log_event(db, {
            "type": "worker_error",
            "error": f"{type(exc).__name__}: {exc}",
        })
        try:
            await db.promotion_reports.insert_one({
                "timestamp": datetime.now(timezone.utc),
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            })
        except Exception:
            log.exception("Could not save promotion failure report for account %s.", account_id)


async def _membership_sync_loop(account_id: int, client) -> None:
    from handlers.sync_groups import sync_joined_groups

    while _running.get(account_id, False):
        await asyncio.sleep(_SYNC_INTERVAL_SECONDS)
        if not _running.get(account_id, False):
            break
        try:
            with account_context(account_id):
                await sync_joined_groups(client=client, account_id=account_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Group membership reconciliation failed for account %s.", account_id)


async def _stop_for_missing_configuration(db, account_id: int, reason: str) -> None:
    now = datetime.now(timezone.utc)
    _running[account_id] = False
    await db.state.update_one(
        {"key": "promotion_running"},
        {"$set": {"value": False}},
        upsert=True,
    )
    await _log_event(db, {"type": "configuration_error", "error": reason})
    try:
        await db.promotion_reports.insert_one({
            "timestamp": now,
            "status": "not_configured",
            "error": reason,
            "total_groups": 0,
            "successful": 0,
            "failed": 0,
            "skipped": 0,
            "deactivated": 0,
        })
    except Exception:
        log.exception("Could not save configuration report for account %s.", account_id)


async def _run_account_loop(bot, account_id: int, client):

    print("✅ Promotion Started")
    db = get_db(account_id)
    await _start_continuous_runtime(db)

    while _running.get(account_id, False):
        cycle_start = asyncio.get_event_loop().time()
        db = get_db(account_id)

        rest_expired = False
        rest_until = await _get_promotion_rest_until(db)
        if rest_until:
            remaining = (rest_until - datetime.now(timezone.utc)).total_seconds()
            if remaining > 0:
                print(f"Promotion rest started until: {rest_until.isoformat()}")
                await _pause_continuous_runtime(db)
                while _running.get(account_id, False) and remaining > 0:
                    await asyncio.sleep(remaining)
                    remaining = (rest_until - datetime.now(timezone.utc)).total_seconds()
                if not _running.get(account_id, False):
                    break
            await _clear_promotion_rest(db)
            await _reset_continuous_runtime(db)
            rest_expired = True
            print("Promotion rest expired — automatically resuming")

        if await _get_continuous_runtime_seconds(db) >= PROMOTION_MAX_CONTINUOUS_RUNTIME_SECONDS:
            rest_until = datetime.now(timezone.utc) + timedelta(seconds=PROMOTION_REST_DURATION_SECONDS)
            print("Promotion continuous runtime limit reached — taking a 1 hour rest")
            await db.state.update_one(
                {"key": "promotion_rest_until"},
                {"$set": {"value": rest_until, "updated_at": datetime.now(timezone.utc)}},
                upsert=True,
            )
            print(f"Promotion rest started until: {rest_until.isoformat()}")
            await _pause_continuous_runtime(db)
            continue

        long_floodwait_expired = False
        long_floodwait_until = await _get_long_floodwait_resume_until(db)
        if long_floodwait_until:
            remaining = (long_floodwait_until - datetime.now(timezone.utc)).total_seconds()
            if remaining > 0:
                await _pause_continuous_runtime(db)
                print(f"⏳ Long FloodWait active — waiting {remaining:.1f}s before resuming")
                while _running.get(account_id, False) and remaining > 0:
                    await asyncio.sleep(min(remaining, 5.0))
                    remaining = (long_floodwait_until - datetime.now(timezone.utc)).total_seconds()
                if not _running.get(account_id, False):
                    break
                await _start_continuous_runtime(db)
            await _clear_long_floodwait_pause(db)
            long_floodwait_expired = True

        # Cooldown check: if FloodWait or temporary error pause is active,
        # wait the exact remaining time and then clear state to resume normal cycle.
        if await _has_active_cooldown(db):
            remaining = await _get_cooldown_remaining_seconds(db)
            if remaining > 0:
                await _pause_continuous_runtime(db)
                cooldown_state = await _get_cooldown_state(db)
                reason_doc = cooldown_state.get("reason") if cooldown_state else None
                reason_val = reason_doc.get("value") if isinstance(reason_doc, dict) else str(reason_doc or "cooldown")
                print(f"⏳ Promotion {reason_val} active — waiting {remaining:.1f}s before resuming normal cycle")
                while _running.get(account_id, False) and remaining > 0:
                    await asyncio.sleep(min(remaining, 5.0))
                    remaining = await _get_cooldown_remaining_seconds(db)
                if not _running.get(account_id, False):
                    break
                await _start_continuous_runtime(db)
            await _clear_cooldown(db)
            print("✅ Promotion cooldown completed — resuming normal promotion cycle")

        messages = await db.messages.find().to_list(100)
        if not messages:
            await _stop_for_missing_configuration(
                db, account_id, "No configured messages for this account."
            )
            break

        groups = await db.groups.find().to_list(100)
        if not groups:
            await _stop_for_missing_configuration(
                db, account_id, "No groups are stored for this account."
            )
            break

        # ── Check debug mode once per cycle ──────────────────────────────────
        debug = await _is_debug_mode(db)
        consecutive_error_count = await _get_consecutive_error_count(db)

        # ── Rotating message selection ────────────────────────────────────────
        # Load persisted index for the current cycle.
        # It is only advanced when all groups in the cycle have been processed.
        raw_idx = await _get_current_message_index(db)
        cycle_msg_idx = int(raw_idx) % len(messages)
        current_msg   = messages[cycle_msg_idx]

        # ── Blacklist + inactive filter ──────────────────────────────────────
        from handlers.blacklist import get_blacklisted_ids
        from handlers.inactive_groups import get_inactive_ids

        blacklisted = await get_blacklisted_ids()
        inactive    = await get_inactive_ids()
        excluded    = blacklisted | inactive
        active_groups = []
        seen_chat_ids = set()
        for group in groups:
            chat_id = group["chat_id"]
            if chat_id in seen_chat_ids:
                continue
            seen_chat_ids.add(chat_id)
            if chat_id not in excluded and group.get("active") is not False:
                active_groups.append(group)

        total_groups = len(active_groups)
        if total_groups == 0:
            await _stop_for_missing_configuration(
                db, account_id, "No active, eligible groups are available for this account."
            )
            break

        # ── Group Progress Cursor ─────────────────────────────────────────────
        # Load saved group cursor (if resuming after FloodWait or error pause)
        cursor_doc = await db.state.find_one({"key": "promotion_group_cursor"})
        group_cursor = 0
        if cursor_doc and "value" in cursor_doc:
            try:
                group_cursor = int(cursor_doc["value"])
            except (TypeError, ValueError):
                group_cursor = 0

        # Safe cursor boundary check to prevent index errors or skipping
        if group_cursor < 0 or group_cursor >= total_groups:
            group_cursor = 0
            await db.state.update_one(
                {"key": "promotion_group_cursor"},
                {"$set": {"value": 0}},
                upsert=True,
            )

        if long_floodwait_expired:
            print(f"FloodWait expired — resuming from group {group_cursor + 1}/{total_groups}")

        if rest_expired:
            print(f"Promotion resuming from group {group_cursor + 1}/{total_groups}")

        # ── Cycle Stats Accumulator ───────────────────────────────────────────
        if group_cursor == 0:
            successful = 0
            skipped    = 0
            failed     = 0
            deactivated = 0
            await db.state.delete_one({"key": "promotion_cycle_stats"})
        else:
            stats_doc = await db.state.find_one({"key": "promotion_cycle_stats"})
            stats_val = stats_doc.get("value", {}) if stats_doc and isinstance(stats_doc.get("value"), dict) else {}
            successful = int(stats_val.get("successful", 0))
            skipped    = int(stats_val.get("skipped", 0))
            failed     = int(stats_val.get("failed", 0))
            deactivated = int(stats_val.get("deactivated", 0))

        cooldown_triggered = False
        used_variations = set()

        if group_cursor > 0:
            print(f"Promotion resuming from group {group_cursor + 1}/{total_groups}")
            if debug:
                await _notify(
                    bot,
                    "🔄 Promotion Resuming\n\n"
                    f"Resuming from group {group_cursor + 1}/{total_groups}\n"
                    f"📨 Message: #{cycle_msg_idx + 1}/{len(messages)}"
                )
        else:
            print(f"📨 Cycle message: #{cycle_msg_idx + 1}/{len(messages)} ({total_groups} active groups)")
            now_str = datetime.now(timezone.utc).strftime("%I:%M %p")
            if debug:
                cycle_start_text = (
                    "🚀 Promotion Cycle Started\n\n"
                    f"🕒 Time: {now_str} UTC\n"
                    f"📨 Message: #{cycle_msg_idx + 1}/{len(messages)}\n"
                    f"👥 Total Groups: {total_groups}\n\n"
                    "━━━━━━━━━━━━━━"
                )
                await _notify(bot, cycle_start_text)

            await _log_event(db, {
                "type": "cycle_start",
                "message_num": cycle_msg_idx + 1,
                "total_messages": len(messages),
                "total_groups": total_groups,
            })

        for i in range(group_cursor, total_groups):
            if not _running.get(account_id, False):
                break

            group = active_groups[i]
            chat_id = group["chat_id"]
            group_timer_start = asyncio.get_event_loop().time()

            # Resolve display name — never let this block or crash the loop
            try:
                chat = await client.get_chat(chat_id)
                name = chat.title or str(chat_id)
            except Exception:
                name = str(chat_id)

            print(f"Promotion: sending group {i + 1}/{total_groups} ({name})")

            # "ok" | "skipped" | "failed" | "inactive"
            group_result = "ok"
            error_detail = ""
            send_attempted = False

            try:
                eligibility, eligibility_detail = await _check_group_eligibility(
                    db, group, account_id, client
                )
                if eligibility == "inactive":
                    group_result = "inactive"
                    error_detail = eligibility_detail
                    deactivated += 1
                elif eligibility == "skipped":
                    group_result = "skipped"
                    error_detail = eligibility_detail
                else:
                    send_attempted = True
                    await _send_one(client, bot, chat_id, current_msg, used_variations)
                    await _inc_stat(db, "total_sent")

            except FloodWait as e:
                # REAL TELEGRAM FLOODWAIT:
                # Telegram has returned an authentic FloodWait error with duration in e.value.
                wait_seconds = int(getattr(e, "value", 0) or 0)
                safety_buffer = FLOODWAIT_SAFETY_BUFFER_SECONDS
                total_wait = wait_seconds + safety_buffer
                error_detail = f"REAL TELEGRAM FLOODWAIT: {wait_seconds}s (wait: {total_wait}s)"
                
                print(f"FloodWait received: {wait_seconds} seconds")
                print(f"Promotion paused at group {i + 1}/{total_groups}")
                
                if send_attempted:
                    await _inc_stat(db, "total_failed")
                    group_result = "failed"
                    failed += 1
                else:
                    group_result = "skipped"
                    skipped += 1
                    log.info(
                        "Promotion group skipped account_id=%s chat_id=%s reason=%s",
                        account_id,
                        chat_id,
                        error_detail,
                    )

                # Set next cursor position to the NEXT group (i + 1)
                # This ensures we do NOT retry the failed group immediately, and do NOT restart from group 1.
                next_cursor = i + 1
                await db.state.update_one(
                    {"key": "promotion_group_cursor"},
                    {"$set": {"value": next_cursor}},
                    upsert=True,
                )
                await db.state.update_one(
                    {"key": "promotion_cycle_stats"},
                    {"$set": {"value": {
                        "successful": successful,
                        "failed": failed,
                        "skipped": skipped,
                        "deactivated": deactivated,
                    }}},
                    upsert=True,
                )

                if wait_seconds > PROMOTION_LONG_FLOODWAIT_THRESHOLD_SECONDS:
                    total_wait = wait_seconds + EXTRA_LONG_FLOODWAIT_BUFFER_SECONDS
                    resume_until = datetime.now(timezone.utc) + timedelta(seconds=total_wait)
                    await db.state.update_one(
                        {"key": "promotion_long_floodwait_resume_until"},
                        {"$set": {
                            "value": resume_until,
                            "updated_at": datetime.now(timezone.utc),
                            "duration": total_wait,
                            "telegram_wait_seconds": wait_seconds,
                        }},
                        upsert=True,
                    )
                    print(f"Long FloodWait detected: {wait_seconds} seconds")
                    print(f"Promotion paused until: {resume_until.isoformat()}")
                    print("Promotion will automatically resume after FloodWait")
                else:
                    await _trigger_floodwait_cooldown(
                        db,
                        flood_wait_seconds=wait_seconds,
                        safety_buffer_seconds=safety_buffer,
                        bot=bot,
                        chat_id=chat_id,
                        group_index=i + 1,
                        total_groups=total_groups,
                    )
                cooldown_triggered = True
                break

            except SlowmodeWait as e:
                # Temporary — count it toward the consecutive-error safety check,
                # but do not deactivate the group or retry it in the same cycle.
                wait_time = max(0, int(getattr(e, "value", 30) or 0))
                await db.state.update_one(
                    {"key": f"promotion_slowmode_until:{chat_id}"},
                    {"$set": {
                        "value": datetime.now(timezone.utc) + timedelta(seconds=wait_time + 1),
                    }},
                    upsert=True,
                )
                error_detail = f"SlowmodeWait {wait_time} seconds"
                if send_attempted:
                    print(f"  ⚠️  SlowmodeWait {wait_time}s on {name} — counting as temporary failure")
                    await _inc_stat(db, "total_failed")
                    group_result = "failed"
                    failed += 1
                    consecutive_error_count += 1
                    await _set_consecutive_error_count(db, consecutive_error_count)
                else:
                    group_result = "skipped"
                    error_detail += " before sending"
                if (
                    send_attempted
                    and consecutive_error_count >= PROMOTION_MAX_CONSECUTIVE_ERRORS
                ):
                    next_cursor = i + 1
                    await db.state.update_one(
                        {"key": "promotion_group_cursor"},
                        {"$set": {"value": next_cursor}},
                        upsert=True,
                    )
                    await db.state.update_one(
                        {"key": "promotion_cycle_stats"},
                        {"$set": {"value": {
                            "successful": successful,
                            "failed": failed,
                            "skipped": skipped,
                            "deactivated": deactivated,
                        }}},
                        upsert=True,
                    )
                    await _trigger_error_pause(
                        db,
                        reason="Repeated temporary promotion errors (SlowmodeWait)",
                        consecutive_errors=consecutive_error_count,
                        pause_seconds=60,
                        bot=bot,
                        group_index=i + 1,
                        total_groups=total_groups,
                    )
                    cooldown_triggered = True
                    break

            except _PERMISSION_ERRORS as e:
                # Permission failures are skipped but may be resolved by an owner.
                error_detail = type(e).__name__
                group_result = "skipped"

            except _MEMBERSHIP_ERRORS as e:
                error_detail = type(e).__name__
                await _inc_stat(db, "total_failed")
                from handlers.sync_groups import mark_membership_inactive

                await mark_membership_inactive(chat_id, error_detail)
                group_result = "inactive"
                deactivated += 1

            except ValueError as e:
                # pyrogram/utils.py:get_peer_type() raises a plain ValueError
                # (not a Pyrogram RPC class) for IDs outside all known ranges.
                # "Peer id invalid: <id>" is a permanent condition — deactivate.
                err_str = str(e).lower()
                if "peer id invalid" in err_str or "peer_id_invalid" in err_str:
                    error_detail = f"PeerIdInvalid: {e}"
                    await _inc_stat(db, "total_failed")
                    from handlers.sync_groups import mark_membership_inactive

                    await mark_membership_inactive(chat_id, f"PeerIdInvalid(ValueError): {e}")
                    group_result = "inactive"
                    deactivated += 1
                else:
                    if send_attempted:
                        error_detail = f"ValueError: {e}"
                        print(f"  ⚠️  ValueError on {name}: {e} — counting as temporary failure")
                        await _inc_stat(db, "total_failed")
                        group_result = "failed"
                        failed += 1
                        consecutive_error_count += 1
                        await _set_consecutive_error_count(db, consecutive_error_count)
                    else:
                        error_detail = "Pre-send eligibility check failed (ValueError)"
                        group_result = "skipped"
                    if (
                        send_attempted
                        and consecutive_error_count >= PROMOTION_MAX_CONSECUTIVE_ERRORS
                    ):
                        next_cursor = i + 1
                        await db.state.update_one(
                            {"key": "promotion_group_cursor"},
                            {"$set": {"value": next_cursor}},
                            upsert=True,
                        )
                        await db.state.update_one(
                            {"key": "promotion_cycle_stats"},
                            {"$set": {"value": {
                                "successful": successful,
                                "failed": failed,
                                "skipped": skipped,
                                "deactivated": deactivated,
                            }}},
                            upsert=True,
                        )
                        await _trigger_error_pause(
                            db,
                            reason="Repeated temporary promotion errors (ValueError)",
                            consecutive_errors=consecutive_error_count,
                            pause_seconds=60,
                            bot=bot,
                            group_index=i + 1,
                            total_groups=total_groups,
                        )
                        cooldown_triggered = True
                        break

            except Exception as e:
                # Temporary (network, timeout, unknown) — do NOT deactivate.
                if send_attempted:
                    error_detail = f"{type(e).__name__}: {e}"
                    print(f"  ⚠️  Temporary error on {name}: {e} — counting as temporary failure")
                    await _inc_stat(db, "total_failed")
                    group_result = "failed"
                    failed += 1
                    consecutive_error_count += 1
                    await _set_consecutive_error_count(db, consecutive_error_count)
                else:
                    error_detail = f"Pre-send eligibility check failed ({type(e).__name__})"
                    group_result = "skipped"
                if (
                    send_attempted
                    and consecutive_error_count >= PROMOTION_MAX_CONSECUTIVE_ERRORS
                ):
                    next_cursor = i + 1
                    await db.state.update_one(
                        {"key": "promotion_group_cursor"},
                        {"$set": {"value": next_cursor}},
                        upsert=True,
                    )
                    await db.state.update_one(
                        {"key": "promotion_cycle_stats"},
                        {"$set": {"value": {
                            "successful": successful,
                            "failed": failed,
                            "skipped": skipped,
                            "deactivated": deactivated,
                        }}},
                        upsert=True,
                    )
                    await _trigger_error_pause(
                        db,
                        reason="Repeated temporary promotion errors",
                        consecutive_errors=consecutive_error_count,
                        pause_seconds=60,
                        bot=bot,
                        group_index=i + 1,
                        total_groups=total_groups,
                    )
                    cooldown_triggered = True
                    break

            # ── Per-group result ─────────────────────────────────────────────
            time_taken = asyncio.get_event_loop().time() - group_timer_start

            if group_result == "ok":
                status_emoji = "✅ Sent"
                label        = "Sent (1 msg)"
                successful  += 1
                await _set_consecutive_error_count(db, 0)
                consecutive_error_count = 0
            elif group_result == "skipped":
                status_emoji = "⏭ Skipped"
                label        = "Skipped (temporary)"
                skipped     += 1
            elif group_result == "inactive":
                status_emoji = "🚫 Deactivated"
                label        = "Deactivated (permanent error)"
            else:
                status_emoji = "❌ Failed"
                label        = "Failed (temporary)"

            if group_result == "skipped":
                log.info(
                    "Promotion group skipped account_id=%s chat_id=%s reason=%s",
                    account_id,
                    chat_id,
                    error_detail or "unspecified",
                )

            # Advance cursor and save cycle progress in state
            next_cursor = i + 1
            await db.state.update_one(
                {"key": "promotion_group_cursor"},
                {"$set": {"value": next_cursor}},
                upsert=True,
            )
            await db.state.update_one(
                {"key": "promotion_cycle_stats"},
                {"$set": {"value": {
                    "successful": successful,
                    "failed": failed,
                    "skipped": skipped,
                    "deactivated": deactivated,
                }}},
                upsert=True,
            )

            remaining_groups = total_groups - (i + 1)
            print(f"[{i + 1}/{total_groups}] {name} -> {label}")

            # ── Per-group debug notification ──────────────────────────────────
            if debug:
                lines = [
                    f"[{i + 1}/{total_groups}]",
                    f"Group: {name}",
                    f"ID: {chat_id}",
                    f"Result: {status_emoji}",
                ]
                if error_detail:
                    lines.append(f"Error: {error_detail}")
                lines.append(f"Time: {time_taken:.2f}s")
                lines.append("")
                lines.append(
                    f"✅ {successful} | ❌ {failed} | "
                    f"⏭ {skipped} | 🚫 {deactivated} | "
                    f"⏳ {remaining_groups} remaining"
                )
                await _notify(bot, "\n".join(lines))

            # Save to logs (always, regardless of debug mode)
            await _log_event(db, {
                "type": "group_result",
                "index": i + 1,
                "total": total_groups,
                "group_name": name,
                "chat_id": chat_id,
                "result": group_result,
                "error": error_detail,
                "time_taken": round(time_taken, 2),
            })

            # Conservative inter-group rate limit for promotions only.
            # This delay is intentionally placed only between actual promotion
            # sends, not between owner/debug notifications. It does not affect
            # the 10-minute cycle cadence logic at the end of the cycle.
            if _running.get(account_id, False) and i < total_groups - 1:
                wait_seconds = random.uniform(
                    PROMOTION_MIN_DELAY_SECONDS,
                    PROMOTION_MAX_DELAY_SECONDS,
                )
                print(
                    f"⏳ Inter-group rate limit: {wait_seconds:.1f}s before next promotion"
                )
                await asyncio.sleep(wait_seconds)

        if cooldown_triggered:
            print("⏳ Cooldown triggered — current cycle stopped safely before remaining groups")
            continue

        if not _running.get(account_id, False):
            break

        # ── End-of-cycle summary ─────────────────────────────────────────────
        # All groups in this cycle completed! Reset group cursor and cycle stats for the next cycle.
        await db.state.update_one(
            {"key": "promotion_group_cursor"},
            {"$set": {"value": 0}},
            upsert=True,
        )
        await db.state.delete_one({"key": "promotion_cycle_stats"})

        await _set_stat(db, "last_promotion_time",
                        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))

        # Skips and deactivations are not sending attempts and do not affect
        # the safety circuit-breaker denominator.
        failure_rate = _cycle_failure_rate(successful, failed)
        should_pause_for_failure_rate = _should_pause_for_failure_rate(
            total_groups, successful, failed
        )

        if should_pause_for_failure_rate:
            cycle_summary = {
                "timestamp": datetime.now(timezone.utc),
                "total_groups": total_groups,
                "successful": successful,
                "failed": failed,
                "skipped": skipped,
                "deactivated": deactivated,
                "failure_rate": failure_rate,
                "failure_rate_display": f"{failure_rate * 100:.2f}%",
                "reason": "Cycle failure rate exceeded threshold",
            }
            await _trigger_safety_pause(db, cycle_summary, bot)
            await _set_stat(db, "promotion_safety_last_cycle_failure_rate", failure_rate)
            await _set_stat(db, "promotion_safety_last_cycle_total_groups", total_groups)
            # The cycle is intentionally paused and must not continue sending. The
            # loop will remain stopped until the operator intervenes or the system is
            # reset; the existing cooldown logic is not used here to avoid altering
            # the established safety layering.
            _running[account_id] = False
            await db.state.update_one(
                {"key": "promotion_running"},
                {"$set": {"value": False}},
                upsert=True,
            )
            break

        # Advance the rotating index and persist it for the next cycle /
        # restart. Wraps via modulo when fetched at the top of the next cycle.
        next_idx = (cycle_msg_idx + 1) % len(messages)
        await _set_current_message_index(db, next_idx)

        # Vary cycle cadence while subtracting time already spent
        next_interval = random.uniform(
            PROMOTION_INTERVAL_SECONDS - PROMOTION_INTERVAL_VARIATION_SECONDS,
            PROMOTION_INTERVAL_SECONDS + PROMOTION_INTERVAL_VARIATION_SECONDS,
        )
        elapsed = asyncio.get_event_loop().time() - cycle_start
        remaining = max(0.0, next_interval - elapsed)

        next_cycle_min = int(remaining // 60)
        next_cycle_sec = int(remaining % 60)
        if next_cycle_min > 0:
            next_cycle_str = f"{next_cycle_min} Minutes {next_cycle_sec} Seconds"
        else:
            next_cycle_str = f"{next_cycle_sec} Seconds"

        print(
            f"\n📊 Cycle complete (message #{cycle_msg_idx + 1}/{len(messages)}):\n"
            f"   Total Groups : {total_groups}\n"
            f"   Successful   : {successful}\n"
            f"   Skipped      : {skipped}\n"
            f"   Failed       : {failed}\n"
            f"   Deactivated  : {deactivated}\n"
            f"   Next message : #{next_idx + 1}\n"
        )

        # ── End-of-cycle Telegram report (debug only) ─────────────────────────
        if debug:
            report_text = (
                "📊 Promotion Report\n\n"
                f"Total Groups: {total_groups}\n"
                f"Successful: {successful}\n"
                f"Failed: {failed}\n"
                f"Skipped: {skipped}\n"
                f"Deactivated: {deactivated}\n\n"
                f"Next Cycle: {next_cycle_str}"
            )
            await _notify(bot, report_text)

        # ── Save cycle report to MongoDB (always) ─────────────────────────────
        report_doc = {
            "timestamp": datetime.now(timezone.utc),
            "message_num": cycle_msg_idx + 1,
            "total_messages": len(messages),
            "total_groups": total_groups,
            "successful": successful,
            "failed": failed,
            "skipped": skipped,
            "deactivated": deactivated,
            "next_cycle_seconds": int(remaining),
        }
        try:
            await db.promotion_reports.insert_one(report_doc)
        except Exception as e:
            print(f"⚠️  Failed to save cycle report: {e}")

        await _log_event(db, {
            "type": "cycle_end",
            "message_num": cycle_msg_idx + 1,
            "total_groups": total_groups,
            "successful": successful,
            "failed": failed,
            "skipped": skipped,
            "deactivated": deactivated,
        })

        if _running.get(account_id, False) and remaining > 0:
            print(f"⏳ Next cycle in {remaining:.0f}s.")
            await asyncio.sleep(remaining)

    _running[account_id] = False
    print("🔴 Promotion Stopped")


# ── Public API ────────────────────────────────────────────────────────────────

def _resolve_account_id(account_id: int | None = None) -> int:
    if account_id is not None:
        return int(account_id)
    account_id = current_account_id()
    if account_id is None:
        from core.accounts import account_manager

        account_id = account_manager.selected_account_id
    if account_id is None:
        raise RuntimeError("No Telegram account is selected.")
    return int(account_id)


async def start_promotion(bot, account_id: int | None = None):
    account_id = _resolve_account_id(account_id)
    lock = _lifecycle_locks.setdefault(account_id, asyncio.Lock())
    async with lock:
        task = _tasks.get(account_id)
        if task is not None and not task.done():
            return False
        from core.accounts import account_manager

        client = account_manager.get_client(account_id)
        with account_context(account_id):
            from handlers.sync_groups import sync_joined_groups

            await sync_joined_groups(client=client, account_id=account_id)
            db = get_db(account_id)
            messages = await db.messages.find().to_list(100)
            if not messages:
                await _stop_for_missing_configuration(
                    db, account_id, "No configured messages for this account."
                )
                raise RuntimeError("No configured messages for this account.")
            groups = await db.groups.find().to_list(100)
            blacklisted = {
                item["chat_id"]
                for item in await db.blacklist.find({}, {"chat_id": 1}).to_list(None)
            }
            inactive = {
                item["chat_id"]
                for item in await db.inactive_groups.find({}, {"chat_id": 1}).to_list(None)
            }
            has_active_group = any(
                group.get("active") is not False
                and group["chat_id"] not in blacklisted
                and group["chat_id"] not in inactive
                for group in groups
            )
            if not has_active_group:
                await _stop_for_missing_configuration(
                    db,
                    account_id,
                    "No active, eligible groups are available for this account.",
                )
                raise RuntimeError(
                    "No active, eligible groups are available for this account."
                )
            await db.state.update_one(
                {"key": "promotion_running"},
                {"$set": {"value": True}},
                upsert=True,
            )
            _running[account_id] = True
            sync_task = _sync_tasks.get(account_id)
            if sync_task is None or sync_task.done():
                _sync_tasks[account_id] = asyncio.create_task(
                    _membership_sync_loop(account_id, client),
                    name=f"group-sync-{account_id}",
                )
            _tasks[account_id] = asyncio.create_task(
                _loop(bot, account_id, client),
                name=f"promotion-{account_id}",
            )
        return True


async def stop_promotion(
    account_id: int | None = None,
    preserve_state: bool = False,
):
    account_id = _resolve_account_id(account_id)
    lock = _lifecycle_locks.setdefault(account_id, asyncio.Lock())
    async with lock:
        _running[account_id] = False
        tasks = [task for task in (_tasks.get(account_id), _sync_tasks.get(account_id)) if task]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        _tasks.pop(account_id, None)
        _sync_tasks.pop(account_id, None)
        with account_context(account_id):
            db = get_db(account_id)
            await db.state.update_one(
                {"key": "promotion_running"},
                {"$set": {"value": False}},
                upsert=True,
            )
            if not preserve_state:
                await db.state.delete_many({
                    "key": {
                        "$in": [
                            "promotion_group_cursor",
                            "promotion_cycle_stats",
                            "promotion_continuous_runtime_seconds",
                            "promotion_continuous_runtime_active_since",
                            "promotion_rest_until",
                        ]
                    }
                })


def is_running(account_id: int | None = None) -> bool:
    account_id = _resolve_account_id(account_id)
    task = _tasks.get(account_id)
    return bool(_running.get(account_id, False) and task is not None and not task.done())


async def restore_state(bot, account_id: int | None = None):
    """Resume the promotion loop automatically if it was running before restart."""
    account_id = _resolve_account_id(account_id)
    with account_context(account_id):
        await _restore_account_state(bot, account_id)


async def _restore_account_state(bot, account_id: int):
    db = get_db(account_id)
    doc = await db.state.find_one({"key": "promotion_running"})
    if doc and doc.get("value"):
        if await _has_active_cooldown(db) or await _is_safety_pause_active(db):
            print("⏳ Active safety pause detected after restart — promotion remains paused")
            await start_promotion(bot, account_id)
            return
        print("🔄 Resuming promotion from previous session...")
        await start_promotion(bot, account_id)


async def shutdown() -> None:
    tasks = list(_tasks.items())
    sync_tasks = list(_sync_tasks.items())
    for account_id, task in tasks:
        _running[account_id] = False
        if not task.done():
            task.cancel()
    for _, task in sync_tasks:
        if not task.done():
            task.cancel()
    if tasks or sync_tasks:
        await asyncio.gather(
            *(task for _, task in tasks + sync_tasks),
            return_exceptions=True,
        )
    _tasks.clear()
    _sync_tasks.clear()
