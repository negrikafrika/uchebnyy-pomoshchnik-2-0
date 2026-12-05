from datetime import datetime, timezone
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import student_bot


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.replies = []

    async def reply_text(self, text, **_kwargs):
        self.replies.append(text)


class FakeContext:
    def __init__(self):
        self.user_data = {}
        self.args = []
        self.bot = SimpleNamespace(send_message=AsyncMock())


def build_update(text="", user_id=123):
    message = FakeMessage(text)
    return (
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=user_id, type="private"),
            effective_user=SimpleNamespace(
                id=user_id,
                username=f"user{user_id}",
                full_name=f"User {user_id}",
            ),
            effective_message=message,
            callback_query=None,
        ),
        message,
    )


class StudentBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        env_patch = patch.dict(
            os.environ,
            {
                "TELEGRAM_OWNER_ID": "123",
                "BOT_ACCESS_DB_PATH": (
                    f"{self.temp_dir.name}/bot_access.sqlite3"
                ),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        student_bot.initialize_access_store()

    async def test_site_events_preserve_confirmation_buttons(self):
        context = FakeContext()
        await student_bot.deliver_site_events(
            123,
            context,
            {
                "events": [{
                    "text": "Please review the site terms",
                    "buttons": [[{
                        "text": "I agree",
                        "callback_data": "site_consent:accept",
                    }]],
                }]
            },
        )

        markup = context.bot.send_message.await_args.kwargs["reply_markup"]
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            "site_consent:accept",
        )

    async def test_mesh_mode_explains_how_to_find_authorization_url(self):
        query = SimpleNamespace(
            data="student_mode:mesh",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update, _message = build_update()
        update.callback_query = query
        context = FakeContext()

        await student_bot.handle_callback(update, context)

        prompt = query.edit_message_text.await_args.args[0]
        self.assertIn("school.mos.ru", prompt)
        self.assertIn("нужному ЦДЗ", prompt)
        self.assertIn("адресной строки", prompt)
        self.assertEqual(
            context.user_data["flow"]["step"],
            "mesh_authorization_url",
        )

    async def test_registration_forwards_profile_and_link_to_site_api(self):
        update, message = build_update()
        context = FakeContext()

        await student_bot.start(update, context)
        self.assertEqual(context.user_data["flow"]["step"], "privacy")
        self.assertIn("автоматизацию", message.replies[-1])

        query = SimpleNamespace(
            data="student_privacy:accept",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        callback_update = SimpleNamespace(
            callback_query=query,
            effective_chat=update.effective_chat,
            effective_user=update.effective_user,
        )
        await student_bot.handle_callback(callback_update, context)
        mode_query = SimpleNamespace(
            data="student_mode:general",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        callback_update.callback_query = mode_query
        await student_bot.handle_callback(callback_update, context)

        api_response = {
            "events": [{"text": "Site terms"}],
            "active": True,
        }
        with patch.object(
            student_bot,
            "call_site_api",
            new=AsyncMock(return_value=api_response),
        ) as call_api:
            for value in (
                "https://example.com/demo",
                "Ada",
                "Lovelace",
                "10",
            ):
                text_update, _ = build_update(value)
                text_update.effective_chat = update.effective_chat
                text_update.effective_user = update.effective_user
                await student_bot.handle_text(text_update, context)

        call_api.assert_awaited_once_with(
            "POST",
            "/sessions/123/open",
            {
                "owner_user_id": 123,
                "url": "https://example.com/demo",
                "participant": {
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "class_name": "10",
                },
            },
        )
        self.assertEqual(context.user_data["flow"]["step"], "active")
        self.assertEqual(
            context.bot.send_message.await_args.kwargs["text"],
            "Site terms",
        )

    async def test_answer_command_is_forwarded_without_changing_user_text(self):
        update, _message = build_update("/answer 2")
        context = FakeContext()
        context.user_data["flow"] = {"step": "active"}
        context.args = ["сорок", "два"]

        with patch.object(
            student_bot,
            "call_site_api",
            new=AsyncMock(return_value={"events": []}),
        ) as call_api:
            await student_bot.answer(update, context)

        call_api.assert_awaited_once_with(
            "POST",
            "/sessions/123/message",
            {"owner_user_id": 123, "text": "/answer сорок два"},
        )

    async def test_auto_command_explains_pretest_mode_selection(self):
        update, _message = build_update("/auto")
        context = FakeContext()

        await student_bot.auto_answer(update, context)

        self.assertIn(
            "перед запуском теста",
            _message.replies[0],
        )

    async def test_pretest_mode_callback_is_forwarded_to_site_api(self):
        query = SimpleNamespace(
            data="test_mode:auto",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update, _ = build_update()
        update.callback_query = query
        context = FakeContext()
        context.user_data["flow"] = {"step": "active"}

        with patch.object(
            student_bot,
            "call_site_api",
            new=AsyncMock(return_value={"events": []}),
        ) as call_api:
            await student_bot.handle_callback(update, context)

        call_api.assert_awaited_once_with(
            "POST",
            "/sessions/123/action",
            {
                "owner_user_id": 123,
                "callback_data": "test_mode:auto",
            },
        )

    async def test_start_requests_access_for_non_owner(self):
        update, message = build_update(user_id=456)
        context = FakeContext()

        await student_bot.start(update, context)

        self.assertIn("ожидает решения", message.replies[0])
        self.assertNotIn("flow", context.user_data)
        self.assertEqual(student_bot.get_access_status(456), "pending")
        context.bot.send_message.assert_awaited_once()
        markup = context.bot.send_message.await_args.kwargs["reply_markup"]
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            "access:approve:456",
        )

    async def test_owner_approves_access_request_from_callback(self):
        student_bot.update_access_status(456, "pending")
        query = SimpleNamespace(
            data="access:approve:456",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update, _ = build_update()
        update.callback_query = query
        context = FakeContext()

        await student_bot.handle_callback(update, context)

        query.answer.assert_awaited_once_with("Доступ выдан.")
        self.assertEqual(student_bot.get_access_status(456), "approved")
        context.bot.send_message.assert_awaited_once_with(
            chat_id=456,
            text="Владелец выдал вам доступ на 1 день. Отправьте /start.",
        )
        with sqlite3.connect(student_bot.access_db_path()) as connection:
            expires_at = connection.execute(
                "SELECT expires_at FROM bot_access WHERE user_id = 456"
            ).fetchone()[0]
        self.assertGreater(
            expires_at,
            int(datetime.now(timezone.utc).timestamp()),
        )

        requester_update, requester_message = build_update(
            "/start",
            user_id=456,
        )
        await student_bot.start(requester_update, context)
        self.assertIn("условия обработки данных", requester_message.replies[0])

    async def test_allow_command_requires_and_applies_positive_duration(self):
        update, message = build_update("/allow 456 2")
        context = FakeContext()
        context.args = ["456", "2"]
        started_at = int(datetime.now(timezone.utc).timestamp())

        await student_bot.allow_user(update, context)

        self.assertIn("на 2 дн.", message.replies[0])
        self.assertEqual(student_bot.get_access_status(456), "approved")
        with sqlite3.connect(student_bot.access_db_path()) as connection:
            expires_at = connection.execute(
                "SELECT expires_at FROM bot_access WHERE user_id = 456"
            ).fetchone()[0]
        finished_at = int(datetime.now(timezone.utc).timestamp())
        two_days = 2 * 24 * 60 * 60
        self.assertGreaterEqual(expires_at, started_at + two_days)
        self.assertLessEqual(expires_at, finished_at + two_days)

    async def test_expired_access_is_denied(self):
        student_bot.update_access_status(456, "approved", duration_days=1)
        with sqlite3.connect(student_bot.access_db_path()) as connection:
            connection.execute(
                "UPDATE bot_access SET expires_at = 0 WHERE user_id = 456"
            )

        update, message = build_update("/start", user_id=456)
        await student_bot.start(update, FakeContext())

        self.assertEqual(student_bot.get_access_status(456), "expired")
        self.assertIn("Срок доступа истёк", message.replies[0])

    async def test_migration_expires_legacy_unlimited_access(self):
        legacy_db_path = f"{self.temp_dir.name}/legacy.sqlite3"
        with sqlite3.connect(legacy_db_path) as connection:
            connection.execute(
                """
                CREATE TABLE bot_access (
                    user_id INTEGER PRIMARY KEY,
                    status TEXT NOT NULL,
                    username TEXT,
                    display_name TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute(
                "INSERT INTO bot_access (user_id, status) VALUES (456, 'approved')"
            )

        with patch.dict(os.environ, {"BOT_ACCESS_DB_PATH": legacy_db_path}):
            student_bot.initialize_access_store()
            self.assertEqual(student_bot.get_access_status(456), "expired")

    async def test_allow_command_rejects_missing_or_non_positive_duration(self):
        update, message = build_update("/allow 456 0")
        context = FakeContext()
        context.args = ["456", "0"]

        await student_bot.allow_user(update, context)

        self.assertIn("положительным целым числом", message.replies[0])
        self.assertIsNone(student_bot.get_access_status(456))

        context.args = ["456"]
        await student_bot.allow_user(update, context)
        self.assertIn("/allow Telegram_ID количество_дней", message.replies[-1])

    async def test_denied_user_cannot_create_another_request(self):
        student_bot.update_access_status(456, "denied")
        update, message = build_update(user_id=456)
        context = FakeContext()

        await student_bot.start(update, context)

        self.assertIn("отклонил", message.replies[0])
        context.bot.send_message.assert_not_awaited()
        self.assertNotIn("flow", context.user_data)


if __name__ == "__main__":
    unittest.main()
