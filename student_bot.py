import asyncio
import logging
import os
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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
def is_private_chat(update: Update) -> bool:
    return bool(
        update.effective_chat
        and update.effective_chat.type == "private"
        and update.effective_user
    )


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
        if status in (401, 403, 503):
            message = (
                "Связь с браузерным сервисом не настроена или недоступна. "
                "Обратитесь к администратору."
            )
        else:
            message = f"Браузерный сервис вернул ошибку ({status})."
    elif isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
        message = "Браузерный сервис сейчас недоступен. Попробуйте позже."
    else:
        message = "Не удалось связаться с браузерным сервисом."
    await update.effective_message.reply_text(message)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        await update.effective_message.reply_text(
            "Откройте бота в личном чате, чтобы начать."
        )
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
    if not is_private_chat(update):
        await update.effective_message.reply_text(
            "Откройте бота в личном чате, чтобы начать."
        )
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
    if not is_private_chat(update):
        return

    text = (update.effective_message.text or "").strip()
    flow = context.user_data.get("flow", {})
    step = flow.get("step")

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
    if not is_private_chat(update):
        return
    text = " ".join(context.args).strip()
    if not text:
        await update.effective_message.reply_text(
            "Отправьте свой ответ после команды, например: /answer сорок два"
        )
        return
    await send_message_to_site(update, context, f"/answer {text}")


async def auto_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
        return
    await update.effective_message.reply_text(
        "Режим «Авто» или «Решаю сам» выбирается кнопкой перед запуском теста."
    )


async def stop_auto_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_private_chat(update):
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
    if not is_private_chat(update):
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
    if not is_private_chat(update):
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


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""

    if data == "student_privacy:cancel":
        context.user_data.clear()
        await query.answer()
        await query.edit_message_text("Отменено. Данные не запрашивались.")
        return

    if data == "student_privacy:accept":
        context.user_data["flow"] = {"step": "url"}
        await query.answer()
        await query.edit_message_text(
            "Согласие сохранено для этой сессии. Сначала отправьте ссылку "
            "на тест, затем имя, фамилию и класс — каждое отдельным сообщением."
        )
        return

    if data.startswith(("site_", "test_")):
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
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("open", open_test))
    app.add_handler(CommandHandler("answer", answer))
    app.add_handler(CommandHandler("auto", auto_answer))
    app.add_handler(CommandHandler("stopauto", stop_auto_answer))
    app.add_handler(CommandHandler("results", results))
    app.add_handler(CommandHandler("close", close))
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
