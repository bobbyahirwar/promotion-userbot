import asyncio
import os
import unittest
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.update({
    "BOT_TOKEN": "123:validation-token",
    "API_ID": "1",
    "API_HASH": "validation-hash",
    "SESSION_STRING": "",
    "OWNER_ID": "1",
    "MONGO_URI": "mongodb://127.0.0.1:27017/promotionbot",
})

try:
    asyncio.get_running_loop()
    _IMPORT_LOOP = None
except RuntimeError:
    _IMPORT_LOOP = asyncio.new_event_loop()
    asyncio.set_event_loop(_IMPORT_LOOP)

from core.account_context import account_context, current_account_id
from database import AccountDatabase
from pyrogram.enums import ChatMemberStatus

from core import promotion
from handlers import promo as promo_handlers
from handlers import sync_groups

if _IMPORT_LOOP:
    _IMPORT_LOOP.close()
    asyncio.set_event_loop(None)


class _Cursor:
    def __init__(self, documents):
        self.documents = list(documents)

    def sort(self, *_args):
        return self

    def limit(self, _count):
        return self

    async def to_list(self, length):
        return self.documents if length is None else self.documents[:length]


class _Collection:
    def __init__(self):
        self.documents = []

    @staticmethod
    def _matches(document, query):
        for key, value in query.items():
            if key == "$and":
                if not all(_Collection._matches(document, item) for item in value):
                    return False
            elif isinstance(value, dict) and "$in" in value:
                if document.get(key) not in value["$in"]:
                    return False
            elif document.get(key) != value:
                return False
        return True

    async def find_one(self, query=None, **_kwargs):
        return next(
            (doc.copy() for doc in self.documents if self._matches(doc, query or {})),
            None,
        )

    def find(self, query=None, *_args, **_kwargs):
        return _Cursor([
            doc.copy() for doc in self.documents
            if self._matches(doc, query or {})
        ])

    async def update_one(self, query, update, upsert=False, **_kwargs):
        for doc in self.documents:
            if self._matches(doc, query):
                doc.update(update.get("$set", {}))
                for key in update.get("$unset", {}):
                    doc.pop(key, None)
                return SimpleNamespace(matched_count=1, upserted_id=None)
        if not upsert:
            return SimpleNamespace(matched_count=0, upserted_id=None)
        doc = {key: value for key, value in query.items() if not key.startswith("$")}
        doc.update(update.get("$setOnInsert", {}))
        doc.update(update.get("$set", {}))
        doc["_id"] = len(self.documents) + 1
        self.documents.append(doc)
        return SimpleNamespace(matched_count=0, upserted_id=doc["_id"])

    async def delete_one(self, query, **_kwargs):
        for index, doc in enumerate(self.documents):
            if self._matches(doc, query):
                self.documents.pop(index)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def delete_many(self, query, **_kwargs):
        before = len(self.documents)
        self.documents[:] = [
            doc for doc in self.documents if not self._matches(doc, query)
        ]
        return SimpleNamespace(deleted_count=before - len(self.documents))

    async def update_many(self, query, update, **_kwargs):
        count = 0
        for doc in self.documents:
            if self._matches(doc, query):
                doc.update(update.get("$set", {}))
                count += 1
        return SimpleNamespace(matched_count=count)


class _Database:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, _Collection())


class _Dialogs:
    def __init__(self, chats):
        self.chats = chats

    async def get_dialogs(self):
        for chat in self.chats:
            yield SimpleNamespace(chat=chat)


class GroupSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.raw = _Database()

        def scoped_db(account_id=None):
            return AccountDatabase(
                self.raw,
                account_id if account_id is not None else current_account_id(),
            )

        self.sync_db_patch = patch("handlers.sync_groups.get_db", side_effect=scoped_db)
        self.inactive_db_patch = patch(
            "handlers.inactive_groups.get_db", side_effect=scoped_db
        )
        self.sync_db_patch.start()
        self.inactive_db_patch.start()

    async def asyncTearDown(self):
        self.sync_db_patch.stop()
        self.inactive_db_patch.stop()

    async def test_sync_and_departure_are_isolated_for_same_chat_id(self):
        chat = SimpleNamespace(
            id=-10055,
            type=sync_groups.ChatType.SUPERGROUP,
            title="Shared group",
            username=None,
        )
        with patch("handlers.sync_groups.userbot", _Dialogs([chat])):
            with account_context(101):
                await sync_groups.sync_joined_groups()
            with account_context(202):
                await sync_groups.sync_joined_groups()

        groups = self.raw["account_groups"].documents
        self.assertEqual(
            {(doc["account_id"], doc["chat_id"]) for doc in groups},
            {(101, -10055), (202, -10055)},
        )
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(doc["promotion_authorized"] is True for doc in groups))
        self.assertTrue(all(doc["membership_status"] == "member" for doc in groups))

        with account_context(101):
            await AccountDatabase(self.raw, 101).groups.update_one(
                {"chat_id": -10055},
                {"$set": {"promotion_authorized": False}},
            )
        with patch("handlers.sync_groups.userbot", _Dialogs([chat])):
            with account_context(101):
                await sync_groups.sync_joined_groups()
        groups = self.raw["account_groups"].documents
        self.assertEqual(len(groups), 2)
        self.assertTrue(
            (await AccountDatabase(self.raw, 101).groups.find_one(
                {"chat_id": -10055}
            ))["promotion_authorized"]
        )

        with patch("handlers.sync_groups.userbot", _Dialogs([])):
            with account_context(101):
                await sync_groups.sync_joined_groups()

        one = await AccountDatabase(self.raw, 101).groups.find_one({"chat_id": -10055})
        two = await AccountDatabase(self.raw, 202).groups.find_one({"chat_id": -10055})
        self.assertFalse(one["active"])
        self.assertEqual(one["membership_status"], "left")
        self.assertTrue(two["active"])
        self.assertIsNotNone(
            await AccountDatabase(self.raw, 101).inactive_groups.find_one(
                {"chat_id": -10055}
            )
        )
        self.assertIsNone(
            await AccountDatabase(self.raw, 202).inactive_groups.find_one(
                {"chat_id": -10055}
            )
        )

        with patch("handlers.sync_groups.userbot", _Dialogs([chat])):
            with account_context(101):
                _, _, _, _, reactivated = await sync_groups.sync_joined_groups()
        self.assertEqual(reactivated, 1)
        self.assertTrue(
            (await AccountDatabase(self.raw, 101).groups.find_one(
                {"chat_id": -10055}
            ))["active"]
        )

    async def test_membership_update_and_send_eligibility_are_account_scoped(self):
        for account_id in (101, 202):
            with account_context(account_id):
                await sync_groups._store_joined_group(
                    SimpleNamespace(id=-10077, title="Group", username=None)
                )

        class _Client:
            def add_handler(self, handler):
                self.handler = handler

        client = _Client()
        sync_groups.register_membership_updates(client, 101)
        event = SimpleNamespace(
            new_chat_member=SimpleNamespace(
                user=SimpleNamespace(id=101),
                status=ChatMemberStatus.BANNED,
            ),
            chat=SimpleNamespace(
                id=-10077,
                type=sync_groups.ChatType.SUPERGROUP,
            ),
        )
        await client.handler.callback(client, event)

        one = await AccountDatabase(self.raw, 101).groups.find_one({"chat_id": -10077})
        two = await AccountDatabase(self.raw, 202).groups.find_one({"chat_id": -10077})
        self.assertFalse(one["active"])
        self.assertEqual(one["membership_status"], "banned")
        self.assertTrue(two["active"])

        class _Userbot:
            async def get_chat(self, _chat_id):
                return SimpleNamespace(
                    type=sync_groups.ChatType.SUPERGROUP,
                    permissions=None,
                )

            async def get_chat_member(self, _chat_id, _account_id):
                return SimpleNamespace(
                    status=ChatMemberStatus.MEMBER,
                    can_send_messages=None,
                    can_post_messages=None,
                )

        with account_context(101):
            await sync_groups._store_joined_group(
                SimpleNamespace(id=-10077, title="Group", username=None)
            )
        with (
            account_context(101),
        ):
            result = await promotion._check_group_eligibility(
                AccountDatabase(self.raw, 101),
                {"chat_id": -10077},
                101,
                _Userbot(),
            )
        self.assertEqual(result[0], "eligible")

        class _ReadOnlyUserbot(_Userbot):
            async def get_chat_member(self, _chat_id, _account_id):
                return SimpleNamespace(
                    status=ChatMemberStatus.MEMBER,
                    can_send_messages=False,
                    can_post_messages=None,
                )

        with (
            account_context(101),
        ):
            result = await promotion._check_group_eligibility(
                AccountDatabase(self.raw, 101),
                {"chat_id": -10077},
                101,
                _ReadOnlyUserbot(),
            )
        self.assertEqual(result[0], "skipped")
        self.assertTrue(
            (await AccountDatabase(self.raw, 101).groups.find_one(
                {"chat_id": -10077}
            ))["active"]
        )

        with account_context(101):
            await AccountDatabase(self.raw, 101).state.update_one(
                {"key": "promotion_slowmode_until:-10077"},
                {"$set": {"value": datetime.now(timezone.utc) + timedelta(seconds=30)}},
                upsert=True,
            )
        with (
            account_context(101),
        ):
            result = await promotion._check_group_eligibility(
                AccountDatabase(self.raw, 101),
                {"chat_id": -10077},
                101,
                _Userbot(),
            )
        self.assertEqual(result, ("skipped", "Slowmode cooldown is active"))

        with account_context(101):
            await AccountDatabase(self.raw, 101).state.update_one(
                {"key": "promotion_slowmode_until:-10077"},
                {"$set": {"value": datetime.now(timezone.utc) - timedelta(seconds=1)}},
            )

        class _FakeFloodWait(Exception):
            value = 45

        class _FloodingUserbot(_Userbot):
            async def get_chat(self, _chat_id):
                raise _FakeFloodWait()

        with (
            patch("core.promotion.FloodWait", _FakeFloodWait),
            account_context(101),
        ):
            with self.assertRaises(_FakeFloodWait):
                await promotion._check_group_eligibility(
                    AccountDatabase(self.raw, 101),
                    {"chat_id": -10077},
                    101,
                    _FloodingUserbot(),
                )
        self.assertTrue(
            (await AccountDatabase(self.raw, 101).groups.find_one(
                {"chat_id": -10077}
            ))["active"]
        )

        with account_context(202):
            await AccountDatabase(self.raw, 202).groups.update_one(
                {"chat_id": -10077},
                {"$set": {"promotion_authorized": False}},
            )
        with (
            account_context(202),
        ):
            result = await promotion._check_group_eligibility(
                AccountDatabase(self.raw, 202),
                {"chat_id": -10077},
                202,
                _Userbot(),
            )
        self.assertEqual(result[0], "eligible")

    async def test_promotion_start_stop_does_not_create_duplicate_account_tasks(self):
        state = SimpleNamespace(
            update_one=AsyncMock(),
            delete_many=AsyncMock(),
        )
        databases = {
            account_id: SimpleNamespace(
                state=SimpleNamespace(
                    update_one=AsyncMock(),
                    delete_many=AsyncMock(),
                ),
                messages=SimpleNamespace(find=lambda: _Cursor([{"type": "text"}])),
                groups=SimpleNamespace(find=lambda: _Cursor([{"chat_id": -1001}])),
                blacklist=SimpleNamespace(find=lambda *_args: _Cursor([])),
                inactive_groups=SimpleNamespace(find=lambda *_args: _Cursor([])),
            )
            for account_id in (101, 202)
        }
        waiting = asyncio.Event()
        clients = {101: object(), 202: object()}
        worker_starts = []
        sync_starts = AsyncMock()

        async def wait_for_stop(*args):
            worker_starts.append(args)
            await waiting.wait()

        with (
            patch(
                "core.promotion.get_db",
                side_effect=lambda account_id=None: databases[account_id],
            ),
            patch(
                "core.accounts.account_manager.get_client",
                side_effect=clients.__getitem__,
            ),
            patch(
                "handlers.sync_groups.sync_joined_groups",
                new=sync_starts,
            ),
            patch.object(promotion, "_loop", new=wait_for_stop),
            patch.object(promotion, "_membership_sync_loop", new=wait_for_stop),
        ):
            self.assertTrue(await promotion.start_promotion(object(), 101))
            first_task = promotion._tasks[101]
            self.assertFalse(await promotion.start_promotion(object(), 101))
            self.assertIs(promotion._tasks[101], first_task)
            self.assertTrue(await promotion.start_promotion(object(), 202))
            second_task = promotion._tasks[202]
            self.assertIsNot(first_task, second_task)

            await asyncio.sleep(0)
            self.assertEqual(
                {(args[1], args[2]) for args in worker_starts if len(args) == 3},
                {(101, clients[101]), (202, clients[202])},
            )
            self.assertEqual(
                {
                    (call.kwargs["account_id"], call.kwargs["client"])
                    for call in sync_starts.await_args_list
                },
                {(101, clients[101]), (202, clients[202])},
            )

            await promotion.stop_promotion(101)
            self.assertFalse(promotion.is_running(101))
            self.assertTrue(promotion.is_running(202))
            await promotion.stop_promotion(202)
            self.assertFalse(promotion.is_running(202))
            self.assertNotIn(101, promotion._sync_tasks)
            self.assertNotIn(202, promotion._sync_tasks)

    async def test_send_uses_the_client_passed_for_each_account(self):
        shreya = SimpleNamespace(send_message=AsyncMock())
        reporter = SimpleNamespace(send_message=AsyncMock())

        with patch("core.promotion.PROMOTION_DECORATIVE_VARIATION", False):
            await promotion._send_one(
                shreya, object(), -1001, {"type": "text", "text": "first"}
            )
            await promotion._send_one(
                reporter, object(), -1002, {"type": "text", "text": "second"}
            )

        shreya.send_message.assert_awaited_once_with(-1001, "first")
        reporter.send_message.assert_awaited_once_with(-1002, "second")

    async def test_worker_failure_is_recorded_without_stopping_other_account(self):
        state_101 = SimpleNamespace(update_one=AsyncMock())
        reports_101 = SimpleNamespace(insert_one=AsyncMock())
        dbs = {
            101: SimpleNamespace(state=state_101, promotion_reports=reports_101),
            202: SimpleNamespace(state=SimpleNamespace(update_one=AsyncMock())),
        }
        continue_other = asyncio.Event()

        async def run_account(_bot, account_id, _client):
            if account_id == 101:
                raise RuntimeError("account-specific send failure")
            await continue_other.wait()

        with (
            patch("core.promotion._run_account_loop", side_effect=run_account),
            patch("core.promotion.get_db", side_effect=dbs.__getitem__),
            patch("core.promotion._log_event", new=AsyncMock()) as log_event,
        ):
            promotion._running[101] = True
            promotion._running[202] = True
            failed_task = asyncio.create_task(promotion._loop(object(), 101, object()))
            other_task = asyncio.create_task(promotion._loop(object(), 202, object()))
            await failed_task
            self.assertFalse(promotion._running[101])
            self.assertTrue(promotion._running[202])
            reports_101.insert_one.assert_awaited_once()
            self.assertIn(
                "account-specific send failure",
                reports_101.insert_one.await_args.args[0]["error"],
            )
            self.assertEqual(
                log_event.await_args.args[1]["type"],
                "worker_error",
            )
            continue_other.set()
            await other_task

    async def test_reports_and_logs_are_displayed_separately_per_account(self):
        data = {
            101: {
                "promotion_reports": SimpleNamespace(
                    find_one=AsyncMock(return_value={
                        "timestamp": datetime.now(timezone.utc),
                        "total_groups": 3,
                        "successful": 2,
                        "failed": 1,
                        "skipped": 0,
                        "deactivated": 0,
                        "message_num": 1,
                        "total_messages": 2,
                        "next_cycle_seconds": 300,
                    })
                ),
                "promotion_logs": SimpleNamespace(
                    find=lambda: _Cursor([{
                        "type": "group_result",
                        "timestamp": datetime.now(timezone.utc),
                        "result": "ok",
                        "group_name": "Shreya group",
                        "index": 1,
                        "total": 1,
                    }])
                ),
            },
            202: {
                "promotion_reports": SimpleNamespace(
                    find_one=AsyncMock(return_value={
                        "timestamp": datetime.now(timezone.utc),
                        "total_groups": 4,
                        "successful": 1,
                        "failed": 0,
                        "skipped": 2,
                        "deactivated": 1,
                        "message_num": 2,
                        "total_messages": 3,
                        "next_cycle_seconds": 600,
                    })
                ),
                "promotion_logs": SimpleNamespace(
                    find=lambda: _Cursor([{
                        "type": "group_result",
                        "timestamp": datetime.now(timezone.utc),
                        "result": "skipped",
                        "group_name": "Reporter group",
                        "index": 2,
                        "total": 4,
                    }])
                ),
            },
        }
        records = [
            {"account_id": 101, "name": "Shreya"},
            {"account_id": 202, "name": "Reporter"},
        ]
        reply_text = AsyncMock()
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            message=SimpleNamespace(reply_text=reply_text),
        )
        with (
            patch.object(
                promo_handlers.account_manager,
                "list_accounts",
                new=AsyncMock(return_value=records),
            ),
            patch(
                "handlers.promo.get_db",
                side_effect=lambda account_id: SimpleNamespace(**data[account_id]),
            ),
        ):
            await promo_handlers.cmd_lastreport(update, SimpleNamespace())
            report_text = reply_text.await_args.args[0]
            self.assertIn("Shreya (101)", report_text)
            self.assertIn("Groups processed: 3", report_text)
            self.assertIn("Successful: 2", report_text)
            self.assertIn("Reporter (202)", report_text)
            self.assertIn("Groups processed: 4", report_text)
            self.assertIn("Skipped: 2", report_text)

            reply_text.reset_mock()
            await promo_handlers.cmd_logs(update, SimpleNamespace())
            logs_text = reply_text.await_args.args[0]
            self.assertIn("Shreya group", logs_text)
            self.assertIn("Reporter group", logs_text)


class PromotionSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.raw = _Database()

    async def _run_cycle(
        self,
        group_results,
        duplicate_chat_ids=(),
        initial_cursor=0,
        initial_stats=None,
    ):
        account_id = 101
        chat_ids = list(group_results)
        db = AccountDatabase(self.raw, account_id)
        self.raw["account_messages"].documents.append({
            "account_id": account_id,
            "type": "text",
            "text": "private message contents",
        })
        self.raw["account_groups"].documents.extend(
            {"account_id": account_id, "chat_id": chat_id}
            for chat_id in chat_ids
        )
        self.raw["account_groups"].documents.extend(
            {"account_id": account_id, "chat_id": chat_id}
            for chat_id in duplicate_chat_ids
        )
        if initial_cursor:
            await db.state.update_one(
                {"key": "promotion_group_cursor"},
                {"$set": {"value": initial_cursor}},
                upsert=True,
            )
            await db.state.update_one(
                {"key": "promotion_cycle_stats"},
                {"$set": {"value": initial_stats}},
                upsert=True,
            )

        events = []
        client = SimpleNamespace(
            get_chat=AsyncMock(
                side_effect=lambda chat_id: SimpleNamespace(title=str(chat_id))
            )
        )

        async def check_eligibility(_db, group, _account_id, _client):
            result = group_results[group["chat_id"]]
            if result == "eligibility_error":
                raise RuntimeError("private message contents must not be logged")
            if result in {"successful", "failed"}:
                return "eligible", ""
            if result == "skipped":
                return "skipped", "Account lacks posting permissions"
            return "inactive", "PeerIdInvalid"

        async def send(_client, _bot, chat_id, _message, _variations):
            if group_results[chat_id] == "failed":
                raise RuntimeError("simulated Telegram send failure")

        async def stop_after_cycle(_db, _index):
            promotion._running[account_id] = False

        async def log_event(_db, event):
            events.append(event.copy())

        patches = (
            patch("core.promotion.get_db", return_value=db),
            patch("core.promotion._start_continuous_runtime", new=AsyncMock()),
            patch("core.promotion._get_promotion_rest_until", new=AsyncMock(return_value=None)),
            patch("core.promotion._get_continuous_runtime_seconds", new=AsyncMock(return_value=0)),
            patch("core.promotion._get_long_floodwait_resume_until", new=AsyncMock(return_value=None)),
            patch("core.promotion._has_active_cooldown", new=AsyncMock(return_value=False)),
            patch("core.promotion._is_debug_mode", new=AsyncMock(return_value=False)),
            patch("core.promotion._get_consecutive_error_count", new=AsyncMock(return_value=0)),
            patch("core.promotion._get_current_message_index", new=AsyncMock(return_value=0)),
            patch("core.promotion._set_current_message_index", side_effect=stop_after_cycle),
            patch("core.promotion._set_consecutive_error_count", new=AsyncMock()),
            patch("core.promotion._check_group_eligibility", side_effect=check_eligibility),
            patch("core.promotion._inc_stat", new=AsyncMock()),
            patch("core.promotion._set_stat", new=AsyncMock()),
            patch("core.promotion._log_event", side_effect=log_event),
            patch("core.promotion._trigger_error_pause", new=AsyncMock()),
            patch("handlers.blacklist.get_blacklisted_ids", new=AsyncMock(return_value=set())),
            patch("handlers.inactive_groups.get_inactive_ids", new=AsyncMock(return_value=set())),
            patch("core.promotion.random.uniform", return_value=0),
        )
        with ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            send_one = stack.enter_context(
                patch("core.promotion._send_one", side_effect=send)
            )
            safety_pause = stack.enter_context(
                patch("core.promotion._trigger_safety_pause", new=AsyncMock())
            )
            promotion._running[account_id] = True
            try:
                diagnostics_context = (
                    self.assertLogs("core.promotion", level="INFO")
                    if "skipped" in group_results.values()
                    else nullcontext(SimpleNamespace(output=[]))
                )
                with diagnostics_context as diagnostics:
                    await promotion._run_account_loop(object(), account_id, client)
            finally:
                promotion._running.pop(account_id, None)

        return events, diagnostics.output, safety_pause, send_one

    def test_failure_rate_uses_only_actual_send_attempts(self):
        rate = promotion._cycle_failure_rate(18, 1)

        self.assertAlmostEqual(rate, 1 / 19)
        self.assertEqual(f"{rate * 100:.2f}%", "5.26%")

    async def test_skipped_groups_are_counted_once_and_do_not_trigger_pause(self):
        results = {
            **{chat_id: "successful" for chat_id in range(1000, 1018)},
            1018: "failed",
            **{chat_id: "skipped" for chat_id in range(1019, 1031)},
        }
        duplicates = [1000, 1018, 1019]

        events, diagnostics, safety_pause, send_one = await self._run_cycle(
            results, duplicates
        )

        cycle_end = next(event for event in events if event["type"] == "cycle_end")
        group_events = [event for event in events if event["type"] == "group_result"]
        self.assertEqual(cycle_end["total_groups"], 31)
        self.assertEqual(cycle_end["successful"], 18)
        self.assertEqual(cycle_end["failed"], 1)
        self.assertEqual(cycle_end["skipped"], 12)
        self.assertEqual(cycle_end["deactivated"], 0)
        self.assertEqual(
            cycle_end["successful"] + cycle_end["failed"] + cycle_end["skipped"],
            cycle_end["total_groups"],
        )
        self.assertEqual(len(group_events), 31)
        self.assertEqual(send_one.await_count, 19)
        safety_pause.assert_not_awaited()
        self.assertIn("Account lacks posting permissions", "\n".join(diagnostics))
        self.assertNotIn("private message contents", "\n".join(diagnostics))

    async def test_deactivated_groups_do_not_increase_failure_rate(self):
        results = {
            **{chat_id: "successful" for chat_id in range(2000, 2018)},
            2018: "failed",
            **{chat_id: "inactive" for chat_id in range(2019, 2031)},
        }

        events, _diagnostics, safety_pause, _send_one = await self._run_cycle(results)

        cycle_end = next(event for event in events if event["type"] == "cycle_end")
        self.assertEqual(cycle_end["deactivated"], 12)
        self.assertEqual(cycle_end["failed"], 1)
        self.assertEqual(promotion._cycle_failure_rate(
            cycle_end["successful"], cycle_end["failed"]
        ), 1 / 19)
        safety_pause.assert_not_awaited()

    async def test_pre_send_errors_are_skips_not_failed_sends(self):
        results = {
            **{chat_id: "successful" for chat_id in range(2500, 2518)},
            2518: "failed",
            **{chat_id: "eligibility_error" for chat_id in range(2519, 2531)},
        }

        events, diagnostics, safety_pause, send_one = await self._run_cycle(results)

        cycle_end = next(event for event in events if event["type"] == "cycle_end")
        self.assertEqual(cycle_end["successful"], 18)
        self.assertEqual(cycle_end["failed"], 1)
        self.assertEqual(cycle_end["skipped"], 12)
        self.assertEqual(send_one.await_count, 19)
        self.assertNotIn("private message contents", "\n".join(diagnostics))
        safety_pause.assert_not_awaited()

    async def test_genuine_failure_rate_above_threshold_still_pauses(self):
        results = {
            **{chat_id: "successful" for chat_id in range(3000, 3004)},
            **{chat_id: "failed" for chat_id in range(3004, 3010)},
            3010: "skipped",
        }

        with patch(
            "core.promotion.PROMOTION_MAX_CONSECUTIVE_ERRORS", 100
        ):
            _events, _diagnostics, safety_pause, _send_one = await self._run_cycle(
                results
            )

        safety_pause.assert_awaited_once()
        summary = safety_pause.await_args.args[1]
        self.assertEqual(summary["failure_rate"], 0.6)
        self.assertEqual(summary["failure_rate_display"], "60.00%")

    async def test_resumed_cycle_does_not_retry_or_recount_completed_groups(self):
        results = {
            4000: "successful",
            **{chat_id: "successful" for chat_id in range(4001, 4009)},
            4009: "failed",
        }

        events, _diagnostics, safety_pause, send_one = await self._run_cycle(
            results,
            initial_cursor=1,
            initial_stats={
                "successful": 1,
                "failed": 0,
                "skipped": 0,
                "deactivated": 0,
            },
        )

        cycle_end = next(event for event in events if event["type"] == "cycle_end")
        self.assertEqual(cycle_end["successful"], 9)
        self.assertEqual(cycle_end["failed"], 1)
        self.assertEqual(cycle_end["total_groups"], 10)
        self.assertEqual(send_one.await_count, 9)
        safety_pause.assert_not_awaited()

    async def test_promotion_state_remains_isolated_between_accounts(self):
        first = AccountDatabase(self.raw, 101)
        second = AccountDatabase(self.raw, 202)

        await first.state.update_one(
            {"key": "promotion_cycle_stats"},
            {"$set": {"value": {"successful": 18, "failed": 1}}},
            upsert=True,
        )
        await second.state.update_one(
            {"key": "promotion_cycle_stats"},
            {"$set": {"value": {"successful": 2, "failed": 3}}},
            upsert=True,
        )

        self.assertEqual(
            (await first.state.find_one({"key": "promotion_cycle_stats"}))["value"],
            {"successful": 18, "failed": 1},
        )
        self.assertEqual(
            (await second.state.find_one({"key": "promotion_cycle_stats"}))["value"],
            {"successful": 2, "failed": 3},
        )


class PromotionDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_account_picker_and_dashboard_are_read_only_and_account_scoped(self):
        records = [
            {"account_id": 101, "name": "Shreya"},
            {"account_id": 202, "name": "reporter"},
        ]
        data = {
            101: {
                "groups": [{"chat_id": -101, "title": "Shreya group"}],
                "messages": [{"_id": "shreya-message", "type": "text", "text": "Shreya saved"}],
            },
            202: {
                "groups": [{"chat_id": -202, "title": "Reporter group"}],
                "messages": [{"_id": "reporter-message", "type": "text", "text": "Reporter saved"}],
            },
        }

        def db_for(account_id):
            account_data = data[account_id]
            return SimpleNamespace(
                groups=SimpleNamespace(
                    find=lambda: _Cursor(account_data["groups"])
                ),
                messages=SimpleNamespace(
                    find=lambda: _Cursor(account_data["messages"])
                ),
                state=SimpleNamespace(find_one=AsyncMock(return_value=None)),
                promotion_reports=SimpleNamespace(
                    find_one=AsyncMock(return_value=None)
                ),
            )

        query = SimpleNamespace(
            data="promo:select:202",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=1),
        )
        connected_clients = {
            101: SimpleNamespace(is_connected=True),
            202: SimpleNamespace(is_connected=True),
        }

        with (
            patch.object(
                promo_handlers.account_manager,
                "list_accounts",
                new=AsyncMock(return_value=records),
            ),
            patch.dict(promo_handlers.account_manager.clients, connected_clients),
            patch("handlers.promo.get_db", side_effect=db_for),
            patch.object(
                promotion, "is_running",
                side_effect=lambda account_id: account_id == 202,
            ),
            patch.object(promotion, "start_promotion", new=AsyncMock()) as start,
        ):
            manager_text, manager_keyboard = await promo_handlers._promotion_manager_content()
            self.assertIn("Shreya (101)", manager_text)
            self.assertIn("reporter (202)", manager_text)
            buttons = [
                button
                for row in manager_keyboard.inline_keyboard
                for button in row
            ]
            self.assertEqual(
                [
                    button.callback_data
                    for button in buttons
                    if button.callback_data.startswith("promo:select:")
                ],
                ["promo:select:101", "promo:select:202"],
            )

            await promo_handlers.callback_promotion(update, SimpleNamespace())
            text = query.edit_message_text.await_args.args[0]
            self.assertIn("Promotion — reporter (202)", text)
            self.assertIn("Reporter group", text)
            self.assertIn("Reporter saved", text)
            self.assertNotIn("Shreya group", text)
            self.assertNotIn("Shreya saved", text)
            start.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
