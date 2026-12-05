import asyncio
import base64
from datetime import datetime, timezone
from io import BytesIO
import logging
import os
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, User
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logger = logging.getLogger(__name__)
API_URL = os.getenv(
    "SITE_API_URL",
    f"http://127.0.0.1:{os.getenv('PORT', '10000')}",
).rstrip("/")
API_TOKEN = os.getenv("SITE_API_TOKEN", "")
BOT_TOKEN = (
    os.getenv("STUDENT_BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("TOKEN")
)
OWNER_ID_ENV = "TELEGRAM_OWNER_ID"
ACCESS_DB_ENV = "BOT_ACCESS_DB_PATH"
SECONDS_PER_DAY = 24 * 60 * 60
MAX_SQLITE_INTEGER = 2**63 - 1

PRIVACY_KEYBOARD = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton(
                "Согласен(на) и продолжить",
                callback_data="student_privacy:accept",
            )
        ],
        [
            InlineKeyboardButton(
                "Отмена",
                callback_data="student_privacy:cancel",
            )
        ],
    ]
)

MODE_KEYBOARD = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton(
                "ЦДЗ МЭШ",
                callback_data="student_mode:mesh",
            ),
            InlineKeyboardButton(
                "Общий тест",
                callback_data="student_mode:general",
            ),
        ],
        [
            InlineKeyboardButton(
                "Якласс",
                callback_data="student_mode:yaklass",
            )
        ],
        [
            InlineKeyboardButton(
                "Отмена",
                callback_data="student_mode:cancel",
            )
        ],
    ]
)
def is_private_chat(update: Update) -> bool:
    return bool(
        update.effective_chat
        and update.effective_chat.type == "private"
        and update.effective_user
    )


def configured_owner_id() -> int | None:
    owner_id = os.getenv(OWNER_ID_ENV, "")
    if not owner_id.isdecimal():
        return None
    try:
        configured_id = int(owner_id)
    except ValueError:
        return None
    return configured_id if configured_id > 0 else None


def is_owner(update: Update) -> bool:
    owner_id = configured_owner_id()
    return bool(
        owner_id and update.effective_user and update.effective_user.id == owner_id
    )


def is_admin_user(user_id: int) -> bool:
    with sqlite3.connect(access_db_path()) as connection:
        row = connection.execute(
            "SELECT 1 FROM bot_admins WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return row is not None


def validate_owner_id() -> None:
    if configured_owner_id() is None:
        raise RuntimeError(
            f"Set {OWNER_ID_ENV} to your numeric Telegram user ID."
        )


def access_db_path() -> str:
    return os.getenv(
        ACCESS_DB_ENV,
        str(Path(__file__).resolve().with_name("bot_access.sqlite3")),
    )


def initialize_access_store() -> None:
    with sqlite3.connect(access_db_path()) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_access (
                user_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL
                    CHECK (status IN ('pending', 'approved', 'denied')),
                username TEXT,
                display_name TEXT,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                expires_at INTEGER
            )
            """
        )
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(bot_access)")
        }
        if "expires_at" not in columns:
            connection.execute(
                "ALTER TABLE bot_access ADD COLUMN expires_at INTEGER"
            )
        connection.execute(
            """
            UPDATE bot_access
            SET expires_at = 0
            WHERE status = 'approved' AND expires_at IS NULL
            """
        )
        connection.execute("DROP TABLE IF EXISTS mesh_sessions")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_admins (
                user_id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )


def add_admin_user(user_id: int) -> bool:
    with sqlite3.connect(access_db_path()) as connection:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO bot_admins (user_id) VALUES (?)",
            (user_id,),
        )
    return cursor.rowcount == 1


def remove_admin_user(user_id: int) -> bool:
    with sqlite3.connect(access_db_path()) as connection:
        cursor = connection.execute(
            "DELETE FROM bot_admins WHERE user_id = ?",
            (user_id,),
        )
    return cursor.rowcount == 1


def get_access_status(user_id: int) -> str | None:
    with sqlite3.connect(access_db_path()) as connection:
        row = connection.execute(
            "SELECT status, expires_at FROM bot_access WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    if row[0] == "approved" and (
        row[1] is None or row[1] <= int(datetime.now(timezone.utc).timestamp())
    ):
        return "expired"
    return row[0]


def request_access(user: User) -> tuple[str, bool]:
    with sqlite3.connect(access_db_path()) as connection:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO bot_access
                (user_id, status, username, display_name)
            VALUES (?, 'pending', ?, ?)
            """,
            (user.id, user.username, user.full_name),
        )
        row = connection.execute(
            "SELECT status FROM bot_access WHERE user_id = ?",
            (user.id,),
        ).fetchone()
    return row[0], cursor.rowcount == 1


def update_access_status(
    user_id: int,
    status: str,
    duration_days: int | None = None,
) -> None:
    expires_at = None
    if status == "approved":
        if duration_days is None or duration_days <= 0:
            raise ValueError("Для доступа нужно указать положительное число дней")
        now = int(datetime.now(timezone.utc).timestamp())
        if duration_days > (MAX_SQLITE_INTEGER - now) // SECONDS_PER_DAY:
            raise ValueError("Срок доступа слишком большой")
        expires_at = now + duration_days * SECONDS_PER_DAY

    with sqlite3.connect(access_db_path()) as connection:
        connection.execute(
            """
            INSERT INTO bot_access (user_id, status, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                status = excluded.status,
                expires_at = excluded.expires_at,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, status, expires_at),
        )


def list_pending_access_requests() -> list[tuple[int, str | None, str | None]]:
    with sqlite3.connect(access_db_path()) as connection:
        return connection.execute(
            """
            SELECT user_id, username, display_name
            FROM bot_access
            WHERE status = 'pending'
            ORDER BY updated_at
            LIMIT 20
            """
        ).fetchall()


async def ensure_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not is_private_chat(update):
        if update.effective_message:
            await update.effective_message.reply_text(
                "Откройте бота в личном чате."
            )
        return False
    if (
        is_owner(update)
        or get_access_status(update.effective_user.id) == "approved"
    ):
        return True

    user = update.effective_user
    if get_access_status(user.id) == "expired":
        if update.effective_message:
            await update.effective_message.reply_text(
                "Срок доступа истёк. Обратитесь к владельцу для продления."
            )
        return False

    status, created = request_access(user)
    if status == "pending":
        message = "Заявка сохранена и ожидает решения владельца."
        if created:
            owner_id = configured_owner_id()
            keyboard = InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton(
                        "Разрешить",
                        callback_data=f"access:approve:{user.id}",
                    ),
                    InlineKeyboardButton(
                        "Отклонить",
                        callback_data=f"access:deny:{user.id}",
                    ),
                ]]
            )
            try:
                await context.bot.send_message(
                    chat_id=owner_id,
                    text=(
                        "Запрос доступа к боту\n"
                        f"ID: {user.id}\n"
                        f"Имя: {user.full_name}\n"
                        f"Username: @{user.username or 'не указан'}"
                    ),
                    reply_markup=keyboard,
                )
            except TelegramError:
                logger.exception(
                    "Could not notify the owner about access request %s",
                    user.id,
                )
    else:
        message = "Владелец отклонил запрос на доступ."

    if update.callback_query:
        await update.callback_query.answer(message, show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text(message)
    return False


async def call_site_api(
    method: str,
    path: str,
    payload: dict | None = None,
) -> dict:
    if not API_TOKEN:
        raise RuntimeError("SITE_API_TOKEN is not configured")
    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.request(
            method,
            f"{API_URL}{path}",
            json=payload,
            headers={"X-Site-Api-Key": API_TOKEN},
        )
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError("Site API returned an invalid response")
    return result


async def deliver_site_events(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    response: dict,
):
    events = response.get("events", [])
    if not isinstance(events, list):
        logger.error("Site API returned an invalid event list")
        await context.bot.send_message(
            chat_id=chat_id,
            text="Не удалось получить ответ от сайта. Попробуйте ещё раз.",
        )
        return

    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("text"), str):
            logger.error("Site API returned an invalid event")
            continue

        photo_base64 = event.get("photo_base64")
        if isinstance(photo_base64, str) and photo_base64:
            try:
                await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=BytesIO(base64.b64decode(photo_base64)),
                    caption=event["text"],
                )
                continue
            except Exception:
                logger.exception("Could not deliver MESH screenshot")

        keyboard_rows = []
        for row in event.get("buttons", []):
            if not isinstance(row, list):
                continue
            buttons = []
            for button in row:
                if not isinstance(button, dict) or not button.get("text"):
                    continue
                callback_data = button.get("callback_data")
                url = button.get("url")
                if callback_data:
                    buttons.append(
                        InlineKeyboardButton(
                            str(button["text"])[:64],
                            callback_data=str(callback_data)[:64],
                        )
                    )
                elif url:
                    buttons.append(
                        InlineKeyboardButton(
                            str(button["text"])[:64],
                            url=str(url)[:2048],
                        )
                    )
            if buttons:
                keyboard_rows.append(buttons)

        await context.bot.send_message(
            chat_id=chat_id,
            text=event["text"],
            parse_mode=event.get("parse_mode"),
            reply_markup=(
                InlineKeyboardMarkup(keyboard_rows)
                if keyboard_rows
                else None
            ),
        )


async def report_site_api_error(
    update: Update,
    exc: Exception,
):
    logger.exception("Site API request failed")
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        try:
            response_body = exc.response.json()
        except ValueError:
            response_body = {}
        detail = (
            response_body.get("detail", "")
            if isinstance(response_body, dict)
            else ""
        )
        if not isinstance(detail, str):
            detail = ""
        if status == 401:
            message = (
                "Браузерный сервис отклонил внутренний ключ. Проверьте, что "
                "SITE_API_TOKEN одинаковый в сервисах student-bot и site-api "
                "и содержит не менее 32 символов."
            )
        elif status == 503 and "_AUTH_BASE_URL" in detail:
            environment_name = (
                "MESH_AUTH_BASE_URL"
                if "MESH_AUTH_BASE_URL" in detail
                else "YAKLASS_AUTH_BASE_URL"
            )
            site_name = (
                "МЭШ" if environment_name.startswith("MESH") else "Якласс"
            )
            message = (
                f"Для входа в {site_name} администратору нужно задать "
                f"{environment_name}: публичный HTTPS-адрес приложения "
                "без пути, ведущий на site-api, затем перезапустить сервисы."
            )
        elif status == 503 and "SITE_API_TOKEN" in detail:
            message = (
                "В site-api не настроен SITE_API_TOKEN длиной не менее "
                "32 символов. Укажите одинаковое значение в обоих сервисах "
                "и перезапустите их."
            )
        elif status == 403:
            message = (
                "Браузерный сервис запретил запрос. Проверьте настройки "
                "доступа и логи site-api."
            )
        elif status == 503:
            message = (
                "Браузерный сервис временно недоступен. Проверьте его "
                "состояние и логи запуска."
            )
        else:
            message = f"Браузерный сервис вернул ошибку ({status})."
    elif isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
        message = "Браузерный сервис сейчас недоступен. Попробуйте позже."
    else:
        message = "Не удалось связаться с браузерным сервисом."
    await update.effective_message.reply_text(message)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return

    if context.user_data.get("flow", {}).get("step") == "active":
        await update.effective_message.reply_text(
            "У вас уже открыта сессия. Завершите её командой /close перед "
            "перезапуском анкеты."
        )
        return

    context.user_data.clear()
    context.user_data["flow"] = {"step": "privacy"}
    await update.effective_message.reply_text(
        "Перед началом прочитайте условия обработки данных. Бот передаст "
        "браузерному сервису ссылку, ваши имя, фамилию и класс, а также "
        "сообщения с вашим ответом. Видимый текст страницы может быть "
        "передан настроенному оператором ИИ-сервису для распознавания "
        "страницы, сопоставления ответа и по команде /auto последовательного "
        "выбора ответов и сдачи теста в выбранное время. Бот не должен "
        "использоваться там, где правила запрещают автоматизацию или такую "
        "помощь. Нажимая «Согласен(на)», вы подтверждаете согласие на эту "
        "обработку; согласие с условиями самого сайта запрашивается отдельно.",
        reply_markup=PRIVACY_KEYBOARD,
    )


async def open_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return

    if not context.user_data.get("participant"):
        await start(update, context)
        return

    context.user_data["flow"] = {"step": "url"}
    await update.effective_message.reply_text(
        "Отправьте публичную ссылку на разрешённый демонстрационный тест."
    )


async def open_site_session(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
):
    chat_id = update.effective_chat.id
    payload = {
        "owner_user_id": update.effective_user.id,
        "url": url,
        "participant": context.user_data["participant"],
    }
    try:
        response = await call_site_api(
            "POST",
            f"/sessions/{chat_id}/open",
            payload,
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        context.user_data["pending_url"] = url
        context.user_data["flow"] = {"step": "url"}
        await report_site_api_error(update, exc)
        return

    if response.get("active"):
        context.user_data["flow"] = {"step": "active"}
        context.user_data["site_chat_id"] = chat_id
        context.user_data.pop("pending_url", None)
    else:
        context.user_data["flow"] = {"step": "url"}
    await deliver_site_events(chat_id, context, response)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return

    text = (update.effective_message.text or "").strip()
    flow = context.user_data.get("flow", {})
    step = flow.get("step")

    if step == "mesh_url":
        try:
            parsed = urlparse(text)
            hostname = (parsed.hostname or "").lower()
        except ValueError:
            parsed = None
            hostname = ""
        if (
            not parsed
            or parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or hostname != "school.mos.ru"
        ):
            await update.effective_message.reply_text(
                "Отправьте ссылку на ЦДЗ с домена school.mos.ru."
            )
            return
        context.user_data["mesh_assignment_url"] = text
        flow["step"] = "mesh_date"
        await update.effective_message.reply_text(
            "Теперь отправьте дату ЦДЗ в формате ДД.ММ.ГГГГ, например: "
            "03.12.2026."
        )
        return

    if step == "mesh_date":
        from datetime import datetime

        try:
            selected_date = datetime.strptime(text, "%d.%m.%Y").date()
        except ValueError:
            await update.effective_message.reply_text(
                "Дата указана неверно. Используйте формат ДД.ММ.ГГГГ."
            )
            return
        assignment_url = context.user_data.get("mesh_assignment_url")
        if not assignment_url:
            await update.effective_message.reply_text(
                "Сначала отправьте ссылку на ЦДЗ с домена school.mos.ru."
            )
            flow["step"] = "mesh_url"
            return
        context.user_data["mesh_date"] = selected_date.isoformat()
        try:
            response = await call_site_api(
                "POST",
                f"/sessions/{update.effective_chat.id}/mesh/open",
                {
                    "owner_user_id": update.effective_user.id,
                    "assignment_url": assignment_url,
                    "date": selected_date.isoformat(),
                },
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            await report_site_api_error(update, exc)
            return
        context.user_data["flow"] = {"step": "mesh_active"}
        await deliver_site_events(
            update.effective_chat.id,
            context,
            response,
        )
        context.user_data.pop("mesh_assignment_url", None)
        return

    if step in {"first_name", "last_name", "class_name"}:
        if not text or len(text) > 100:
            await update.effective_message.reply_text(
                "Введите значение длиной от 1 до 100 символов."
            )
            return

        if step == "first_name":
            context.user_data["first_name"] = text
            flow["step"] = "last_name"
            prompt = "Теперь отправьте фамилию."
        elif step == "last_name":
            context.user_data["last_name"] = text
            flow["step"] = "class_name"
            prompt = "Теперь отправьте класс."
        else:
            context.user_data["participant"] = {
                "first_name": context.user_data.pop("first_name"),
                "last_name": context.user_data.pop("last_name"),
                "class_name": text,
            }
            pending_url = context.user_data.get("pending_url")
            if pending_url:
                await update.effective_message.reply_text(
                    "Данные сохранены. Открываю тест по отправленной ссылке."
                )
                await open_site_session(update, context, pending_url)
                return
            flow["step"] = "url"
            prompt = "Данные сохранены. Отправьте ссылку на тест."
        await update.effective_message.reply_text(prompt)
        return

    if step == "url":
        parsed = urlparse(text)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            await update.effective_message.reply_text(
                "Нужна полная ссылка, начинающаяся с http:// или https://."
            )
            return

        if not context.user_data.get("participant"):
            context.user_data["pending_url"] = text
            context.user_data["flow"] = {"step": "first_name"}
            await update.effective_message.reply_text(
                "Ссылка сохранена. Теперь отправьте имя отдельным сообщением."
            )
            return

        await open_site_session(update, context, text)
        return

    if context.user_data.get("flow", {}).get("step") == "privacy":
        await update.effective_message.reply_text(
            "Сначала подтвердите или отмените условия кнопкой под сообщением."
        )
        return

    if context.user_data.get("flow", {}).get("step") == "active":
        await send_message_to_site(update, context, text)
        return

    await update.effective_message.reply_text(
        "Чтобы начать, отправьте /start."
    )


async def send_message_to_site(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
):
    if context.user_data.get("flow", {}).get("step") != "active":
        await update.effective_message.reply_text(
            "Сначала откройте тест командой /open и отправьте ссылку."
        )
        return
    chat_id = update.effective_chat.id
    try:
        response = await call_site_api(
            "POST",
            f"/sessions/{chat_id}/message",
            {
                "owner_user_id": update.effective_user.id,
                "text": text,
            },
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        await report_site_api_error(update, exc)
        return
    await deliver_site_events(chat_id, context, response)


async def answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    text = " ".join(context.args).strip()
    if not text:
        await update.effective_message.reply_text(
            "Отправьте свой ответ после команды, например: /answer сорок два"
        )
        return
    await send_message_to_site(update, context, f"/answer {text}")


async def auto_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    await update.effective_message.reply_text(
        "Режим «Авто» или «Решаю сам» выбирается кнопкой перед запуском теста."
    )


async def stop_auto_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    if context.user_data.get("flow", {}).get("step") != "active":
        await update.effective_message.reply_text("Нет активного теста.")
        return
    chat_id = update.effective_chat.id
    try:
        response = await call_site_api(
            "POST",
            f"/sessions/{chat_id}/auto/stop",
            {"owner_user_id": update.effective_user.id, "text": "stop"},
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        await report_site_api_error(update, exc)
        return
    context.user_data.pop("auto_threshold", None)
    message = (
        "Автовыбор остановлен. Тест не отправлен."
        if response.get("stopped")
        else "Автовыбор сейчас не запущен."
    )
    await update.effective_message.reply_text(message)


async def run_auto_answers(
    chat_id: int,
    owner_user_id: int,
    context: ContextTypes.DEFAULT_TYPE,
):
    while True:
        try:
            response = await call_site_api(
                "POST",
                f"/sessions/{chat_id}/message",
                {"owner_user_id": owner_user_id, "text": "/auto-step"},
            )
        except (httpx.HTTPError, RuntimeError, ValueError):
            logger.exception("Automatic answer request failed")
            await context.bot.send_message(
                chat_id=chat_id,
                text="Не удалось продолжить автовыбор. Тест не был отправлен.",
            )
            return

        await deliver_site_events(chat_id, context, response)
        auto_status = response.get("auto_status", {})
        if auto_status.get("status") not in {"running", "waiting"}:
            return
        await asyncio.sleep(5 if auto_status["status"] == "waiting" else 0.5)


async def results(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    if context.user_data.get("flow", {}).get("step") != "active":
        await update.effective_message.reply_text(
            "Нет активной сессии теста."
        )
        return
    chat_id = update.effective_chat.id
    try:
        response = await call_site_api(
            "POST",
            f"/sessions/{chat_id}/results",
            {"owner_user_id": update.effective_user.id, "text": "results"},
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        await report_site_api_error(update, exc)
        return
    await deliver_site_events(chat_id, context, response)


async def close(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_access(update, context):
        return
    if context.user_data.get("flow", {}).get("step") != "active":
        context.user_data["flow"] = {"step": "url"}
        await update.effective_message.reply_text(
            "Активной сессии нет. Отправьте ссылку после команды /open."
        )
        return
    chat_id = update.effective_chat.id
    try:
        response = await call_site_api(
            "POST",
            f"/sessions/{chat_id}/close",
            {"owner_user_id": update.effective_user.id, "text": "close"},
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        await report_site_api_error(update, exc)
        return
    context.user_data["flow"] = {"step": "url"}
    await deliver_site_events(chat_id, context, response)


async def access_requests(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update) or not is_owner(update):
        await update.effective_message.reply_text(
            "Эта команда доступна только владельцу в личном чате."
        )
        return

    requests = list_pending_access_requests()
    if not requests:
        await update.effective_message.reply_text("Ожидающих заявок нет.")
        return

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"Разрешить {username or user_id}",
                    callback_data=f"access:approve:{user_id}",
                ),
                InlineKeyboardButton(
                    "Отклонить",
                    callback_data=f"access:deny:{user_id}",
                ),
            ]
            for user_id, username, _display_name in requests
        ]
    )
    details = []
    for user_id, username, display_name in requests:
        identity = f"@{username}" if username else f"ID {user_id}"
        details.append(f"{display_name or 'Без имени'} — {identity}")
    await update.effective_message.reply_text(
        f"Заявки на доступ:\n" + "\n".join(details),
        reply_markup=keyboard,
    )


async def set_user_access(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status: str,
):
    owner_only = status != "approved"
    authorized = is_owner(update) or (
        not owner_only
        and update.effective_user is not None
        and is_admin_user(update.effective_user.id)
    )
    if not is_private_chat(update) or not authorized:
        await update.effective_message.reply_text(
            (
                "Эта команда доступна только владельцу в личном чате."
                if owner_only
                else "Эта команда доступна владельцу и администраторам "
                "в личном чате."
            )
        )
        return
    expected_args = 2 if status == "approved" else 1
    if len(context.args) != expected_args:
        usage = (
            "/allow Telegram_ID количество_дней"
            if status == "approved"
            else "/revoke Telegram_ID"
        )
        await update.effective_message.reply_text(
            f"Формат: {usage}"
        )
        return
    user_id_text = context.args[0]
    try:
        user_id = int(user_id_text) if user_id_text.isdecimal() else 0
    except ValueError:
        user_id = 0
    if user_id <= 0:
        await update.effective_message.reply_text(
            "Telegram ID должен быть положительным числом."
        )
        return

    duration_days = None
    if status == "approved":
        days_text = context.args[1]
        try:
            duration_days = int(days_text) if days_text.isdecimal() else 0
        except ValueError:
            duration_days = 0
        if duration_days <= 0:
            await update.effective_message.reply_text(
                "Количество дней должно быть положительным целым числом."
            )
            return
    try:
        update_access_status(user_id, status, duration_days)
    except ValueError as exc:
        await update.effective_message.reply_text(str(exc))
        return

    if status == "approved":
        await update.effective_message.reply_text(
            f"Доступ выдан пользователю {user_id} на {duration_days} дн."
        )
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    f"Доступ выдан вам на {duration_days} дн. "
                    "Отправьте /start."
                ),
            )
        except TelegramError:
            logger.exception(
                "Could not notify approved user %s",
                user_id,
            )
    else:
        await update.effective_message.reply_text(
            f"Доступ пользователя {user_id} отозван."
        )


async def set_admin_status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    enabled: bool,
):
    if not is_private_chat(update) or not is_owner(update):
        await update.effective_message.reply_text(
            "Эта команда доступна только владельцу в личном чате."
        )
        return
    command = "admin_add" if enabled else "admin_remove"
    if len(context.args) != 1:
        await update.effective_message.reply_text(
            f"Формат: /{command} Telegram_ID"
        )
        return
    user_id_text = context.args[0]
    user_id = int(user_id_text) if user_id_text.isdecimal() else 0
    if user_id <= 0:
        await update.effective_message.reply_text(
            "Telegram ID должен быть положительным числом."
        )
        return
    if user_id == configured_owner_id():
        await update.effective_message.reply_text(
            "Владелец уже имеет полный доступ и не управляется как администратор."
        )
        return

    changed = (
        add_admin_user(user_id)
        if enabled
        else remove_admin_user(user_id)
    )
    if enabled:
        message = (
            f"Пользователь {user_id} назначен администратором."
            if changed
            else f"Пользователь {user_id} уже является администратором."
        )
    else:
        message = (
            f"Права администратора у пользователя {user_id} сняты."
            if changed
            else f"Пользователь {user_id} не является администратором."
        )
    await update.effective_message.reply_text(message)


async def add_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_admin_status(update, context, enabled=True)


async def remove_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_admin_status(update, context, enabled=False)


async def allow_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_user_access(update, context, "approved")


async def revoke_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_user_access(update, context, "denied")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""

    if data.startswith("access:"):
        if not is_private_chat(update) or not is_owner(update):
            await query.answer(
                "Только владелец может принимать решения по заявкам.",
                show_alert=True,
            )
            return
        parts = data.split(":")
        if len(parts) != 3 or parts[1] not in {"approve", "deny"}:
            await query.answer("Некорректное действие.", show_alert=True)
            return
        try:
            requested_user_id = int(parts[2])
        except ValueError:
            requested_user_id = 0
        if requested_user_id <= 0:
            await query.answer("Некорректный Telegram ID.", show_alert=True)
            return
        if get_access_status(requested_user_id) != "pending":
            await query.answer(
                "Заявка уже обработана или не найдена.",
                show_alert=True,
            )
            return

        approved = parts[1] == "approve"
        status = "approved" if approved else "denied"
        update_access_status(
            requested_user_id,
            status,
            duration_days=1 if approved else None,
        )
        decision = "Доступ выдан." if approved else "Запрос отклонён."
        await query.answer(decision)
        await query.edit_message_text(
            f"{decision} Telegram ID: {requested_user_id}"
        )
        if approved:
            try:
                await context.bot.send_message(
                    chat_id=requested_user_id,
                    text=(
                        "Владелец выдал вам доступ на 1 день. "
                        "Отправьте /start."
                    ),
                )
            except TelegramError:
                logger.exception(
                    "Could not notify approved user %s",
                    requested_user_id,
                )
        return

    if not await ensure_access(update, context):
        return

    if data == "student_privacy:cancel":
        context.user_data.clear()
        await query.answer()
        await query.edit_message_text("Отменено. Данные не запрашивались.")
        return

    if data == "student_privacy:accept":
        await query.answer()
        await query.edit_message_text(
            "Согласие сохранено для этой сессии."
        )
        context.user_data["flow"] = {"step": "mode"}
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Выберите тип работы:",
            reply_markup=MODE_KEYBOARD,
        )
        return

    if data == "student_mode:mesh":
        await query.answer()
        try:
            response = await call_site_api(
                "POST",
                f"/sessions/{update.effective_chat.id}/mesh/auth",
                {"owner_user_id": update.effective_user.id},
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            await report_site_api_error(update, exc)
            return
        auth_url = response.get("auth_url")
        if not isinstance(auth_url, str) or not auth_url.startswith("https://"):
            logger.error("Browser service returned an invalid MESH login URL")
            await query.edit_message_text(
                "Сервис браузера вернул некорректную ссылку входа. "
                "Обратитесь к администратору."
            )
            return

        context.user_data["flow"] = {"step": "mesh_url"}
        await query.edit_message_text(
            "Войдите в аккаунт МЭШ по защищённой ссылке ниже. Пароль не "
            "отправляйте сообщением боту. После входа скопируйте ссылку "
            "нужного ЦДЗ с домена school.mos.ru и отправьте её сюда."
        )
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Защищённый вход в МЭШ:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Открыть страницу входа", url=auth_url)]]
            ),
        )
        return

    if data == "student_mode:general":
        context.user_data["flow"] = {"step": "url"}
        await query.answer()
        await query.edit_message_text(
            "Выбран общий тест. Сначала отправьте ссылку на тест, затем имя, "
            "фамилию и класс — каждое отдельным сообщением."
        )
        return

    if data == "student_mode:yaklass":
        await query.answer()
        try:
            response = await call_site_api(
                "POST",
                f"/sessions/{update.effective_chat.id}/yaklass/auth",
                {"owner_user_id": update.effective_user.id},
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            await report_site_api_error(update, exc)
            return
        auth_url = response.get("auth_url")
        if not isinstance(auth_url, str) or not auth_url.startswith("https://"):
            logger.error("Browser service returned an invalid Yaklass login URL")
            await query.edit_message_text(
                "Сервис браузера вернул некорректную ссылку входа. "
                "Обратитесь к администратору."
            )
            return

        context.user_data["flow"] = {"step": "url", "yaklass": True}
        await query.edit_message_text(
            "Откройте защищённую ссылку, войдите в свой аккаунт Якласс и "
            "нажмите «Я вошёл(ла)». Пароль не отправляйте сообщением боту."
        )
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Вход в Якласс:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Открыть страницу входа", url=auth_url)]]
            ),
        )
        return

    if data == "student_mode:cancel":
        context.user_data.clear()
        await query.answer()
        await query.edit_message_text(
            "Отменено. Отправьте /start для нового выбора."
        )
        return

    if data.startswith(("site_", "test_", "mesh_")):
        if context.user_data.get("flow", {}).get("step") != "active":
            await query.answer(
                "Сначала откройте сессию сайта командой /open.",
                show_alert=True,
            )
            return
        chat_id = update.effective_chat.id
        await query.answer()
        try:
            response = await call_site_api(
                "POST",
                f"/sessions/{chat_id}/action",
                {
                    "owner_user_id": update.effective_user.id,
                    "callback_data": data,
                },
            )
        except (httpx.HTTPError, RuntimeError, ValueError):
            logger.exception("Site action request failed")
            await context.bot.send_message(
                chat_id=chat_id,
                text="Не удалось передать подтверждение браузерному сервису.",
            )
            return

        await deliver_site_events(chat_id, context, response)
        if (
            data.endswith(":cancel")
            and data.startswith(
                (
                    "site_consent:",
                    "site_continue:",
                    "test_consent:",
                    "test_mode:",
                    "test_start:",
                )
            )
        ):
            context.user_data["flow"] = {"step": "url"}
        auto_status = response.get("auto_status", {})
        if auto_status.get("status") in {"running", "waiting"}:
            running_task = context.user_data.get("auto_task")
            if not running_task or running_task.done():
                context.user_data["auto_task"] = (
                    context.application.create_task(
                        run_auto_answers(
                            chat_id,
                            update.effective_user.id,
                            context,
                        )
                    )
                )
        return

    await query.answer("Неизвестная команда.", show_alert=True)


def build_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError(
            "Set STUDENT_BOT_TOKEN to the token of the student-facing bot."
        )
    validate_owner_id()
    initialize_access_store()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("open", open_test))
    app.add_handler(CommandHandler("answer", answer))
    app.add_handler(CommandHandler("auto", auto_answer))
    app.add_handler(CommandHandler("stopauto", stop_auto_answer))
    app.add_handler(CommandHandler("results", results))
    app.add_handler(CommandHandler("close", close))
    app.add_handler(CommandHandler("requests", access_requests))
    app.add_handler(CommandHandler("allow", allow_user))
    app.add_handler(CommandHandler("revoke", revoke_user))
    app.add_handler(CommandHandler("admin_add", add_admin))
    app.add_handler(CommandHandler("admin_remove", remove_admin))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )
    return app


def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Set STUDENT_BOT_TOKEN to the token of the student-facing bot."
        )
    if len(API_TOKEN) < 32:
        raise RuntimeError(
            "Set SITE_API_TOKEN to a random secret of at least 32 characters."
        )

    logging.basicConfig(level=logging.INFO)
    build_application().run_polling()


if __name__ == "__main__":
    main()
