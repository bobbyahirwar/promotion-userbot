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

from pyrogram import Client
from pyrogram.dispatcher import Dispatcher
from pyrogram.enums import ChatType, ParseMode
from pyrogram.handlers import MessageHandler
from pyrogram.parser.html import HTML

from core import autoreply
from handlers import autoreply as autoreply_ui

if _IMPORT_LOOP:
    _IMPORT_LOOP.close()
    asyncio.set_event_loop(None)


class _MemoryState:
    def __init__(self):
        self.documents = {}

    async def find_one(self, query):
        return self.documents.get(query["key"])

    async def update_one(self, query, update, upsert=False):
        document = self.documents.get(query["key"])
        if document is None:
            document = {}
            self.documents[query["key"]] = document
            document.update(update.get("$setOnInsert", {}))
        document.update(update.get("$set", {}))


class AutoReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.states = {101: _MemoryState(), 202: _MemoryState()}
        self.db_patch = patch(
            "core.autoreply.get_db",
            side_effect=lambda account_id: SimpleNamespace(state=self.states[account_id]),
        )
        self.db_patch.start()
        self.account_patch = patch.object(
            autoreply_ui.account_manager,
            "list_accounts",
            new=AsyncMock(return_value=[
                {"account_id": 101, "name": "First"},
                {"account_id": 202, "name": "Second"},
            ]),
        )
        self.account_patch.start()
        self.client_patch = patch.object(
            autoreply_ui.account_manager,
            "clients",
            {
                101: SimpleNamespace(is_connected=True),
                202: SimpleNamespace(is_connected=True),
            },
        )
        self.client_patch.start()

    def tearDown(self):
        autoreply._account_locks.clear()
        self.client_patch.stop()
        self.account_patch.stop()
        self.db_patch.stop()

    async def test_saved_settings_are_isolated_by_explicit_account_id(self):
        await autoreply.set_enabled(101, True)
        await autoreply.set_reply_message(101, "First reply", "First <b>reply</b>")
        await autoreply.set_reply_message(202, "Second reply", "Second reply")

        self.assertEqual((await autoreply.get_settings(101))["reply_text"], "First reply")
        self.assertTrue((await autoreply.get_settings(101))["enabled"])
        self.assertEqual((await autoreply.get_settings(202))["reply_text"], "Second reply")
        self.assertFalse((await autoreply.get_settings(202))["enabled"])

    async def test_bot_api_html_is_normalized_and_accepted_by_pyrogram(self):
        source = (
            '<span class="tg-spoiler">secret</span>'
            '<tg-emoji emoji-id="123">🙂</tg-emoji>'
            '<blockquote expandable>quote</blockquote>'
            '<pre><code class="python">print(1)</code></pre>'
        )
        normalized = autoreply.pyrogram_html(source)
        self.assertEqual(
            normalized,
            "<spoiler>secret</spoiler>"
            '<emoji id="123">🙂</emoji>'
            "<blockquote>quote</blockquote>"
            '<pre language="python">print(1)</pre>',
        )
        parsed = await HTML(None).parse(normalized)
        self.assertEqual(parsed["message"], "secret🙂quoteprint(1)")
        self.assertEqual(len(parsed["entities"]), 4)

    async def test_private_incoming_message_sends_account_configured_html(self):
        await autoreply.set_reply_message(101, "Hello", "<b>Hello</b>")
        await autoreply.set_enabled(101, True)
        client = SimpleNamespace(send_message=AsyncMock())
        message = SimpleNamespace(
            chat=SimpleNamespace(type=ChatType.PRIVATE, id=500),
            from_user=SimpleNamespace(id=500, is_bot=False),
            outgoing=False,
            service=None,
        )

        await autoreply.on_private_message(client, message, 101)
        await autoreply.on_private_message(client, message, 101)

        client.send_message.assert_awaited_once_with(
            chat_id=500,
            text="<b>Hello</b>",
            parse_mode=ParseMode.HTML,
        )

    async def test_concurrent_messages_send_only_one_reply(self):
        await autoreply.set_reply_message(101, "Reply", "Reply")
        await autoreply.set_enabled(101, True)

        async def send_message(**kwargs):
            await asyncio.sleep(0.01)

        client = SimpleNamespace(
            send_message=AsyncMock(side_effect=send_message)
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(type=ChatType.PRIVATE, id=500),
            from_user=SimpleNamespace(id=500, is_bot=False),
            outgoing=False,
            service=None,
        )

        await asyncio.gather(
            autoreply.on_private_message(client, message, 101),
            autoreply.on_private_message(client, message, 101),
        )

        client.send_message.assert_awaited_once_with(
            chat_id=500, text="Reply", parse_mode=ParseMode.HTML
        )

    async def test_failed_send_is_not_persisted_and_can_be_retried(self):
        await autoreply.set_reply_message(101, "Reply", "Reply")
        await autoreply.set_enabled(101, True)
        client = SimpleNamespace(
            send_message=AsyncMock(side_effect=[RuntimeError("send failed"), None])
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(type=ChatType.PRIVATE, id=500),
            from_user=SimpleNamespace(id=500, is_bot=False),
            outgoing=False,
            service=None,
        )

        with self.assertLogs("core.autoreply", level="ERROR"):
            await autoreply.on_private_message(client, message, 101)
        await autoreply.on_private_message(client, message, 101)

        self.assertEqual(client.send_message.await_count, 2)
        self.assertIsNotNone(
            await self.states[101].find_one({"key": "autoreply_replied:500"})
        )

    async def test_enable_and_disable_buttons_change_only_selected_account(self):
        context = SimpleNamespace(user_data={})
        for action, expected in (("enable", True), ("disable", False)):
            query = SimpleNamespace(
                data=f"autoreply:{action}:202",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await autoreply_ui.callback_autoreply(
                SimpleNamespace(
                    callback_query=query,
                    effective_user=SimpleNamespace(id=1),
                ),
                context,
            )
            self.assertEqual(
                (await autoreply.get_settings(202))["enabled"],
                expected,
            )
            self.assertIsNone((await autoreply.get_settings(101)).get("enabled"))

    async def test_non_private_own_bot_service_disabled_and_unconfigured_messages_are_ignored(self):
        client = SimpleNamespace(send_message=AsyncMock())
        incoming = SimpleNamespace(
            chat=SimpleNamespace(type=ChatType.PRIVATE, id=500),
            from_user=SimpleNamespace(id=500, is_bot=False),
            outgoing=False,
            service=None,
        )

        await autoreply.on_private_message(client, incoming, 101)
        await autoreply.set_reply_message(101, "Reply", "Reply")
        await autoreply.on_private_message(client, incoming, 101)

        for changes in (
            {"chat": SimpleNamespace(type=ChatType.GROUP, id=-10)},
            {"outgoing": True},
            {"service": object()},
            {"from_user": SimpleNamespace(id=101, is_bot=False)},
            {"from_user": SimpleNamespace(id=500, is_bot=True)},
        ):
            await autoreply.set_enabled(101, True)
            await autoreply.on_private_message(
                client, SimpleNamespace(**{**vars(incoming), **changes}), 101
            )

        client.send_message.assert_not_awaited()

    async def test_flood_wait_does_not_retry_the_rejected_reply(self):
        class FakeFloodWait(Exception):
            value = 12

        await autoreply.set_reply_message(101, "Reply", "Reply")
        await autoreply.set_enabled(101, True)
        client = SimpleNamespace(
            send_message=AsyncMock(side_effect=FakeFloodWait())
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(type=ChatType.PRIVATE, id=500),
            from_user=SimpleNamespace(id=500, is_bot=False),
            outgoing=False,
            service=None,
        )

        with patch.object(autoreply, "FloodWait", FakeFloodWait):
            with self.assertLogs("core.autoreply", level="WARNING"):
                await autoreply.on_private_message(client, message, 101)

        client.send_message.assert_awaited_once()

    async def test_client_handler_registration_is_idempotent(self):
        class FakeClient:
            def __init__(self):
                self.handlers = []

            def add_handler(self, handler, group=0):
                self.handlers.append((handler, group))

        await autoreply.set_reply_message(101, "First account", "First account")
        await autoreply.set_enabled(101, True)
        client = FakeClient()
        autoreply.register_client_handler(client, 101)
        autoreply.register_client_handler(client, 101)
        self.assertEqual(len(client.handlers), 1)
        handler, group = client.handlers[0]
        self.assertEqual(group, 1)
        message = SimpleNamespace(
            chat=SimpleNamespace(type=ChatType.PRIVATE, id=500),
            from_user=SimpleNamespace(id=500, is_bot=False),
            outgoing=False,
            service=None,
        )
        send_message = AsyncMock()
        await handler.callback(
            SimpleNamespace(send_message=send_message),
            message,
        )
        send_message.assert_awaited_once_with(
            chat_id=500,
            text="First account",
            parse_mode=ParseMode.HTML,
        )

    async def test_registered_handlers_use_each_accounts_configuration(self):
        await autoreply.set_reply_message(101, "First account", "First account")
        await autoreply.set_enabled(101, True)
        await autoreply.set_reply_message(202, "Second account", "Second account")
        await autoreply.set_enabled(202, True)

        class FakeClient:
            def __init__(self):
                self.handlers = []
                self.send_message = AsyncMock()

            def add_handler(self, handler, group=0):
                self.handlers.append(handler)

        clients = [FakeClient(), FakeClient()]
        for account_id, client in zip((101, 202), clients):
            autoreply.register_client_handler(client, account_id)

        message = SimpleNamespace(
            chat=SimpleNamespace(type=ChatType.PRIVATE, id=500),
            from_user=SimpleNamespace(id=500, is_bot=False),
            outgoing=False,
            service=None,
        )
        for client in clients:
            await client.handlers[0].callback(client, message)

        clients[0].send_message.assert_awaited_once_with(
            chat_id=500, text="First account", parse_mode=ParseMode.HTML
        )
        clients[1].send_message.assert_awaited_once_with(
            chat_id=500, text="Second account", parse_mode=ParseMode.HTML
        )

    async def test_pyrogram_dispatcher_replies_once_per_account_and_sender(self):
        class IncomingMessage:
            def __init__(self, account_id, chat_type=ChatType.PRIVATE):
                self.chat = SimpleNamespace(type=chat_type, id=500)
                self.from_user = SimpleNamespace(id=500, is_bot=False)
                self.outgoing = False
                self.service = None
                self.account_id = account_id

        class DispatchClient:
            def __init__(self):
                self.loop = asyncio.get_running_loop()
                self.workers = 1
                self.no_updates = False
                self.executor = None
                self.dispatcher = Dispatcher(self)
                self.send_message = AsyncMock()

            def add_handler(self, handler, group=0):
                return Client.add_handler(self, handler, group)

        await autoreply.set_reply_message(101, "First account", "First account")
        await autoreply.set_enabled(101, True)
        await autoreply.set_reply_message(202, "Second account", "Second account")
        await autoreply.set_enabled(202, True)

        clients = [DispatchClient(), DispatchClient()]
        processed = [asyncio.Queue(), asyncio.Queue()]
        for client, completed in zip(clients, processed):
            async def parse_message(update, users, chats):
                return update, MessageHandler

            client.dispatcher.update_parsers[IncomingMessage] = parse_message

            async def observe(_client, message, queue=completed):
                await queue.put(message)

            client.add_handler(MessageHandler(observe), group=2)

        for account_id, client in zip((101, 202), clients):
            autoreply.register_client_handler(client, account_id)
            autoreply.register_client_handler(client, account_id)
            await client.dispatcher.start()
        await asyncio.sleep(0)

        try:
            for client in clients:
                self.assertEqual(len(client.dispatcher.groups[1]), 1)

            async def dispatch(client, queue, message):
                client.dispatcher.updates_queue.put_nowait((message, {}, {}))
                await asyncio.wait_for(queue.get(), timeout=1)

            await dispatch(clients[0], processed[0], IncomingMessage(101))
            await dispatch(clients[0], processed[0], IncomingMessage(101))
            await dispatch(clients[1], processed[1], IncomingMessage(202))
            autoreply._account_locks.clear()
            await dispatch(clients[0], processed[0], IncomingMessage(101))

            await autoreply.set_enabled(202, False)
            await dispatch(clients[1], processed[1], IncomingMessage(202))
            await dispatch(
                clients[0], processed[0], IncomingMessage(101, ChatType.GROUP)
            )
            await dispatch(
                clients[0], processed[0], IncomingMessage(101, ChatType.CHANNEL)
            )

            self.assertEqual(clients[0].send_message.await_count, 1)
            self.assertEqual(clients[1].send_message.await_count, 1)
            self.assertEqual(
                [call.kwargs["text"] for call in clients[0].send_message.await_args_list],
                ["First account"],
            )
            clients[1].send_message.assert_awaited_once_with(
                chat_id=500, text="Second account", parse_mode=ParseMode.HTML
            )
        finally:
            for client in clients:
                await client.dispatcher.stop()

    async def test_command_opens_account_picker_and_message_update_is_account_scoped(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        context = SimpleNamespace(user_data={})
        await autoreply_ui.cmd_autoreply(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=1),
                effective_message=message,
            ),
            context,
        )
        self.assertIn("Select an account", message.reply_text.await_args.args[0])

        query = SimpleNamespace(
            data="autoreply:set:202",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=1),
        )
        await autoreply_ui.callback_autoreply(update, context)
        self.assertEqual(context.user_data["autoreply_pending_account_id"], 202)

        submitted = SimpleNamespace(
            text="A formatted reply",
            text_html="<b>A formatted reply</b>",
            chat=SimpleNamespace(type="private"),
            reply_text=AsyncMock(),
        )
        await autoreply_ui._receive_reply_message(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=1),
                effective_message=submitted,
            ),
            context,
        )

        self.assertEqual(
            (await autoreply.get_settings(202))["reply_html"],
            "<b>A formatted reply</b>",
        )
        self.assertIsNone((await autoreply.get_settings(101)).get("reply_text"))
        self.assertNotIn("autoreply_pending_account_id", context.user_data)


if __name__ == "__main__":
    unittest.main()
