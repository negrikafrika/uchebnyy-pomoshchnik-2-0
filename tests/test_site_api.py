import asyncio
import hashlib
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ["SITE_API_TOKEN"] = "test-internal-token-for-unit-tests-only"

from fastapi.testclient import TestClient

import site_api
import student_bot


class SiteApiTests(unittest.TestCase):
    def setUp(self):
        self.bot_environment = patch.dict(
            os.environ,
            {
                name: ""
                for name in (
                    "STUDENT_BOT_TOKEN",
                    "TELEGRAM_BOT_TOKEN",
                    "TELEGRAM_TOKEN",
                    "BOT_TOKEN",
                    "TOKEN",
                )
            },
        )
        self.bot_environment.start()
        self.client_context = TestClient(site_api.app)
        self.client = self.client_context.__enter__()
        self.headers = {
            "X-Site-Api-Key": "test-internal-token-for-unit-tests-only"
        }

    def tearDown(self):
        site_api.site.sessions.clear()
        site_api.contexts.clear()
        site_api.event_buffers.clear()
        self.client_context.__exit__(None, None, None)
        self.bot_environment.stop()

    def test_timer_text_is_parsed_as_minutes_or_hours(self):
        self.assertEqual(site_api.site.parse_timer_seconds("Осталось 12:34"), 754)
        self.assertEqual(site_api.site.parse_timer_seconds("01:02:03"), 3723)
        self.assertEqual(site_api.site.parse_timer_seconds("00:00"), 0)
        self.assertIsNone(site_api.site.parse_timer_seconds("12:99"))

    def test_root_identifies_public_browser_service(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "service": "student-bot-browser",
                "status": "ok",
                "health": "/health",
            },
        )

    def test_legacy_start_message_matches_current_registration_flow(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(message=message)

        asyncio.run(site_api.site.start(update, None))

        text = message.reply_text.await_args.args[0]
        self.assertIn("каждое отдельным сообщением", text)
        self.assertIn("Автоматически (ИИ)", text)
        self.assertNotIn("Имя | Фамилия | Класс", text)

    def test_api_lifespan_starts_and_stops_embedded_telegram_bot(self):
        updater = SimpleNamespace(
            running=True,
            start_polling=AsyncMock(),
            stop=AsyncMock(),
        )
        telegram_app = SimpleNamespace(
            updater=updater,
            running=True,
            initialize=AsyncMock(),
            start=AsyncMock(),
            stop=AsyncMock(),
            shutdown=AsyncMock(),
        )

        async def run_lifespan():
            with (
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token"}),
                patch.object(
                    student_bot,
                    "build_application",
                    return_value=telegram_app,
                ) as build_application,
            ):
                async with site_api.lifespan(site_api.app):
                    build_application.assert_called_once_with()
                    telegram_app.initialize.assert_awaited_once_with()
                    telegram_app.start.assert_awaited_once_with()
                    updater.start_polling.assert_awaited_once_with()
                updater.stop.assert_awaited_once_with()
                telegram_app.stop.assert_awaited_once_with()
                telegram_app.shutdown.assert_awaited_once_with()

        asyncio.run(run_lifespan())

    def test_mesh_auth_starts_protected_account_login(self):
        auth_url = "https://mesh.example.ru/mesh-auth#one-time-token"
        with (
            patch.dict(
                os.environ,
                {
                    "MESH_AUTH_BASE_URL": "https://mesh.example.ru",
                    "YAKLASS_AUTH_BASE_URL": "",
                },
            ),
            patch.object(
                site_api.site,
                "open_mesh_auth_session",
                new=AsyncMock(return_value=auth_url),
            ) as open_auth,
        ):
            response = self.client.post(
                "/sessions/123/mesh/auth",
                headers=self.headers,
                json={"owner_user_id": 123},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"auth_url": auth_url})
        open_auth.assert_awaited_once_with(
            123,
            123,
            "https://mesh.example.ru",
        )

    def test_mesh_auth_does_not_fall_back_to_yaklass_configuration(self):
        with patch.dict(
            os.environ,
            {
                "MESH_AUTH_BASE_URL": "",
                "YAKLASS_AUTH_BASE_URL": "https://yaklass.example.ru",
            },
        ):
            response = self.client.post(
                "/sessions/123/mesh/auth",
                headers=self.headers,
                json={"owner_user_id": 123},
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn("MESH_AUTH_BASE_URL", response.json()["detail"])

    def test_yaklass_auth_uses_its_own_configuration_and_route(self):
        auth_url = "https://yaklass.example.ru/yaklass-auth#one-time-token"
        with (
            patch.dict(
                os.environ,
                {
                    "MESH_AUTH_BASE_URL": "",
                    "YAKLASS_AUTH_BASE_URL": "https://yaklass.example.ru",
                },
            ),
            patch.object(
                site_api.site,
                "open_yaklass_auth_session",
                new=AsyncMock(return_value=auth_url),
            ) as open_auth,
        ):
            response = self.client.post(
                "/sessions/123/yaklass/auth",
                headers=self.headers,
                json={"owner_user_id": 123},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"auth_url": auth_url})
        open_auth.assert_awaited_once_with(
            123,
            123,
            "https://yaklass.example.ru",
        )

    def test_mesh_login_token_cannot_be_exchanged_through_yaklass_route(self):
        token = "mesh-one-time-login-token-with-enough-length"
        site_api.site.sessions[123] = {
            "site_mode": "mesh_auth",
            "account_login_token_hash": hashlib.sha256(
                token.encode()
            ).hexdigest(),
            "account_login_expires_at": time.time() + 60,
            "account_login_exchanged": False,
        }
        with (
            patch.dict(
                os.environ,
                {
                    "MESH_AUTH_BASE_URL": "https://mesh.example.ru",
                    "YAKLASS_AUTH_BASE_URL": "https://yaklass.example.ru",
                },
            ),
        ):
            response = self.client.post(
                "/yaklass-auth/exchange",
                headers={"Origin": "https://yaklass.example.ru"},
                json={"token": token},
            )

        self.assertEqual(response.status_code, 401)

    def test_mesh_login_exchange_sets_mesh_scoped_cookie(self):
        token = "mesh-one-time-login-token-with-enough-length"
        site_api.site.sessions[123] = {
            "site_mode": "mesh_auth",
            "account_login_token_hash": hashlib.sha256(
                token.encode()
            ).hexdigest(),
            "account_login_expires_at": time.time() + 60,
            "account_login_exchanged": False,
        }
        with patch.dict(
            os.environ,
            {"MESH_AUTH_BASE_URL": "https://mesh.example.ru"},
        ):
            response = self.client.post(
                "/mesh-auth/exchange",
                headers={"Origin": "https://mesh.example.ru"},
                json={"token": token},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("mesh_auth_session=", response.headers["set-cookie"])
        self.assertIn("Path=/mesh-auth", response.headers["set-cookie"])

    def test_mesh_login_link_uses_mesh_auth_path(self):
        page = SimpleNamespace(
            route=AsyncMock(),
            goto=AsyncMock(),
        )
        browser = SimpleNamespace(
            new_page=AsyncMock(return_value=page),
        )
        playwright = SimpleNamespace(
            chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)),
            stop=AsyncMock(),
        )
        playwright_manager = SimpleNamespace(
            start=AsyncMock(return_value=playwright),
        )

        with (
            patch.object(site_api.site, "close_session", new=AsyncMock()),
            patch.object(
                site_api.site,
                "async_playwright",
                return_value=playwright_manager,
            ),
        ):
            auth_url = asyncio.run(
                site_api.site.open_mesh_auth_session(
                    123,
                    123,
                    "https://mesh.example.ru",
                )
            )

        self.assertTrue(auth_url.startswith("https://mesh.example.ru/mesh-auth#"))
        self.assertEqual(site_api.site.sessions[123]["site_mode"], "mesh_auth")

    def test_mesh_open_accepts_authenticated_session_without_bearer_token(self):
        with patch.object(
            site_api.site,
            "open_mesh_session",
            new=AsyncMock(),
        ) as open_mesh:
            response = self.client.post(
                "/sessions/123/mesh/open",
                headers=self.headers,
                json={
                    "owner_user_id": 123,
                    "assignment_url": (
                        "https://school.mos.ru/v2/assignment/456"
                    ),
                    "date": "2026-12-03",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            open_mesh.await_args.args[2:],
            (
                "https://school.mos.ru/v2/assignment/456",
                "2026-12-03",
            ),
        )

    def test_mesh_open_reuses_logged_in_browser_session(self):
        page = SimpleNamespace(
            goto=AsyncMock(),
            wait_for_timeout=AsyncMock(),
            evaluate=AsyncMock(return_value=[{"text": "Моё ЦДЗ"}]),
        )
        session = {
            "site_mode": "mesh_auth",
            "owner_user_id": 123,
            "account_auth_ready": True,
            "page": page,
        }
        site_api.site.sessions[123] = session
        update = site_api.TransportUpdate(123, 123)
        context = site_api.TransportContext(123)
        assignment_url = "https://school.mos.ru/v2/assignment/456"

        with patch.object(
            site_api.site,
            "is_allowed_url",
            new=AsyncMock(return_value=True),
        ):
            asyncio.run(
                site_api.site.open_mesh_session(
                    update,
                    context,
                    assignment_url,
                    "2026-12-03",
                )
            )

        page.goto.assert_awaited_once_with(
            assignment_url,
            wait_until="domcontentloaded",
            timeout=30000,
        )
        self.assertEqual(session["site_mode"], "mesh")
        self.assertEqual(session["mesh_date"], "2026-12-03")
        self.assertEqual(session["mesh_elements"], [{"text": "Моё ЦДЗ"}])

    def test_question_text_selection_prefers_nearby_bold_question(self):
        question = site_api.site.select_question_text(
            [
                {
                    "text": "Выберите верное утверждение?",
                    "bold": False,
                    "bottom": 80,
                },
                {
                    "text": "Как называется процесс?",
                    "bold": True,
                    "bottom": 120,
                },
            ]
        )

        self.assertEqual(question, "Как называется процесс?")

    def test_question_text_selection_uses_question_cues_without_bold(self):
        question = site_api.site.select_question_text(
            [
                {"text": "Задание 3", "bold": False, "bottom": 80},
                {
                    "text": "Выберите все за исключением одного варианта",
                    "bold": False,
                    "bottom": 100,
                },
            ]
        )

        self.assertEqual(
            question,
            "Выберите все за исключением одного варианта",
        )

    def test_question_text_selection_does_not_fall_back_to_page_text(self):
        self.assertIsNone(
            site_api.site.select_question_text(
                [{"text": "Текст инструкции", "bold": False, "bottom": 100}]
            )
        )

    def test_ai_answer_options_are_filtered_by_wcag_contrast(self):
        options = site_api.site.filter_answer_options_by_contrast(
            [
                {"text": "Низкий контраст", "contrast_ratio": 4.49},
                {"text": "Читаемый вариант", "contrast_ratio": 4.5},
                {"text": "Без измеренного контраста"},
                {"text": "Сохранён исходный номер", "contrast_ratio": 7},
            ]
        )

        self.assertEqual(
            options,
            [
                {"position": 2, "text": "Читаемый вариант"},
                {"position": 4, "text": "Сохранён исходный номер"},
            ],
        )

    def test_estimated_timer_stops_at_selected_remaining_percentage(self):
        session = {
            "auto_run": {
                "timer_mode": "estimated",
                "threshold_percent": 20,
                "duration_seconds": 600,
                "started_at": time.monotonic() - 481,
            }
        }
        reached, error = asyncio.run(
            site_api.site.is_auto_threshold_reached(session)
        )
        self.assertTrue(reached)
        self.assertIsNone(error)

    def test_elapsed_schedule_uses_time_since_test_start(self):
        session = {
            "auto_run": {
                "timer_mode": "elapsed",
                "duration_seconds": 900,
                "started_at": time.monotonic() - 901,
            }
        }
        reached, error = asyncio.run(
            site_api.site.is_auto_threshold_reached(session)
        )
        self.assertTrue(reached)
        self.assertIsNone(error)

    def test_auto_threshold_submits_test(self):
        auto_run = {
            "status": "running",
            "timer_mode": "estimated",
            "threshold_percent": 20,
            "duration_seconds": 600,
            "started_at": 100,
        }
        session = {
            "owner_user_id": 123,
            "site_mode": "generic",
            "test_started": True,
            "auto_run": auto_run,
            "page": object(),
        }
        site_api.site.sessions[123] = session

        class FakeMessage:
            async def reply_text(self, _text):
                pass

        update = type(
            "FakeUpdate",
            (),
            {
                "effective_chat": type("Chat", (), {"id": 123})(),
                "effective_user": type("User", (), {"id": 123})(),
                "message": FakeMessage(),
            },
        )()
        context = site_api.TransportContext(123)
        with (
            patch.object(
                site_api.site,
                "is_auto_threshold_reached",
                return_value=(True, None),
            ),
            patch.object(
                site_api.site,
                "submit_test",
                new=AsyncMock(return_value=("submitted", None)),
            ),
        ):
            asyncio.run(site_api.site.auto_answer(update, context))

        self.assertTrue(session["test_submitted"])
        self.assertEqual(auto_run["status"], "stopped")

    def test_api_requires_internal_secret(self):
        response = self.client.post(
            "/sessions/123/open",
            json={
                "owner_user_id": 123,
                "url": "https://example.com/test",
                "participant": {
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "class_name": "10",
                },
            },
        )
        self.assertEqual(response.status_code, 401)

    def test_open_forwards_profile_and_returns_site_events(self):
        async def fake_open(update, context, url):
            self.assertEqual(url, "https://example.com/test")
            site_api.site.sessions[123] = {"owner_user_id": 123}
            self.assertEqual(
                context.user_data["participant"],
                {
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "class_name": "10",
                },
            )
            self.assertTrue(context.user_data["api_transport"])
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="Consent required",
                reply_markup=site_api.site.SITE_CONSENT_KEYBOARD,
            )

        with patch.object(site_api.site, "set_open_test_url", fake_open):
            response = self.client.post(
                "/sessions/123/open",
                headers=self.headers,
                json={
                    "owner_user_id": 123,
                    "url": "https://example.com/test",
                    "participant": {
                        "first_name": "Ada",
                        "last_name": "Lovelace",
                        "class_name": "10",
                    },
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["events"],
            [{
                "text": "Consent required",
                "buttons": [
                    [{
                        "text": "Я согласен(на) с условиями",
                        "callback_data": "site_consent:accept",
                        "url": None,
                    }],
                    [{
                        "text": "Отмена",
                        "callback_data": "site_consent:cancel",
                        "url": None,
                    }],
                ],
            }],
        )
        self.assertTrue(response.json()["active"])

    def test_other_user_cannot_send_session_messages(self):
        site_api.site.sessions[123] = {"owner_user_id": 123}
        response = self.client.post(
            "/sessions/123/message",
            headers=self.headers,
            json={"owner_user_id": 456, "text": "answer"},
        )
        self.assertEqual(response.status_code, 403)

    def test_answer_command_is_forwarded_to_existing_answer_handler(self):
        site_api.site.sessions[123] = {
            "owner_user_id": 123,
            "test_started": True,
        }

        async def fake_answer(update, _context):
            self.assertEqual(update.message.text, "/answer 2")

        with patch.object(site_api.site, "answer", fake_answer):
            response = self.client.post(
                "/sessions/123/message",
                headers=self.headers,
                json={"owner_user_id": 123, "text": "/answer 2"},
            )

        self.assertEqual(response.status_code, 200)

    def test_auto_step_is_forwarded_to_existing_auto_handler(self):
        site_api.site.sessions[123] = {
            "owner_user_id": 123,
            "test_started": True,
            "auto_run": {"status": "running"},
        }

        async def fake_auto(update, _context):
            self.assertEqual(update.message.text, "/auto-step")

        with patch.object(site_api.site, "auto_answer", fake_auto):
            response = self.client.post(
                "/sessions/123/message",
                headers=self.headers,
                json={"owner_user_id": 123, "text": "/auto-step"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["auto_status"]["status"], "running")

    def test_auto_configuration_requires_session_owner(self):
        site_api.site.sessions[123] = {"owner_user_id": 123}
        response = self.client.post(
            "/sessions/123/auto/config",
            headers=self.headers,
            json={
                "owner_user_id": 456,
                "mode": "percent",
                "threshold_percent": 20,
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_auto_configuration_forwards_elapsed_submission_time(self):
        site_api.site.sessions[123] = {
            "owner_user_id": 123,
            "site_mode": "generic",
            "test_started": True,
        }
        with patch.object(
            site_api.site,
            "configure_auto_run",
            new=AsyncMock(
                return_value={
                    "started": True,
                    "timer_detected": False,
                    "duration_minutes": 15,
                }
            ),
        ) as configure:
            response = self.client.post(
                "/sessions/123/auto/config",
                headers=self.headers,
                json={
                    "owner_user_id": 123,
                    "mode": "elapsed",
                    "duration_minutes": 15,
                },
            )

        self.assertEqual(response.status_code, 200)
        configure.assert_awaited_once_with(123, "elapsed", None, 15)

    def test_pretest_mode_choice_is_forwarded_to_handler(self):
        site_api.site.sessions[123] = {
            "owner_user_id": 123,
            "site_mode": "clearexam",
            "awaiting_start_confirmation": True,
        }

        async def fake_setup(update, _context):
            self.assertEqual(
                update.callback_query.data,
                "test_mode:auto",
            )

        with patch.object(site_api.site, "handle_test_setup", fake_setup):
            response = self.client.post(
                "/sessions/123/action",
                headers=self.headers,
                json={
                    "owner_user_id": 123,
                    "callback_data": "test_mode:auto",
                },
            )

        self.assertEqual(response.status_code, 200)

    def test_site_consent_callback_is_forwarded_and_returns_messages(self):
        site_api.site.sessions[123] = {"owner_user_id": 123}

        async def fake_consent(update, context):
            self.assertEqual(
                update.callback_query.data,
                "site_consent:accept",
            )
            await context.bot.send_message(
                chat_id=123,
                text="Consent applied",
            )

        with patch.object(site_api.site, "handle_site_consent", fake_consent):
            response = self.client.post(
                "/sessions/123/action",
                headers=self.headers,
                json={
                    "owner_user_id": 123,
                    "callback_data": "site_consent:accept",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["events"],
            [{"text": "Consent applied"}],
        )


if __name__ == "__main__":
    unittest.main()
