import os
import re
from urllib.parse import urlparse

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)
from playwright.async_api import async_playwright

TOKEN = os.environ["TELEGRAM_TOKEN"]

# Chat ID -> browser session
sessions = {}

ALLOWED_HOSTS = {
    host.strip()
    for host in os.getenv(
        "ALLOWED_HOSTS",
        "localhost,127.0.0.1",
    ).split(",")
    if host.strip()
}


def is_allowed_url(url: str) -> bool:
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        return False

    if parsed.hostname not in ALLOWED_HOSTS:
        return False

    return parsed.port not in (22, 23, 25, 3306, 5432, 6379)


async def close_session(chat_id: int):
    session = sessions.pop(chat_id, None)
    if not session:
        return

    await session["browser"].close()
    await session["playwright"].stop()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Бот готов.\n\n"
        "Открыть тест:\n"
        "<code>/open URL | Имя | Фамилия | Класс</code>\n\n"
        "Выбрать ответ:\n"
        "<code>/answer 1=A</code>\n"
        "<code>/answer 2=C</code>\n\n"
        "Закрыть браузер:\n"
        "<code>/close</code>",
        parse_mode="HTML",
    )


async def open_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = update.message.text.removeprefix("/open").strip()
    parts = [part.strip() for part in raw.split("|")]

    if len(parts) != 4:
        await update.message.reply_text(
            "Формат: /open URL | Имя | Фамилия | Класс"
        )
        return

    url, name, surname, school_class = parts

    if not is_allowed_url(url):
        await update.message.reply_text(
            "Разрешены только адреса из переменной ALLOWED_HOSTS."
        )
        return

    chat_id = update.effective_chat.id
    await close_session(chat_id)

    playwright = await async_playwright().start()

    try:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()

        await page.goto(url, wait_until="domcontentloaded", timeout=15000)

        for selector, value in (
            ("#name", name),
            ("#surname", surname),
            ("#class", school_class),
        ):
            if await page.locator(selector).count():
                await page.locator(selector).fill(value)

        guest = page.get_by_text("Гость", exact=True)
        if await guest.count():
            await guest.first.click()

        sessions[chat_id] = {
            "playwright": playwright,
            "browser": browser,
            "page": page,
        }

        await update.message.reply_text(
            "Тест открыт.\n"
            "Выберите ответ командой: /answer 1=A"
        )

    except Exception as exc:
        await playwright.stop()
        await update.message.reply_text(
            f"Не удалось открыть тест: {exc}"
        )


async def answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    session = sessions.get(chat_id)

    if not session:
        await update.message.reply_text(
            "Сначала откройте тест командой /open."
        )
        return

    raw = update.message.text.removeprefix("/answer").strip()
    match = re.fullmatch(r"(\d+)\s*=\s*([A-Za-z0-9_-]+)", raw)

    if not match:
        await update.message.reply_text("Формат: /answer 1=A")
        return

    question, value = match.groups()
    page = session["page"]

    try:
        radio = page.locator(
            f'input[name="q{question}"][value="{value}"]'
        )

        if await radio.count():
            await radio.first.check()
            await update.message.reply_text(
                f"Вопрос {question}: выбран вариант {value}."
            )
            return

        button = page.locator(
            f'[data-question="{question}"][data-answer="{value}"]'
        )

        if await button.count():
            await button.first.click()
            await update.message.reply_text(
                f"Вопрос {question}: выбран вариант {value}."
            )
            return

        await update.message.reply_text(
            f"Вопрос или вариант не найден: q{question}={value}"
        )

    except Exception as exc:
        await update.message.reply_text(
            f"Не удалось выбрать ответ: {exc}"
        )


async def close(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await close_session(chat_id)
    await update.message.reply_text("Браузерная сессия закрыта.")


async def main():
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("open", open_test))
    app.add_handler(CommandHandler("answer", answer))
    app.add_handler(CommandHandler("close", close))

    await app.run_polling()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
