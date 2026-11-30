import base64
import asyncio
import ipaddress
import logging
import os
import re
import socket
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from dotenv import dotenv_values, load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)
from openai import APIError, AsyncOpenAI
from playwright.async_api import Error, Page, async_playwright

load_dotenv(dotenv_path=Path(__file__).resolve().with_name(".env"))

ENV_PATH = Path(__file__).resolve().with_name(".env")


def get_openai_api_key() -> str | None:
    api_key = os.getenv("OPENAI_API_KEY")
    if api_key:
        return api_key.strip()

    api_key = dotenv_values(ENV_PATH).get("OPENAI_API_KEY")
    if api_key:
        api_key = api_key.strip()
        os.environ["OPENAI_API_KEY"] = api_key
        return api_key
    return None

TOKEN = os.environ["TELEGRAM_TOKEN"]
logger = logging.getLogger(__name__)
SCREENSHOT_DELAY_MS = 5000
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
FINAL_READY_CHECKBOX_PATTERN = re.compile(
    r"^\s*Я прочитал\(а\)\s+правила\s+и\s+готов\(а\)\s+начать\.?\s*$",
    re.IGNORECASE,
)
NEXT_QUESTION_PATTERN = re.compile(
    r"следующ|далее|дальше|продолжить|next",
    re.IGNORECASE,
)
SUBMIT_TEST_PATTERN = re.compile(r"сдать\s+тест", re.IGNORECASE)
CONFIRM_SUBMIT_PATTERN = re.compile(r"^\s*сдать\s*[.!]?\s*$", re.IGNORECASE)
SCREENSHOT_KEYBOARD = InlineKeyboardMarkup(
    [[InlineKeyboardButton("Отправить фото снова", callback_data="resend_screenshot")]]
)
START_KEYBOARD = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton(
                "Я прочитал(а) правила и готов(а) начать.",
                callback_data="test_start:ready",
            )
        ],
        [InlineKeyboardButton("Отмена", callback_data="test_start:cancel")],
    ]
)
CONSENT_KEYBOARD = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton(
                "Я ознакомился и согласен",
                callback_data="test_consent:accept",
            )
        ],
        [InlineKeyboardButton("Отмена", callback_data="test_consent:cancel")],
    ]
)

# Chat ID -> browser session
sessions = {}


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthCheckHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


async def is_allowed_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False

    if (
        parsed.scheme not in ("http", "https")
        or not hostname
        or parsed.username
        or parsed.password
        or hostname.lower() == "localhost"
        or hostname.lower().endswith(".localhost")
        or port in (22, 23, 25, 3306, 5432, 6379)
    ):
        return False

    try:
        addresses = {ipaddress.ip_address(hostname)}
    except ValueError:
        try:
            results = await asyncio.get_running_loop().getaddrinfo(
                hostname,
                port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
            addresses = {
                ipaddress.ip_address(result[4][0])
                for result in results
            }
        except (OSError, ValueError):
            return False

    if not addresses or not all(address.is_global for address in addresses):
        return False

    return True


async def close_session(chat_id: int):
    session = sessions.pop(chat_id, None)
    if not session:
        return

    await session["browser"].close()
    await session["playwright"].stop()


async def send_page_screenshot(
    chat_id: int,
    page: Page,
    context: ContextTypes.DEFAULT_TYPE,
) -> bytes | None:
    try:
        await page.wait_for_timeout(SCREENSHOT_DELAY_MS)
        screenshot = await page.screenshot(type="jpeg", quality=75)
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=InputFile(screenshot, filename="page.jpg"),
            caption="Текущий экран:",
            reply_markup=SCREENSHOT_KEYBOARD,
        )
    except (Error, TelegramError):
        logger.exception("Failed to send page screenshot")
        await context.bot.send_message(
            chat_id=chat_id,
            text="Страница открыта, но получить или отправить снимок экрана не удалось.",
        )
        return None
    return screenshot


async def send_recognized_text(
    chat_id: int,
    screenshot: bytes,
    context: ContextTypes.DEFAULT_TYPE,
    review_mode: bool = False,
):
    api_key = get_openai_api_key()
    if not api_key:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Для распознавания задайте переменную окружения OPENAI_API_KEY.",
        )
        return

    await context.bot.send_message(chat_id=chat_id, text="Распознаю текст задания…")
    image_data = base64.b64encode(screenshot).decode("ascii")

    try:
        async with AsyncOpenAI(api_key=api_key) as client:
            if review_mode:
                system_prompt = (
                    "Выполняй OCR и анализируй только итоговый экран завершённого теста. "
                    "Точно перепиши видимые вопросы и варианты, укажи выбранные и "
                    "правильные ответы только если они явно показаны на странице. "
                    "Не догадвайся и не выводи скрытые данные; нерозборчивое место "
                    "помечай как [неразборчиво]."
                )
                request_text = "Распознай итоговый экран теста и видимые результаты."
            else:
                system_prompt = (
                    "Выполняй только OCR. Точно перепиши весь видимый текст "
                    "с изображения, включая вопрос и варианты. Не решай "
                    "задание и не выбирай ответ. Неразборчивые места помечай "
                    "как [неразборчиво]."
                )
                request_text = "Распознай текст на снимке."

            response = await client.chat.completions.create(
                model=OPENAI_MODEL,
                temperature=0,
                messages=[
                    {
                        "role": "system",
                        "content": system_prompt,
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": request_text},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/jpeg;base64,{image_data}",
                                    "detail": "high",
                                },
                            },
                        ],
                    },
                ],
            )
    except APIError as exc:
        logger.exception("OpenAI OCR request failed")
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"Не удалось распознать текст через OpenAI ({type(exc).__name__}).",
        )
        return

    recognized_text = (
        response.choices[0].message.content
        if response.choices
        else None
    )
    if not recognized_text:
        await context.bot.send_message(
            chat_id=chat_id,
            text="На снимке не удалось распознать текст.",
        )
        return

    text = f"Распознанный текст:\n{recognized_text}"
    while text:
        chunk = text[:4000]
        if len(text) > 4000:
            newline = chunk.rfind("\n")
            if newline > 0:
                chunk = chunk[:newline]
        await context.bot.send_message(chat_id=chat_id, text=chunk)
        text = text[len(chunk):].lstrip()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Бот готов.\n\n"
        "Открыть тест:\n"
        "<code>/open URL | Имя | Фамилия | Класс</code>\n\n"
        "Выбрать ответ:\n"
        "<code>/answer 2</code> — второй вариант сверху, затем следующий вопрос\n"
        "<code>/answer 1=A</code> — старый формат\n\n"
        "Показать результаты после завершения теста:\n"
        "<code>/results</code>\n\n"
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

    if not await is_allowed_url(url):
        await update.message.reply_text(
            "Разрешены публичные адреса HTTP(S). Локальные и внутренние адреса запрещены."
        )
        return

    chat_id = update.effective_chat.id
    await close_session(chat_id)

    playwright = await async_playwright().start()

    try:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()

        async def guard_request(route):
            if await is_allowed_url(route.request.url):
                await route.continue_()
            else:
                await route.abort()

        await page.route("**/*", guard_request)
        await page.goto(url, wait_until="domcontentloaded", timeout=15000)

        await page.locator("#choose-guest").click()
        await page.locator('input[name="first_name"]').wait_for(
            state="visible",
            timeout=10000,
        )
        consent_labels = []
        for field_name in ("terms_accepted", "personal_data_consent"):
            label = await page.locator(
                f'input[name="{field_name}"]'
            ).evaluate(
                "(element) => element.labels?.[0]?.innerText.trim() || ''"
            )
            if not label:
                raise RuntimeError(f"Не найдена подпись согласия: {field_name}")
            consent_labels.append(label)

        sessions[chat_id] = {
            "playwright": playwright,
            "browser": browser,
            "page": page,
            "owner_user_id": update.effective_user.id,
            "participant": {
                "first_name": name,
                "last_name": surname,
                "class_name": school_class,
            },
            "awaiting_consent": True,
        }

        await send_page_screenshot(chat_id, page, context)
        await update.message.reply_text(
            "Перед запуском страница просит подтвердить:\n"
            f"• {consent_labels[0]}\n"
            f"• {consent_labels[1]}\n\n"
            "Учитель увидит введённые данные. Если требуется согласие законного "
            "представителя, сначала согласуйте участие. Ознакомьтесь с полными "
            "условиями по ссылкам на фото. После подтверждения бот отметит согласия "
            "и покажет инструкцию. Тест начнётся только после отдельного подтверждения.",
            reply_markup=CONSENT_KEYBOARD,
        )

    except Exception as exc:
        logger.exception("Failed to open test")
        sessions.pop(chat_id, None)
        await playwright.stop()
        error_lines = str(exc).splitlines()
        error_summary = error_lines[0][:300] if error_lines else type(exc).__name__
        await update.message.reply_text(
            f"Не удалось открыть тест: {error_summary}"
        )


async def handle_test_consent(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query
    chat_id = update.effective_chat.id
    session = sessions.get(chat_id)

    if not session or not session.get("awaiting_consent"):
        await query.answer()
        await context.bot.send_message(
            chat_id=chat_id,
            text="Эта сессия уже завершена. Откройте тест заново командой /open.",
        )
        return

    if session.get("owner_user_id") != query.from_user.id:
        await query.answer(
            "Подтвердить может только пользователь, который открыл тест.",
            show_alert=True,
        )
        return

    await query.answer()

    if query.data == "test_consent:cancel":
        await close_session(chat_id)
        await query.edit_message_text("Отменено. Согласия не отмечены, тест не начат.")
        return

    session["awaiting_consent"] = False
    page = session["page"]
    participant = session["participant"]

    try:
        for field_name, value in participant.items():
            await page.locator(f'input[name="{field_name}"]').fill(value)

        await page.locator('input[name="terms_accepted"]').check()
        await page.locator('input[name="personal_data_consent"]').check()
        await page.get_by_role(
            "button",
            name="Перейти к тесту",
            exact=True,
        ).click()
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception as exc:
        logger.exception("Failed to submit test consent form")
        session["awaiting_consent"] = True
        error_lines = str(exc).splitlines()
        error_summary = error_lines[0][:300] if error_lines else type(exc).__name__
        await query.edit_message_text(
            f"Не удалось отправить форму согласий: {error_summary}"
        )
        return

    session.pop("participant", None)
    session["awaiting_start_confirmation"] = True
    await query.edit_message_text(
        "Форма согласий отправлена. Ознакомьтесь с инструкцией на фото и в "
        "распознанном тексте ниже. Для запуска подтвердите готовность отдельной кнопкой."
    )
    ready_checkbox = page.get_by_label(FINAL_READY_CHECKBOX_PATTERN)
    try:
        await ready_checkbox.wait_for(state="visible", timeout=10000)
    except Exception as exc:
        logger.exception("The final readiness checkbox was not found")
        error_lines = str(exc).splitlines()
        error_summary = error_lines[0][:300] if error_lines else type(exc).__name__
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"Не нашёл чекбокс о прочтении правил: {error_summary}",
        )
        screenshot = await send_page_screenshot(chat_id, page, context)
        if screenshot:
            await send_recognized_text(chat_id, screenshot, context)
        return

    screenshot = await send_page_screenshot(chat_id, page, context)
    if screenshot:
        await send_recognized_text(chat_id, screenshot, context)
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "После прочтения инструкции нажмите подтверждение ниже. "
            "Только после этого бот нажмёт кнопку начала на сайте."
        ),
        reply_markup=START_KEYBOARD,
    )


async def handle_test_start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query
    chat_id = update.effective_chat.id
    session = sessions.get(chat_id)

    if not session or not session.get("awaiting_start_confirmation"):
        await query.answer()
        await context.bot.send_message(
            chat_id=chat_id,
            text="Нет ожидающего запуска теста. Откройте страницу командой /open.",
        )
        return

    if session.get("owner_user_id") != query.from_user.id:
        await query.answer(
            "Подтвердить запуск может только пользователь, который открыл тест.",
            show_alert=True,
        )
        return

    await query.answer()

    if query.data == "test_start:cancel":
        await close_session(chat_id)
        await query.edit_message_text("Отменено. Тест не запущен.")
        return

    session["awaiting_start_confirmation"] = False
    page = session["page"]

    try:
        ready_checkbox = page.get_by_label(FINAL_READY_CHECKBOX_PATTERN)
        if await ready_checkbox.get_attribute("type") != "checkbox":
            raise RuntimeError("Элемент о прочтении правил не является чекбоксом")
        await ready_checkbox.check(timeout=10000)

        start_button = page.get_by_role(
            "button",
            name=re.compile(r"начать|старт", re.IGNORECASE),
        )
        if not await start_button.count():
            button_labels = await page.get_by_role("button").all_inner_texts()
            visible_labels = ", ".join(
                label.strip() for label in button_labels if label.strip()
            )
            raise RuntimeError(
                "Кнопка запуска не найдена на странице. "
                f"Найденные кнопки: {visible_labels[:250] or 'нет'}"
            )

        await start_button.first.click(timeout=10000)
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception as exc:
        logger.exception("Failed to confirm readiness and start the test")
        session["awaiting_start_confirmation"] = True
        error_lines = str(exc).splitlines()
        error_summary = error_lines[0][:300] if error_lines else type(exc).__name__
        await query.edit_message_text(
            f"Не удалось нажать кнопку начала теста: {error_summary}"
        )
        return

    await query.edit_message_text("Тест запущен.")
    screenshot = await send_page_screenshot(chat_id, page, context)
    if screenshot:
        await send_recognized_text(chat_id, screenshot, context)


async def select_answer_by_position(page: Page, position: int):
    radio_groups = await page.locator(
        'input[type="radio"]'
    ).evaluate_all(
        """elements => {
            const groups = new Map();
            elements.forEach((element, index) => {
                const label = element.labels?.[0];
                const target = label || element;
                const rect = target.getBoundingClientRect();
                const style = getComputedStyle(target);
                if (style.display === "none" || style.visibility === "hidden" ||
                    rect.width === 0 || rect.height === 0 || !element.name) {
                    return;
                }
                const group = groups.get(element.name) || {
                    name: element.name,
                    top: rect.top,
                    selected: false,
                    options: []
                };
                group.top = Math.min(group.top, rect.top);
                group.selected ||= element.checked;
                group.options.push({index, top: rect.top, left: rect.left});
                groups.set(element.name, group);
            });
            return Array.from(groups.values()).map(group => ({
                ...group,
                options: group.options.sort((a, b) => a.top - b.top || a.left - b.left)
            })).sort((a, b) => a.top - b.top);
        }"""
    )

    if radio_groups:
        question_groups = radio_groups
        selector = 'input[type="radio"]'
        click_method = "check"
    else:
        question_groups = await page.locator(
            "[data-question][data-answer]"
        ).evaluate_all(
            """elements => {
                const groups = new Map();
                elements.forEach((element, index) => {
                    const rect = element.getBoundingClientRect();
                    const style = getComputedStyle(element);
                    if (style.display === "none" || style.visibility === "hidden" ||
                        rect.width === 0 || rect.height === 0 || element.disabled) {
                        return;
                    }
                    const question = element.dataset.question;
                    const group = groups.get(question) || {
                        name: question,
                        top: rect.top,
                        selected: false,
                        options: []
                    };
                    group.top = Math.min(group.top, rect.top);
                    group.selected ||= element.matches(
                        ".selected, .active, [aria-pressed='true'], [aria-checked='true']"
                    );
                    group.options.push({index, top: rect.top, left: rect.left});
                    groups.set(question, group);
                });
                return Array.from(groups.values()).map(group => ({
                    ...group,
                    options: group.options.sort((a, b) => a.top - b.top || a.left - b.left)
                })).sort((a, b) => a.top - b.top);
            }"""
        )
        selector = "[data-question][data-answer]"
        click_method = "click"

    if not question_groups:
        raise LookupError("На странице не найдены видимые варианты ответа")

    unanswered = [group for group in question_groups if not group["selected"]]
    if len(question_groups) == 1:
        current_group = question_groups[0]
    elif unanswered:
        current_group = unanswered[0]
    else:
        raise LookupError("Не найден вопрос без выбранного ответа")

    if position > len(current_group["options"]):
        raise IndexError(
            f"У текущего вопроса только {len(current_group['options'])} вариантов"
        )

    option = current_group["options"][position - 1]
    locator = page.locator(selector).nth(option["index"])
    await getattr(locator, click_method)()
    return current_group["name"]


async def click_next_question(page: Page) -> tuple[str, str | None]:
    next_control = page.get_by_role("button", name=NEXT_QUESTION_PATTERN)
    if not await next_control.count():
        next_control = page.get_by_role("link", name=NEXT_QUESTION_PATTERN)
    if await next_control.count():
        try:
            await next_control.first.click(timeout=8000)
            await page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Error as exc:
            logger.exception("Failed to navigate to the next question")
            error_lines = str(exc).splitlines()
            return "error", (
                error_lines[0][:200] if error_lines else type(exc).__name__
            )
        return "next", None

    submit_control = page.get_by_role("button", name=SUBMIT_TEST_PATTERN)
    if await submit_control.count():
        try:
            await submit_control.first.click(timeout=8000)
            await page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Error as exc:
            logger.exception("Failed to submit the test")
            error_lines = str(exc).splitlines()
            return "error", (
                error_lines[0][:200] if error_lines else type(exc).__name__
            )

        await page.wait_for_timeout(500)
        confirm_control = page.get_by_role(
            "button",
            name=CONFIRM_SUBMIT_PATTERN,
        )
        if await confirm_control.count():
            try:
                await confirm_control.first.click(timeout=8000)
                await page.wait_for_load_state("domcontentloaded", timeout=8000)
            except Error as exc:
                logger.exception("Failed to confirm test submission")
                error_lines = str(exc).splitlines()
                return "error", (
                    error_lines[0][:200] if error_lines else type(exc).__name__
                )
        return "submitted", None

    return "missing", None


async def send_answer_result(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    page: Page,
    selection_text: str,
):
    status, error = await click_next_question(page)
    submitted = status == "submitted"
    if status == "next":
        result_text = f"{selection_text} Перешёл к следующему вопросу."
    elif status == "submitted":
        session = sessions.get(update.effective_chat.id)
        if session is not None:
            session["test_submitted"] = True
        result_text = f"{selection_text} Тест сдан. Распознаю итоговый экран."
    elif error:
        result_text = f"{selection_text} Не удалось перейти дальше: {error}"
    else:
        result_text = (
            f"{selection_text} Кнопка следующего вопроса не найдена."
        )

    await update.message.reply_text(result_text)
    screenshot = await send_page_screenshot(update.effective_chat.id, page, context)
    if submitted and screenshot:
        await send_recognized_text(
            update.effective_chat.id,
            screenshot,
            context,
            review_mode=True,
        )


async def answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    session = sessions.get(chat_id)

    if not session:
        await update.message.reply_text(
            "Сначала откройте тест командой /open."
        )
        return

    if session.get("awaiting_consent") or session.get(
        "awaiting_start_confirmation"
    ):
        await update.message.reply_text(
            "Сначала завершите подтверждения перед запуском теста."
        )
        return

    if session.get("test_submitted"):
        await update.message.reply_text("Тест уже сдан.")
        return

    raw = update.message.text.removeprefix("/answer").strip()
    position_match = re.fullmatch(r"\d+", raw)
    if position_match:
        position = int(raw)
        if position < 1:
            await update.message.reply_text("Номер варианта начинается с 1.")
            return

        try:
            await select_answer_by_position(session["page"], position)
            await send_answer_result(
                update,
                context,
                session["page"],
                f"Выбран вариант №{position} сверху вниз.",
            )
        except (Error, LookupError, IndexError) as exc:
            await update.message.reply_text(f"Не удалось выбрать вариант: {exc}")
        return

    match = re.fullmatch(r"(\d+)\s*=\s*([A-Za-z0-9_-]+)", raw)

    if not match:
        await update.message.reply_text(
            "Формат: /answer 2 — второй вариант сверху. "
            "Также поддерживается старый формат /answer 1=A."
        )
        return

    question, value = match.groups()
    page = session["page"]

    try:
        radio = page.locator(
            f'input[name="q{question}"][value="{value}"]'
        )

        if await radio.count():
            await radio.first.check()
            await send_answer_result(
                update,
                context,
                page,
                f"Вопрос {question}: выбран вариант {value}.",
            )
            return

        button = page.locator(
            f'[data-question="{question}"][data-answer="{value}"]'
        )

        if await button.count():
            await button.first.click()
            await send_answer_result(
                update,
                context,
                page,
                f"Вопрос {question}: выбран вариант {value}.",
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


async def results(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    session = sessions.get(chat_id)
    if not session:
        await update.message.reply_text(
            "Сначала откройте тест командой /open."
        )
        return

    await update.message.reply_text(
        "Проверяю итоговый экран теста. Если ответы не опубликованы системой, "
        "они будут недоступны."
    )
    screenshot = await send_page_screenshot(chat_id, session["page"], context)
    if screenshot:
        await send_recognized_text(
            chat_id,
            screenshot,
            context,
            review_mode=True,
        )


async def resend_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    chat_id = update.effective_chat.id
    session = sessions.get(chat_id)
    if not session:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Сессия закрыта. Сначала откройте страницу командой /open.",
        )
        return

    await send_page_screenshot(chat_id, session["page"], context)


def main():
    logging.basicConfig(level=logging.INFO)
    start_health_server()
    app = Application.builder().token(TOKEN).build()

    app.add_handler(
        CallbackQueryHandler(
            resend_screenshot,
            pattern="^resend_screenshot$",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            handle_test_consent,
            pattern="^test_consent:(accept|cancel)$",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            handle_test_start,
            pattern="^test_start:(ready|cancel)$",
        )
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("open", open_test))
    app.add_handler(CommandHandler("answer", answer))
    app.add_handler(CommandHandler("results", results))
    app.add_handler(CommandHandler("close", close))

    app.run_polling()


if __name__ == "__main__":
    main()
