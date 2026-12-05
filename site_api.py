import asyncio
import base64
import hashlib
import hmac
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from urllib.parse import urlparse

from dotenv import dotenv_values
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, JSONResponse, Response

import main as site

logger = logging.getLogger(__name__)
contexts = {}
event_buffers = {}
session_locks = {}

local_environment = dotenv_values(Path(__file__).resolve().with_name(".env"))
for environment_name in (
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "SITE_API_TOKEN",
    "YAKLASS_AUTH_BASE_URL",
    "MESH_AUTH_BASE_URL",
):
    if not os.getenv(environment_name):
        environment_value = local_environment.get(environment_name)
        if environment_value:
            os.environ[environment_name] = environment_value


@asynccontextmanager
async def lifespan(_app: FastAPI):
    bot_token = next(
        (
            os.getenv(name)
            for name in (
                "STUDENT_BOT_TOKEN",
                "TELEGRAM_BOT_TOKEN",
                "TELEGRAM_TOKEN",
                "BOT_TOKEN",
                "TOKEN",
            )
            if os.getenv(name)
        ),
        None,
    )
    telegram_app = None
    try:
        if bot_token:
            os.environ.setdefault("SITE_API_TOKEN", secrets.token_urlsafe(32))
            os.environ.setdefault(
                "SITE_API_URL",
                f"http://127.0.0.1:{os.getenv('PORT', '10000')}",
            )
            import student_bot

            telegram_app = student_bot.build_application()
            await telegram_app.initialize()
            await telegram_app.start()
            if telegram_app.updater is None:
                raise RuntimeError("Telegram bot application has no updater")
            await telegram_app.updater.start_polling()
            logger.info("Started Telegram bot in the web service process")
        yield
    finally:
        if telegram_app:
            if telegram_app.updater and telegram_app.updater.running:
                await telegram_app.updater.stop()
            if telegram_app.running:
                await telegram_app.stop()
            await telegram_app.shutdown()


app = FastAPI(title="Student bot site adapter", lifespan=lifespan)


class Participant(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    class_name: str = Field(min_length=1, max_length=100)


class OpenSessionRequest(BaseModel):
    owner_user_id: int = Field(gt=0)
    url: str = Field(min_length=8, max_length=2048)
    participant: Participant


class OpenMeshSessionRequest(BaseModel):
    owner_user_id: int = Field(gt=0)
    assignment_url: str = Field(min_length=8, max_length=2048)
    date: str = Field(pattern=r"\d{4}-\d{2}-\d{2}")


class UserMessageRequest(BaseModel):
    owner_user_id: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=4096)


class UserActionRequest(BaseModel):
    owner_user_id: int = Field(gt=0)
    callback_data: str = Field(min_length=1, max_length=64)


class AutoRunRequest(BaseModel):
    owner_user_id: int = Field(gt=0)
    mode: Literal["percent", "elapsed"]
    threshold_percent: int | None = None
    duration_minutes: int | None = None


class AccountAuthStartRequest(BaseModel):
    owner_user_id: int = Field(gt=0)


class AccountAuthExchangeRequest(BaseModel):
    token: str = Field(min_length=32, max_length=128)


class AccountAuthActionRequest(BaseModel):
    action: Literal["click", "type", "press", "done"]
    x: int | None = Field(default=None, ge=0, le=1280)
    y: int | None = Field(default=None, ge=0, le=900)
    text: str | None = Field(default=None, max_length=1024)
    key: str | None = Field(default=None, max_length=20)


def require_api_key(x_site_api_key: str | None = Header(default=None)):
    expected = os.getenv("SITE_API_TOKEN", "")
    if len(expected) < 32:
        raise HTTPException(
            status_code=503,
            detail="SITE_API_TOKEN must contain at least 32 characters",
        )
    if not x_site_api_key or not hmac.compare_digest(x_site_api_key, expected):
        raise HTTPException(status_code=401, detail="Invalid API key")


def account_auth_mode(request: Request) -> str:
    if request.url.path.startswith("/mesh-auth"):
        return "mesh"
    return "yaklass"


def account_auth_base_url(mode: str) -> str:
    environment_name = (
        "MESH_AUTH_BASE_URL" if mode == "mesh" else "YAKLASS_AUTH_BASE_URL"
    )
    value = os.getenv(environment_name, "").strip().rstrip("/")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise HTTPException(
            status_code=503,
            detail=(
                f"{environment_name} must be the public HTTPS origin "
                "of the application"
            ),
        )
    return value


def verify_account_auth_origin(request: Request, mode: str):
    configured = urlparse(account_auth_base_url(mode))
    expected_origin = f"{configured.scheme}://{configured.netloc}"
    if request.headers.get("origin") != expected_origin:
        raise HTTPException(status_code=403, detail="Invalid request origin")


def find_account_auth_session(token_hash: str, field: str, mode: str):
    for chat_id, session in site.sessions.items():
        if session.get("site_mode") != f"{mode}_auth":
            continue
        stored_hash = session.get(field)
        if isinstance(stored_hash, str) and hmac.compare_digest(
            stored_hash,
            token_hash,
        ):
            return chat_id, session
    raise HTTPException(status_code=401, detail="Authorization session expired")


def require_account_auth_cookie(request: Request, mode: str):
    token = request.cookies.get(f"{mode}_auth_session", "")
    if not token:
        raise HTTPException(status_code=401, detail="Authorization required")
    return find_account_auth_session(
        hashlib.sha256(token.encode()).hexdigest(),
        "account_auth_cookie_hash",
        mode,
    )


def account_auth_response_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            "default-src 'self'; img-src 'self'; connect-src 'self'; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }


def enqueue_event(
    chat_id: int,
    text: str,
    reply_markup=None,
    parse_mode=None,
    photo_base64: str | None = None,
):
    event = {"text": text}
    if photo_base64:
        event["photo_base64"] = photo_base64
    if parse_mode:
        event["parse_mode"] = parse_mode
    if reply_markup and getattr(reply_markup, "inline_keyboard", None):
        event["buttons"] = [
            [
                {
                    "text": button.text,
                    "callback_data": getattr(button, "callback_data", None),
                    "url": getattr(button, "url", None),
                }
                for button in row
            ]
            for row in reply_markup.inline_keyboard
        ]
    event_buffers.setdefault(chat_id, []).append(event)


class TransportBot:
    def __init__(self, chat_id: int):
        self.chat_id = chat_id

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup=None,
        parse_mode=None,
    ):
        enqueue_event(chat_id, text, reply_markup, parse_mode)

    async def send_photo(
        self,
        chat_id: int,
        photo,
        caption: str = "",
    ):
        if hasattr(photo, "read"):
            photo_bytes = photo.read()
        elif isinstance(photo, (bytes, bytearray)):
            photo_bytes = bytes(photo)
        else:
            photo_bytes = b""
        photo_base64 = base64.b64encode(photo_bytes).decode("ascii")
        enqueue_event(
            chat_id,
            caption,
            photo_base64=photo_base64,
        )


class TransportMessage:
    def __init__(self, chat_id: int, text: str):
        self.chat_id = chat_id
        self.text = text

    async def reply_text(
        self,
        text: str,
        reply_markup=None,
        parse_mode=None,
    ):
        enqueue_event(self.chat_id, text, reply_markup, parse_mode)


class TransportCallbackQuery:
    def __init__(self, chat_id: int, owner_user_id: int, callback_data: str):
        self.data = callback_data
        self.from_user = SimpleNamespace(id=owner_user_id)
        self.chat_id = chat_id

    async def answer(self, text=None, show_alert=False):
        if text:
            enqueue_event(
                self.chat_id,
                f"⚠️ {text}" if show_alert else text,
            )

    async def edit_message_text(self, text: str):
        enqueue_event(self.chat_id, text)


class TransportUpdate:
    def __init__(
        self,
        chat_id: int,
        owner_user_id: int,
        text: str = "",
        callback_data: str | None = None,
    ):
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.effective_user = SimpleNamespace(id=owner_user_id)
        self.message = TransportMessage(chat_id, text)
        self.callback_query = (
            TransportCallbackQuery(chat_id, owner_user_id, callback_data)
            if callback_data is not None
            else None
        )


class TransportContext:
    def __init__(self, chat_id: int):
        self.user_data = contexts.setdefault(chat_id, {})
        self.bot = TransportBot(chat_id)


def get_session_lock(chat_id: int) -> asyncio.Lock:
    return session_locks.setdefault(chat_id, asyncio.Lock())


def verify_session_owner(chat_id: int, owner_user_id: int):
    session = site.sessions.get(chat_id)
    if not session:
        raise HTTPException(status_code=404, detail="No active browser session")
    if session.get("owner_user_id") != owner_user_id:
        raise HTTPException(status_code=403, detail="Session owner mismatch")


def drain_events(chat_id: int) -> list[dict]:
    return event_buffers.pop(chat_id, [])


async def execute(
    chat_id: int,
    owner_user_id: int,
    action,
    callback_data: str | None = None,
):
    async with get_session_lock(chat_id):
        event_buffers[chat_id] = []
        context = TransportContext(chat_id)
        update = TransportUpdate(
            chat_id,
            owner_user_id,
            callback_data=callback_data,
        )
        await action(update, context)
        session = site.sessions.get(chat_id)
        response = {
            "events": drain_events(chat_id),
            "active": bool(
                session
                and session.get("site_mode")
                not in {"yaklass_auth", "mesh_auth"}
            ),
        }
        if session and session.get("auto_run"):
            auto_run = session["auto_run"]
            response["auto_status"] = {
                "status": auto_run["status"],
                "reason": auto_run.get("reason"),
            }
        return response


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def service_info():
    return {
        "service": "student-bot-browser",
        "status": "ok",
        "health": "/health",
    }


@app.get("/yaklass-auth")
@app.get("/mesh-auth")
async def account_auth_page():
    return FileResponse(
        Path(__file__).with_name("account_auth.html"),
        media_type="text/html",
        headers=account_auth_response_headers(),
    )


@app.post("/yaklass-auth/exchange")
@app.post("/mesh-auth/exchange")
async def exchange_account_login_token(
    payload: AccountAuthExchangeRequest,
    request: Request,
):
    mode = account_auth_mode(request)
    verify_account_auth_origin(request, mode)
    token_hash = hashlib.sha256(payload.token.encode()).hexdigest()
    chat_id, session = find_account_auth_session(
        token_hash,
        "account_login_token_hash",
        mode,
    )
    if time.time() > session.get("account_login_expires_at", 0):
        raise HTTPException(status_code=410, detail="Login link expired")
    if session.get("account_login_exchanged"):
        raise HTTPException(status_code=410, detail="Login link already used")

    cookie_token = secrets.token_urlsafe(32)
    session["account_login_exchanged"] = True
    session["account_auth_cookie_hash"] = hashlib.sha256(
        cookie_token.encode()
    ).hexdigest()
    response = JSONResponse(
        {"ready": True},
        headers=account_auth_response_headers(),
    )
    response.set_cookie(
        f"{mode}_auth_session",
        cookie_token,
        max_age=1800,
        path=f"/{mode}-auth",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    return response


@app.get("/yaklass-auth/screenshot")
@app.get("/mesh-auth/screenshot")
async def get_account_login_screenshot(request: Request):
    mode = account_auth_mode(request)
    chat_id, session = require_account_auth_cookie(request, mode)
    async with get_session_lock(chat_id):
        if session.get("site_mode") != f"{mode}_auth":
            raise HTTPException(status_code=410, detail="Login session closed")
        try:
            screenshot = await session["page"].screenshot(type="png")
        except site.Error as exc:
            raise HTTPException(
                status_code=503,
                detail="Could not capture the login page",
            ) from exc
    return Response(
        screenshot,
        media_type="image/png",
        headers=account_auth_response_headers(),
    )


@app.post("/yaklass-auth/action")
@app.post("/mesh-auth/action")
async def act_on_account_login_page(
    payload: AccountAuthActionRequest,
    request: Request,
):
    mode = account_auth_mode(request)
    verify_account_auth_origin(request, mode)
    chat_id, session = require_account_auth_cookie(request, mode)
    async with get_session_lock(chat_id):
        if session.get("site_mode") != f"{mode}_auth":
            raise HTTPException(status_code=410, detail="Login session closed")
        page = session["page"]

        if payload.action == "click":
            if payload.x is None or payload.y is None:
                raise HTTPException(
                    status_code=422,
                    detail="Click coordinates are required",
                )
            await page.mouse.click(payload.x, payload.y)
            await page.wait_for_timeout(300)
        elif payload.action == "type":
            if not payload.text:
                raise HTTPException(
                    status_code=422,
                    detail="Text to enter is required",
                )
            await page.keyboard.insert_text(payload.text)
            await page.wait_for_timeout(300)
        elif payload.action == "press":
            allowed_keys = {
                "ArrowDown",
                "ArrowLeft",
                "ArrowRight",
                "ArrowUp",
                "Backspace",
                "Enter",
                "Escape",
                "Tab",
            }
            if payload.key not in allowed_keys:
                raise HTTPException(status_code=422, detail="Unsupported key")
            await page.keyboard.press(payload.key)
            await page.wait_for_timeout(300)
        else:
            try:
                visible_password_fields = await page.locator(
                    'input[type="password"]'
                ).evaluate_all(
                    """elements => elements.filter(element => {
                        const style = getComputedStyle(element);
                        const rect = element.getBoundingClientRect();
                        return style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            rect.width > 0 && rect.height > 0;
                    }).length"""
                )
            except site.Error as exc:
                raise HTTPException(
                    status_code=503,
                    detail="Could not verify the login page",
                ) from exc
            if visible_password_fields:
                raise HTTPException(
                    status_code=409,
                    detail="Finish entering your account password first",
                )
            session["account_auth_ready"] = True
            if mode == "yaklass":
                session["yaklass_auth_ready"] = True
            session.pop("account_auth_cookie_hash", None)
            response = JSONResponse(
                {"ready": True},
                headers=account_auth_response_headers(),
            )
            response.delete_cookie(
                f"{mode}_auth_session",
                path=f"/{mode}-auth",
                secure=True,
                httponly=True,
                samesite="strict",
            )
            return response

    return JSONResponse(
        {"ready": False},
        headers=account_auth_response_headers(),
    )


@app.post("/sessions/{chat_id}/open", dependencies=[Depends(require_api_key)])
async def open_site_session(chat_id: int, payload: OpenSessionRequest):
    if chat_id != payload.owner_user_id:
        raise HTTPException(
            status_code=400,
            detail="Private chat ID must match the Telegram user ID",
        )

    async def action(update, current_context):
        current_context.user_data["api_transport"] = True
        current_context.user_data["participant"] = (
            payload.participant.model_dump()
        )
        await site.set_open_test_url(update, current_context, payload.url)

    return await execute(chat_id, payload.owner_user_id, action)


@app.post(
    "/sessions/{chat_id}/yaklass/auth",
    dependencies=[Depends(require_api_key)],
)
async def start_yaklass_auth(
    chat_id: int,
    payload: AccountAuthStartRequest,
):
    if chat_id != payload.owner_user_id:
        raise HTTPException(
            status_code=400,
            detail="Private chat ID must match the Telegram user ID",
        )
    auth_base_url = account_auth_base_url("yaklass")
    async with get_session_lock(chat_id):
        auth_url = await site.open_yaklass_auth_session(
            chat_id,
            payload.owner_user_id,
            auth_base_url,
        )
    return {"auth_url": auth_url}


@app.post(
    "/sessions/{chat_id}/mesh/auth",
    dependencies=[Depends(require_api_key)],
)
async def start_mesh_auth(
    chat_id: int,
    payload: AccountAuthStartRequest,
):
    if chat_id != payload.owner_user_id:
        raise HTTPException(
            status_code=400,
            detail="Private chat ID must match the Telegram user ID",
        )
    auth_base_url = account_auth_base_url("mesh")
    async with get_session_lock(chat_id):
        auth_url = await site.open_mesh_auth_session(
            chat_id,
            payload.owner_user_id,
            auth_base_url,
        )
    return {"auth_url": auth_url}


@app.post("/sessions/{chat_id}/mesh/open", dependencies=[Depends(require_api_key)])
async def open_mesh_session(chat_id: int, payload: OpenMeshSessionRequest):
    if chat_id != payload.owner_user_id:
        raise HTTPException(
            status_code=400,
            detail="Private chat ID must match the Telegram user ID",
        )

    async def action(update, context):
        await site.open_mesh_session(
            update,
            context,
            payload.assignment_url,
            payload.date,
        )

    return await execute(chat_id, payload.owner_user_id, action)


@app.post("/sessions/{chat_id}/message", dependencies=[Depends(require_api_key)])
async def send_site_message(chat_id: int, payload: UserMessageRequest):
    verify_session_owner(chat_id, payload.owner_user_id)

    async def action(update, context):
        update.message.text = payload.text
        if payload.text.startswith("/answer "):
            await site.answer(update, context)
        elif payload.text == "/auto-step":
            await site.auto_answer(update, context)
        else:
            await site.handle_open_test_text(update, context)

    return await execute(chat_id, payload.owner_user_id, action)


@app.post("/sessions/{chat_id}/auto/config", dependencies=[Depends(require_api_key)])
async def configure_auto_session(chat_id: int, payload: AutoRunRequest):
    verify_session_owner(chat_id, payload.owner_user_id)
    async with get_session_lock(chat_id):
        session = site.sessions[chat_id]
        if session.get("manual_only"):
            raise HTTPException(
                status_code=409,
                detail="Automatic mode is disabled for this session",
            )
        if session.get("awaiting_consent") or session.get(
            "awaiting_start_confirmation"
        ):
            raise HTTPException(
                status_code=409,
                detail="Complete the test confirmations before auto mode",
            )
        if session.get("site_mode") == "generic" and not session.get(
            "test_started"
        ):
            raise HTTPException(status_code=409, detail="The test has not started")
        try:
            return await site.configure_auto_run(
                chat_id,
                payload.mode,
                payload.threshold_percent,
                payload.duration_minutes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/sessions/{chat_id}/auto/stop", dependencies=[Depends(require_api_key)])
async def stop_auto_session(chat_id: int, payload: UserMessageRequest):
    verify_session_owner(chat_id, payload.owner_user_id)
    async with get_session_lock(chat_id):
        stopped = site.stop_auto_run(chat_id)
        return {"stopped": stopped}


@app.post("/sessions/{chat_id}/action", dependencies=[Depends(require_api_key)])
async def confirm_site_action(chat_id: int, payload: UserActionRequest):
    verify_session_owner(chat_id, payload.owner_user_id)
    handlers = {
        "mesh_assignment": site.handle_mesh_assignment,
        "site_consent:accept": site.handle_site_consent,
        "site_consent:cancel": site.handle_site_consent,
        "site_continue:yes": site.handle_site_continue,
        "site_continue:cancel": site.handle_site_continue,
        "site_start:ready": site.handle_site_start,
        "site_start:cancel": site.handle_site_start,
        "test_consent:accept": site.handle_test_consent,
        "test_consent:cancel": site.handle_test_consent,
        "test_mode:auto": site.handle_test_setup,
        "test_mode:manual": site.handle_test_setup,
        "test_mode:back": site.handle_test_setup,
        "test_mode:cancel": site.handle_test_setup,
        "test_auto:mode:percent": site.handle_test_setup,
        "test_auto:mode:elapsed": site.handle_test_setup,
        "test_start:ready": site.handle_test_start,
        "test_start:cancel": site.handle_test_start,
        "test_auto:fallback:10": site.handle_auto_fallback_duration,
        "test_auto:fallback:15": site.handle_auto_fallback_duration,
        "test_auto:fallback:20": site.handle_auto_fallback_duration,
        "test_auto:fallback:25": site.handle_auto_fallback_duration,
        "test_auto:fallback:30": site.handle_auto_fallback_duration,
    }
    for callback_data in (
        *(f"mesh_assignment:{value}" for value in range(40)),
        *(f"test_auto:percent:{value}" for value in (10, 20, 30, 40)),
        *(f"test_auto:minutes:{value}" for value in (10, 15, 20, 25, 30)),
    ):
        handlers[callback_data] = site.handle_test_setup
    handler = handlers.get(payload.callback_data)
    if handler is None:
        raise HTTPException(status_code=400, detail="Unsupported action")

    async def action(update, context):
        await handler(update, context)

    return await execute(
        chat_id,
        payload.owner_user_id,
        action,
        callback_data=payload.callback_data,
    )


@app.post("/sessions/{chat_id}/results", dependencies=[Depends(require_api_key)])
async def read_test_results(chat_id: int, payload: UserMessageRequest):
    verify_session_owner(chat_id, payload.owner_user_id)

    async def action(update, context):
        await site.results(update, context)

    return await execute(chat_id, payload.owner_user_id, action)


@app.post("/sessions/{chat_id}/close", dependencies=[Depends(require_api_key)])
async def close_site_session(chat_id: int, payload: UserMessageRequest):
    verify_session_owner(chat_id, payload.owner_user_id)

    async def action(update, context):
        await site.close(update, context)

    response = await execute(chat_id, payload.owner_user_id, action)
    contexts.pop(chat_id, None)
    event_buffers.pop(chat_id, None)
    return response


@app.on_event("shutdown")
async def close_browser_sessions():
    for chat_id in list(site.sessions):
        try:
            await site.close_session(chat_id)
        except Exception:
            logger.exception("Could not close browser session %s", chat_id)
