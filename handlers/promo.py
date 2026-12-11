import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes, CommandHandler, CallbackQueryHandler
from config import is_admin
from handlers.admin import owner_only
from core import promotion
from core.accounts import account_manager
from database import get_db
from handlers.messages import _preview

_log = logging.getLogger(__name__)


# ── Commands ──────────────────────────────────────────────────────────────────

def _promo_button(text: str, action: str, account_id: int | None = None):
    callback_data = (
        f"promo:{action}:{account_id}" if account_id is not None
        else f"promo:{action}"
    )
    return InlineKeyboardButton(text, callback_data=callback_data)


async def _promotion_manager_content():
    records = await account_manager.list_accounts()
    if not records:
        return "🚀 Promotion Manager\n\nNo Telegram accounts are configured.", InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="acct:home")]
        ])
    lines = ["🚀 Promotion Manager", "", "Select an account:"]
    rows = []
    for record in records:
        account_id = int(record["account_id"])
        client = account_manager.clients.get(account_id)
        name = record.get("name") or record.get("first_name") or str(account_id)
        connection = "Connected" if client and client.is_connected else "Disconnected"
        state = "Running" if promotion.is_running(account_id) else "Stopped"
        lines.append(
            f"• {name} ({account_id}) — {connection}; Promotion {state}"
        )
        rows.append([_promo_button(
            f"{'✅' if client and client.is_connected else '⚠️'} {name} — {state}",
            "select",
            account_id,
        )])
    rows.append([InlineKeyboardButton("⬅️ Main Menu", callback_data="acct:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _show_promotion_manager(update_or_query, edit: bool = False):
    text, keyboard = await _promotion_manager_content()
    if edit:
        await update_or_query.edit_message_text(text, reply_markup=keyboard)
    else:
        await update_or_query.reply_text(text, reply_markup=keyboard)


async def _promotion_dashboard(account_id: int, name: str) -> tuple[str, InlineKeyboardMarkup]:
    db = get_db(account_id)
    groups = await db.groups.find().sort("title", 1).to_list(100)
    messages = await db.messages.find().sort("_id", 1).to_list(100)
    state_doc = await db.state.find_one({"key": "current_message_index"})
    message_index = int((state_doc or {}).get("value", 0) or 0)
    debug_doc = await db.state.find_one({"key": "debug_mode"})
    latest = await db.promotion_reports.find_one(sort=[("_id", -1)])
    client = account_manager.clients.get(account_id)
    connection = "Connected" if client and client.is_connected else "Disconnected"
    status = "Running" if promotion.is_running(account_id) else "Stopped"
    debug_enabled = bool(debug_doc and debug_doc.get("value"))
    lines = [
        f"🚀 Promotion — {name} ({account_id})",
        f"Connection: {connection}",
        f"Status: {status}",
        f"Groups: {len(groups)}",
        f"Saved messages: {len(messages)}",
        f"Next message index: {message_index + 1}",
        f"Debug notifications: {'On' if debug_enabled else 'Off'}",
        "",
        "Synced groups:",
    ]
    lines.extend(
        f"• {group.get('title') or group.get('chat_id')} ({group.get('chat_id')})"
        for group in groups[:10]
    )
    if len(groups) > 10:
        lines.append(f"• …and {len(groups) - 10} more")
    if not groups:
        lines.append("• None synced for this account")
    lines.extend(["", "Saved messages:"])
    lines.extend(f"• {_preview(message)}" for message in messages[:10])
    if len(messages) > 10:
        lines.append(f"• …and {len(messages) - 10} more")
    if not messages:
        lines.append("• None saved for this account")
    if latest:
        timestamp = latest.get("timestamp")
        if hasattr(timestamp, "strftime"):
            lines.extend(["", f"Last cycle: {timestamp.strftime('%Y-%m-%d %H:%M UTC')}"])
            lines.append(
                f"Results: {latest.get('successful', 0)} successful, "
                f"{latest.get('failed', 0)} failed, {latest.get('skipped', 0)} skipped, "
                f"{latest.get('deactivated', 0)} deactivated"
            )
        if latest.get("error"):
            lines.append(f"Last error: {latest['error']}")
        if latest.get("next_cycle_seconds") is not None:
            lines.append(f"Next cycle in: {latest['next_cycle_seconds']} seconds")

    action = "stop" if promotion.is_running(account_id) else "start"
    action_label = "⏹ Stop Promotion" if action == "stop" else "▶️ Start Promotion"
    return "\n".join(lines), InlineKeyboardMarkup([
        [_promo_button(action_label, action, account_id)],
        [_promo_button("🔄 View Status", "status", account_id)],
        [
            _promo_button("📋 View Logs", "logs", account_id),
            _promo_button("📊 View Reports", "reports", account_id),
        ],
        [_promo_button(
            f"🔔 Debug notifications: {'On' if debug_enabled else 'Off'}",
            "debug",
            account_id,
        )],
        [_promo_button("⬅️ Back to accounts", "manager")],
    ])


@owner_only
async def cmd_startpromo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _show_promotion_manager(update.message)


@owner_only
async def cmd_stoppromo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _show_promotion_manager(update.message)


async def callback_promotion(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    if not update.effective_user or not is_admin(update.effective_user.id):
        await query.answer("Only the bot owner can manage Promotion.", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) < 2 or parts[0] != "promo":
        await query.answer("Invalid Promotion action.", show_alert=True)
        return
    action = parts[1]
    if action == "manager":
        await query.answer()
        await _show_promotion_manager(query, edit=True)
        return
    if len(parts) != 3:
        await query.answer("Invalid Promotion account action.", show_alert=True)
        return
    try:
        account_id = int(parts[2])
    except ValueError:
        await query.answer("Invalid account identifier.", show_alert=True)
        return
    records = await account_manager.list_accounts()
    record = next(
        (item for item in records if int(item["account_id"]) == account_id),
        None,
    )
    if not record:
        await query.answer("This account is no longer available.", show_alert=True)
        await _show_promotion_manager(query, edit=True)
        return
    name = record.get("name") or str(account_id)
    if action in {"start", "stop"}:
        try:
            account_manager.get_client(account_id)
            if action == "start":
                started = await promotion.start_promotion(context.bot, account_id)
                notice = (
                    "Promotion started."
                    if started else "Promotion is already running."
                )
            else:
                await promotion.stop_promotion(account_id)
                notice = "Promotion stopped."
        except Exception as exc:
            _log.exception("Promotion %s failed for account %s.", action, account_id)
            notice = f"Promotion {action} failed: {exc}"
        text, keyboard = await _promotion_dashboard(account_id, name)
        await query.answer(notice[:180], show_alert=True)
        await query.edit_message_text(f"{notice}\n\n{text}", reply_markup=keyboard)
        return
    if action == "select":
        await query.answer()
        text, keyboard = await _promotion_dashboard(account_id, name)
        await query.edit_message_text(text, reply_markup=keyboard)
    elif action == "status":
        await query.answer()
        text, keyboard = await _promotion_dashboard(account_id, name)
        await query.edit_message_text(text, reply_markup=keyboard)
    elif action == "debug":
        db = get_db(account_id)
        current = await db.state.find_one({"key": "debug_mode"})
        enabled = not bool(current and current.get("value"))
        await db.state.update_one(
            {"key": "debug_mode"},
            {"$set": {"value": enabled}},
            upsert=True,
        )
        await query.answer(
            f"Promotion debug notifications {'enabled' if enabled else 'disabled'}.",
            show_alert=True,
        )
        text, keyboard = await _promotion_dashboard(account_id, name)
        await query.edit_message_text(text, reply_markup=keyboard)
    elif action == "logs":
        db = get_db(account_id)
        events = await db.promotion_logs.find().sort("_id", -1).limit(30).to_list(30)
        lines = [f"📋 Promotion Logs — {name} ({account_id})"]
        if not events:
            lines.append("No logs for this account.")
        for event in reversed(events):
            timestamp = event.get("timestamp")
            when = timestamp.strftime("%H:%M:%S") if hasattr(timestamp, "strftime") else "?"
            detail = event.get("error") or event.get("reason") or event.get("type", "")
            lines.append(f"[{when}] {detail}")
        await query.answer()
        await query.edit_message_text(
            "\n".join(lines)[:4000],
            reply_markup=InlineKeyboardMarkup([
                [_promo_button("⬅️ Back to dashboard", "status", account_id)],
                [_promo_button("⬅️ Back to accounts", "manager")],
            ]),
        )
    elif action == "reports":
        db = get_db(account_id)
        report = await db.promotion_reports.find_one(sort=[("_id", -1)])
        if report:
            timestamp = report.get("timestamp")
            when = timestamp.strftime("%Y-%m-%d %H:%M UTC") if hasattr(timestamp, "strftime") else "Unknown"
            text = (
                f"📊 Promotion Report — {name} ({account_id})\n\n"
                f"Time: {when}\n"
                f"Groups processed: {report.get('total_groups', 0)}\n"
                f"Successful: {report.get('successful', 0)}\n"
                f"Failed: {report.get('failed', 0)}\n"
                f"Skipped: {report.get('skipped', 0)}\n"
                f"Deactivated: {report.get('deactivated', 0)}"
            )
            if report.get("error"):
                text += f"\nError: {report['error']}"
            if report.get("next_cycle_seconds") is not None:
                text += f"\nNext cycle in: {report['next_cycle_seconds']} seconds"
        else:
            text = f"📊 Promotion Report — {name} ({account_id})\n\nNo reports for this account."
        await query.answer()
        await query.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup([
                [_promo_button("⬅️ Back to dashboard", "status", account_id)],
                [_promo_button("⬅️ Back to accounts", "manager")],
            ]),
        )
    else:
        await query.answer("Unknown Promotion action.", show_alert=True)


@owner_only
async def cmd_debugpromo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggle debug mode on/off. State persists in MongoDB across restarts."""
    db = get_db()
    doc = await db.state.find_one({"key": "debug_mode"})
    current = bool(doc and doc.get("value"))
    new_val = not current

    await db.state.update_one(
        {"key": "debug_mode"},
        {"$set": {"value": new_val}},
        upsert=True,
    )

    if new_val:
        text = (
            "🟢 Debug Mode Enabled ✅\n\n"
            "You will now receive live promotion updates:\n"
            "• Cycle start notification\n"
            "• Per-group result with ID, status, error, time taken & running counters\n"
            "• FloodWait / SlowmodeWait alerts\n"
            "• Full end-of-cycle summary report\n\n"
            "🛡 Safety Status\n"
            "Failure Rate Protection: ACTIVE\n"
            "Threshold: 50%\n"
            "Status: MONITORING"
        )
    else:
        text = (
            "🔴 Debug Mode Disabled ❌\n\n"
            "Promotion will run silently.\n"
            "Reports and logs are still saved to MongoDB.\n"
            "Use /lastreport or /logs to check results.\n\n"
            "🛡 Safety Status\n"
            "Failure Rate Protection: ACTIVE\n"
            "Threshold: 50%\n"
            "Status: MONITORING"
        )

    await update.message.reply_text(text)


@owner_only
async def cmd_lastreport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the most recent promotion cycle report for every account."""
    records = await account_manager.list_accounts()
    if not records:
        await update.message.reply_text("No Telegram accounts are configured.")
        return

    lines = ["📊 Latest Promotion Report by Account\n"]
    for record in records:
        account_id = int(record["account_id"])
        name = record.get("name") or record.get("first_name") or str(account_id)
        db = get_db(account_id)
        doc = await db.promotion_reports.find_one(sort=[("_id", -1)])
        lines.append(f"{name} ({account_id}):")
        if not doc:
            lines.append("No promotion cycle report yet.\n")
            continue

        ts = doc.get("timestamp")
        ts_str = ts.strftime("%Y-%m-%d %H:%M UTC") if hasattr(ts, "strftime") else str(ts or "Unknown")
        lines.append(f"Time: {ts_str}")
        if doc.get("error"):
            lines.append(f"Status: {doc.get('status', 'failed')} — {doc['error']}")
        else:
            next_sec = int(doc.get("next_cycle_seconds", 0) or 0)
            next_min, next_s = divmod(next_sec, 60)
            next_str = (
                f"{next_min} Minutes {next_s} Seconds"
                if next_min > 0 else f"{next_s} Seconds"
            )
            lines.extend([
                f"Message: #{doc.get('message_num', '?')}/{doc.get('total_messages', '?')}",
                f"Groups processed: {doc.get('total_groups', 0)}",
                f"Successful: {doc.get('successful', 0)}",
                f"Failed: {doc.get('failed', 0)}",
                f"Skipped: {doc.get('skipped', 0)}",
                f"Deactivated: {doc.get('deactivated', 0)}",
                f"Next cycle: {next_str}",
            ])
        lines.append("")

    await update.message.reply_text("\n".join(lines).strip())


@owner_only
async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Display the last 30 promotion events for every account."""
    records = await account_manager.list_accounts()
    if not records:
        await update.message.reply_text("No Telegram accounts are configured.")
        return

    lines = ["📋 Latest Promotion Events by Account\n"]
    found_events = False
    for record in records:
        account_id = int(record["account_id"])
        name = record.get("name") or record.get("first_name") or str(account_id)
        db = get_db(account_id)
        events = await (
            db.promotion_logs.find()
            .sort("_id", -1)
            .limit(30)
            .to_list(30)
        )
        lines.append(f"{name} ({account_id}):")
        if not events:
            lines.append("No promotion logs yet.\n")
            continue
        found_events = True

        for ev in reversed(events):
            ts = ev.get("timestamp")
            ts_str = ts.strftime("%H:%M:%S") if hasattr(ts, "strftime") else "?"
            etype = ev.get("type", "")
            if etype == "cycle_start":
                lines.append(
                    f"[{ts_str}] 🚀 Cycle Started — "
                    f"Msg #{ev.get('message_num', '?')}, "
                    f"{ev.get('total_groups', 0)} groups"
                )
            elif etype == "cycle_end":
                lines.append(
                    f"[{ts_str}] 📊 Cycle Done — "
                    f"✅{ev.get('successful', 0)} "
                    f"❌{ev.get('failed', 0)} "
                    f"⏭{ev.get('skipped', 0)} "
                    f"🚫{ev.get('deactivated', 0)}"
                )
            elif etype == "group_result":
                result = ev.get("result", "")
                icon = {"ok": "✅", "skipped": "⏭", "inactive": "🚫"}.get(result, "❌")
                entry = (
                    f"[{ts_str}] {icon} [{ev.get('index', '?')}/{ev.get('total', '?')}] "
                    f"{ev.get('group_name', str(ev.get('chat_id', '?')))}"
                )
                if ev.get("error"):
                    entry += f"\n        ↳ {ev['error']}"
                lines.append(entry)
            elif etype in {"configuration_error", "worker_error"}:
                lines.append(f"[{ts_str}] ❌ {ev.get('error', 'Promotion error')}")
            elif etype == "flood_wait":
                wait_s = ev.get("telegram_wait_seconds", ev.get("flood_wait_seconds", "?"))
                tot_s = ev.get("cooldown_seconds", "?")
                lines.append(
                    f"[{ts_str}] 🚨 FloodWait — Wait: {wait_s}s "
                    f"(Cooldown: {tot_s}s)"
                )
            elif etype == "error_pause":
                lines.append(
                    f"[{ts_str}] ⚠️ Error pause — "
                    f"{ev.get('reason', 'Temporary error')} "
                    f"({ev.get('cooldown_seconds', 0)}s)"
                )
            else:
                lines.append(f"[{ts_str}] {etype}")
        lines.append("")

    text = "\n".join(lines)
    if len(text) > 4000:
        text = "…(truncated)\n" + text[-4000:]

    if not found_events:
        text = text.strip()
    await update.message.reply_text(text)


# ── Registration ──────────────────────────────────────────────────────────────

def register(app):
    app.add_handler(CommandHandler("startpromo",  cmd_startpromo))
    app.add_handler(CommandHandler("stoppromo",   cmd_stoppromo))
    app.add_handler(CommandHandler("debugpromo",  cmd_debugpromo))
    app.add_handler(CommandHandler("lastreport",  cmd_lastreport))
    app.add_handler(CommandHandler("logs",        cmd_logs))
    app.add_handler(CallbackQueryHandler(callback_promotion, pattern=r"^promo:"))
