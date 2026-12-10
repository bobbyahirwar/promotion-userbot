import asyncio
import base64
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    asyncio.get_running_loop()
    _IMPORT_LOOP = None
except RuntimeError:
    _IMPORT_LOOP = asyncio.new_event_loop()
    asyncio.set_event_loop(_IMPORT_LOOP)

os.environ.update({
    "BOT_TOKEN": "123:validation-token",
    "API_ID": "1",
    "API_HASH": "validation-hash",
    "SESSION_STRING": base64.urlsafe_b64encode(b"x" * 271).decode().rstrip("="),
    "OWNER_ID": "1",
    "MONGO_URI": "mongodb://127.0.0.1:27017/promotionbot",
})

from handlers import autojoin

if _IMPORT_LOOP:
    _IMPORT_LOOP.close()
    asyncio.set_event_loop(None)


class _FakeClient:
    def __init__(self, fail_on=None):
        self.is_connected = True
        self.fail_on = fail_on or {}
        self.joined = []

    async def join_chat(self, target):
        self.joined.append(target)
        error = self.fail_on.get(target)
        if error:
            raise error


class AutoJoinTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        autojoin._operations.clear()
        autojoin._active_by_owner.clear()
        self.first = _FakeClient()
        self.second = _FakeClient()
        self.records = [
            {"account_id": 101, "name": "First", "username": "first_user"},
            {"account_id": 202, "name": "Offline"},
            {"account_id": 303, "name": "Third"},
        ]
        self.clients = {101: self.first, 303: self.second}
        self.account_patches = [
            patch.object(
                autojoin.account_manager,
                "list_accounts",
                new=AsyncMock(return_value=self.records),
            ),
            patch.object(
                autojoin.account_manager,
                "clients",
                self.clients,
            ),
            patch.object(autojoin.account_manager, "selected_account_id", 303),
        ]
        for item in self.account_patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.account_patches):
            item.stop()
        autojoin._operations.clear()
        autojoin._active_by_owner.clear()

    async def _start_and_select(self, account_id=101):
        menu_message = SimpleNamespace(
            chat=SimpleNamespace(type="private"),
            chat_id=10,
            reply_text=AsyncMock(return_value=SimpleNamespace()),
        )
        await autojoin.cmd_autojoin(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=1),
                effective_message=menu_message,
            ),
            SimpleNamespace(),
        )
        operation = next(iter(autojoin._operations.values()))
        query = SimpleNamespace(
            data=f"autojoin:select:{operation['id']}:{account_id}",
            message=SimpleNamespace(chat_id=10),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        await autojoin.callback_autojoin(
            SimpleNamespace(
                callback_query=query,
                effective_user=SimpleNamespace(id=1),
            ),
            SimpleNamespace(),
        )
        return operation, query

    def _operation(self, client, links):
        operation = {
            "id": "test-operation",
            "owner_id": 1,
            "chat_id": 10,
            "phase": "processing",
            "available_account_ids": {101},
            "account_id": 101,
            "account_name": "First",
            "client": client,
            "links": links,
            "valid_links": sum(item["kind"] != "invalid" for item in links),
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
            "progress_message": SimpleNamespace(edit_text=AsyncMock()),
            "prompt_message": None,
            "task": None,
            "last_progress": 0,
            "last_progress_count": 0,
        }
        autojoin._operations[operation["id"]] = operation
        autojoin._active_by_owner[1] = operation["id"]
        return operation

    async def test_select_account_is_required_and_only_connected_accounts_are_offered(self):
        message = SimpleNamespace(
            chat=SimpleNamespace(type="private"),
            chat_id=10,
            reply_text=AsyncMock(return_value=SimpleNamespace()),
        )
        await autojoin.cmd_autojoin(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=1),
                effective_message=message,
            ),
            SimpleNamespace(),
        )
        operation = next(iter(autojoin._operations.values()))
        picker_markup = message.reply_text.await_args.kwargs["reply_markup"]
        buttons = [
            button
            for row in picker_markup.inline_keyboard
            for button in row
        ]
        choices = [button for button in buttons if ":select:" in button.callback_data]
        self.assertEqual(len(choices), 2)
        self.assertIn("1️⃣ First (@first_user)", choices[0].text)
        self.assertIn("2️⃣ Third", choices[1].text)
        self.assertNotIn(202, operation["available_account_ids"])

        incoming = SimpleNamespace(
            text="https://t.me/group1",
            chat=SimpleNamespace(type="private"),
            chat_id=10,
            reply_text=AsyncMock(),
        )
        await autojoin._receive_links(
            SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_message=incoming),
            SimpleNamespace(),
        )
        self.assertEqual(operation["phase"], "selecting_account")
        self.first.join_chat = AsyncMock()
        self.second.join_chat = AsyncMock()
        self.assertIn("Select a Telegram account", incoming.reply_text.await_args.args[0])
        self.first.join_chat.assert_not_awaited()
        self.second.join_chat.assert_not_awaited()

    def test_public_and_private_links_are_normalized_and_deduplicated(self):
        links, valid_count = autojoin._parse_links(
            "https://t.me/group1\n"
            "https://t.me/GROUP1?single\n"
            "https://t.me/group1/123\n"
            "https://t.me/+InviteCode2\n"
            "https://t.me/joinchat/InviteCode2\n"
            "https://t.me/group3\n"
            "https://t.me/c/12345/67"
        )
        self.assertEqual(len(links), 4)
        self.assertEqual(valid_count, 3)
        self.assertEqual(
            [(item["kind"], item["target"]) for item in links],
            [
                ("public", "group1"),
                ("invite", "https://t.me/+InviteCode2"),
                ("public", "group3"),
                ("invalid", ""),
            ],
        )

    async def test_join_results_use_pinned_account_and_report_each_outcome_once(self):
        def error(name, text):
            return type(name, (Exception,), {})(text)

        links = [
            {"link": "https://t.me/group1", "kind": "public", "target": "group1"},
            {"link": "https://t.me/+already1", "kind": "invite", "target": "https://t.me/+already1"},
            {"link": "https://t.me/+expired1", "kind": "invite", "target": "https://t.me/+expired1"},
            {"link": "https://t.me/+approval1", "kind": "invite", "target": "https://t.me/+approval1"},
            {"link": "https://t.me/+broken1", "kind": "invite", "target": "https://t.me/+broken1"},
        ]
        self.first.fail_on = {
            "https://t.me/+already1": error("UserAlreadyParticipant", "already joined"),
            "https://t.me/+expired1": error("InviteHashExpired", "expired"),
            "https://t.me/+approval1": error("InviteRequestSent", "approval requested"),
            "https://t.me/+broken1": RuntimeError("network unavailable"),
        }
        operation = self._operation(self.first, links)
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(autojoin.asyncio, "sleep", new=AsyncMock()):
            await autojoin._run_operation(operation, bot)

        self.assertEqual(self.first.joined, [item["target"] for item in links])
        self.assertEqual(self.second.joined, [])
        self.assertEqual(
            operation["counts"],
            {
                "joined": 1,
                "already": 1,
                "expired": 1,
                "invalid": 0,
                "approval": 1,
                "failed": 1,
                "not_processed": 0,
            },
        )
        self.assertEqual(len(operation["outcomes"]), len(links))
        report = operation["progress_message"].edit_text.await_args.args[0]
        self.assertIn("AUTOJOIN COMPLETED", report)
        self.assertIn("Approval Required: 1", report)
        self.assertIn("network unavailable", report)
        self.assertNotIn(operation["id"], autojoin._operations)

    async def test_floodwait_stops_remaining_links_without_retrying(self):
        flood_wait = type("FloodWait", (Exception,), {"value": 17})("wait")
        links = [
            {"link": f"https://t.me/group{index}", "kind": "public", "target": f"group{index}"}
            for index in range(1, 4)
        ]
        self.first.fail_on["group1"] = flood_wait
        operation = self._operation(self.first, links)
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(autojoin.asyncio, "sleep", new=AsyncMock()):
            await autojoin._run_operation(operation, bot)

        self.assertEqual(self.first.joined, ["group1"])
        self.assertEqual(operation["counts"]["failed"], 1)
        self.assertEqual(operation["counts"]["not_processed"], 2)
        self.assertEqual(len(operation["outcomes"]), 3)
        report = operation["progress_message"].edit_text.await_args.args[0]
        self.assertIn("AUTOJOIN STOPPED", report)
        self.assertIn("(17s)", report)

    async def test_membership_limit_stops_further_join_attempts(self):
        limit_error = type("ChannelsTooMuch", (Exception,), {})("membership limit reached")
        links = [
            {"link": f"https://t.me/group{index}", "kind": "public", "target": f"group{index}"}
            for index in range(1, 4)
        ]
        self.first.fail_on["group1"] = limit_error
        operation = self._operation(self.first, links)
        with patch.object(autojoin.asyncio, "sleep", new=AsyncMock()):
            await autojoin._run_operation(operation, SimpleNamespace(send_message=AsyncMock()))

        self.assertEqual(self.first.joined, ["group1"])
        self.assertEqual(operation["counts"]["failed"], 1)
        self.assertEqual(operation["counts"]["not_processed"], 2)
        self.assertIn("account restrictions", operation["stop_reason"])

    async def test_cancel_callback_stops_before_processing(self):
        links, _ = autojoin._parse_links("https://t.me/group1\nhttps://t.me/group2")
        operation = self._operation(self.first, links)
        query = SimpleNamespace(
            data=f"autojoin:cancel:{operation['id']}:101",
            message=SimpleNamespace(chat_id=10),
            answer=AsyncMock(),
        )
        await autojoin.callback_autojoin(
            SimpleNamespace(
                callback_query=query,
                effective_user=SimpleNamespace(id=1),
            ),
            SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock())),
        )
        self.assertTrue(operation["cancel_requested"])

        await autojoin._run_operation(operation, SimpleNamespace(send_message=AsyncMock()))

        self.assertEqual(self.first.joined, [])
        self.assertEqual(operation["counts"]["not_processed"], 2)
        self.assertEqual(len(operation["outcomes"]), 2)
        report = operation["progress_message"].edit_text.await_args.args[0]
        self.assertIn("AUTOJOIN CANCELLED", report)
        self.assertIn("Not Processed: 2", report)

    async def test_cancellation_during_join_finishes_current_link_then_stops(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_join(target):
            self.first.joined.append(target)
            started.set()
            await release.wait()

        self.first.join_chat = slow_join
        links, _ = autojoin._parse_links("https://t.me/group1\nhttps://t.me/group2")
        operation = self._operation(self.first, links)
        bot = SimpleNamespace(send_message=AsyncMock())
        task = asyncio.create_task(autojoin._run_operation(operation, bot))
        await started.wait()

        query = SimpleNamespace(
            data=f"autojoin:cancel:{operation['id']}:101",
            message=SimpleNamespace(chat_id=10),
            answer=AsyncMock(),
        )
        await autojoin.callback_autojoin(
            SimpleNamespace(
                callback_query=query,
                effective_user=SimpleNamespace(id=1),
            ),
            SimpleNamespace(bot=bot),
        )
        release.set()
        await task

        self.assertEqual(self.first.joined, ["group1"])
        self.assertEqual(operation["counts"]["joined"], 1)
        self.assertEqual(operation["counts"]["not_processed"], 1)
        self.assertEqual(len(operation["outcomes"]), 2)


if __name__ == "__main__":
    unittest.main()
