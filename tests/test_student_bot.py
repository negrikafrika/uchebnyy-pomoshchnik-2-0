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


def build_update(text=""):
    message = FakeMessage(text)
    return (
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=123, type="private"),
            effective_user=SimpleNamespace(id=123),
            effective_message=message,
        ),
        message,
    )


class StudentBotTests(unittest.IsolatedAsyncioTestCase):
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
        context.bot.send_message.assert_awaited_once()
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


if __name__ == "__main__":
    unittest.main()
