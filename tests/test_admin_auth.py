import asyncio
import logging
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.update({
    "BOT_TOKEN": "123:validation-token",
    "API_ID": "1",
    "API_HASH": "validation-hash",
    "OWNER_ID": "1",
    "MONGO_URI": "mongodb://127.0.0.1:27017/promotionbot",
    "ADMIN_IDS": "1",
})

import config
from handlers.admin import owner_only

try:
    asyncio.get_running_loop()
    _IMPORT_LOOP = None
except RuntimeError:
    _IMPORT_LOOP = asyncio.new_event_loop()
    asyncio.set_event_loop(_IMPORT_LOOP)

from handlers.autojoin import callback_autojoin

if _IMPORT_LOOP:
    _IMPORT_LOOP.close()
    asyncio.set_event_loop(None)


class AdminIdParsingTests(unittest.TestCase):
    def test_parses_separators_and_removes_duplicates_without_limit(self):
        admin_ids = config.parse_admin_ids(
            "8219345057, 8825624299\n1234567890 9876543210,1122334455,8219345057"
        )

        self.assertEqual(
            admin_ids,
            (8219345057, 8825624299, 1234567890, 9876543210, 1122334455),
        )

    def test_empty_admin_ids_grants_no_access(self):
        self.assertEqual(config.parse_admin_ids(" \n , "), ())
        with patch("config.ADMIN_IDS", ()):
            self.assertFalse(config.is_admin(123))

    def test_invalid_ids_warn_without_logging_values(self):
        with self.assertLogs("config", level=logging.WARNING) as captured:
            admin_ids = config.parse_admin_ids("123,secret,-45,0," + "9" * 5000)

        self.assertEqual(admin_ids, (123,))
        self.assertIn("4 invalid value(s)", captured.output[0])
        self.assertNotIn("secret", captured.output[0])
        self.assertNotIn("-45", captured.output[0])

    def test_admin_ids_precede_legacy_and_owner_fallbacks(self):
        self.assertEqual(
            config._configured_admin_ids(
                {"ADMIN_IDS": "2,3", "ADMIN_ID": "4"},
                owner_id=1,
            ),
            (2, 3),
        )
        self.assertEqual(config._configured_admin_ids({"ADMIN_IDS": ""}, 1), ())
        self.assertEqual(config._configured_admin_ids({"ADMIN_ID": "4"}, 1), (4,))
        self.assertEqual(config._configured_admin_ids({}, 1), (1,))


class AdminAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    def test_single_and_five_admin_configurations(self):
        ids = config.parse_admin_ids("10,20,30,40,50")

        with patch("config.ADMIN_IDS", (10,)):
            self.assertTrue(config.is_admin(10))
            self.assertFalse(config.is_admin(20))
            self.assertFalse(config.is_admin(None))

        with patch("config.ADMIN_IDS", ids):
            for user_id in ids:
                self.assertTrue(config.is_admin(user_id))
            self.assertFalse(config.is_admin(99))

    async def test_admin_command_is_available_to_each_configured_admin(self):
        handled = AsyncMock()

        @owner_only
        async def cmd_help(update, context):
            await handled(update.effective_user.id)

        with patch("config.ADMIN_IDS", (11, 22)):
            for user_id in (11, 22):
                await cmd_help(
                    SimpleNamespace(effective_user=SimpleNamespace(id=user_id)),
                    SimpleNamespace(),
                )
            await cmd_help(
                SimpleNamespace(effective_user=SimpleNamespace(id=99)),
                SimpleNamespace(),
            )

        self.assertEqual(handled.await_args_list[0].args, (11,))
        self.assertEqual(handled.await_args_list[1].args, (22,))
        self.assertEqual(handled.await_count, 2)

    async def test_non_admin_callback_is_rejected_before_action(self):
        query = SimpleNamespace(answer=AsyncMock())
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=99),
        )

        with patch("config.ADMIN_IDS", (11,)):
            await callback_autojoin(update, SimpleNamespace())

        query.answer.assert_awaited_once_with(
            "Only the bot owner can use AutoJoin.", show_alert=True
        )


if __name__ == "__main__":
    unittest.main()
