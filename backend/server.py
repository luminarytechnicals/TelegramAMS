"""
LTMP — Luminary Telegram Management Panel Backend
Reads config from environment variables or backend/data/backend.env
Start with: uvicorn server:app --host 0.0.0.0 --port $PORT
"""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import qrcode
import secrets
import time
from collections import deque
from pathlib import Path
from contextlib import asynccontextmanager

# Load .env from data/backend.env (local dev). On Render, env vars are set in dashboard.
from dotenv import load_dotenv
_env_file = Path(__file__).parent / "data" / "backend.env"
if _env_file.exists():
    load_dotenv(_env_file)

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
import uvicorn

from telethon import TelegramClient, events
from telethon.errors import (
    SessionPasswordNeededError, PhoneCodeExpiredError,
    PhoneCodeInvalidError, FloodWaitError
)
from telethon.tl.functions.messages import ReadHistoryRequest

# This service never simulates a Telegram account. Missing Telegram credentials
# keep the API in a configuration-required state instead of enabling a mock login.


# ── Load Config ───────────────────────────────────────────────────────────────
api_id_str = os.environ.get("API_ID", "").strip()
api_hash_str = os.environ.get("API_HASH", "").strip()
TELEGRAM_CONFIGURED = bool(api_id_str and api_hash_str)

if TELEGRAM_CONFIGURED:
    try:
        API_ID = int(api_id_str)
    except ValueError as exc:
        raise RuntimeError("API_ID must be an integer.") from exc
    API_HASH = api_hash_str
else:
    API_ID = None
    API_HASH = None

PHONE = os.environ.get("PHONE", "").strip()
SESSION = os.environ.get("SESSION_NAME", "luminarytams").strip()
if not SESSION or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in SESSION):
    raise RuntimeError("SESSION_NAME may contain only letters, numbers, underscores, and hyphens.")

PORT = int(os.environ.get("PORT", "10000"))
LOGIN_METHOD = os.environ.get("LOGIN_METHOD", "phone").lower()
if LOGIN_METHOD not in {"phone", "qr"}:
    LOGIN_METHOD = "phone"

RATE_LIMIT = max(1, int(os.environ.get("ACTIONS_PER_MINUTE", "8")))
FLOOD_BUFFER = max(0, int(os.environ.get("FLOOD_WAIT_BUFFER", "5")))
TAMS_APP_PASSWORD = os.environ.get("TAMS_APP_PASSWORD", "")
AUTH_CONFIGURED = len(TAMS_APP_PASSWORD) >= 24
TOKEN_TTL_SECONDS = max(900, int(os.environ.get("TAMS_TOKEN_TTL_SECONDS", "43200")))

FRONTEND_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.environ.get("FRONTEND_ORIGINS", "").split(",")
    if origin.strip()
]
if not FRONTEND_ORIGINS:
    FRONTEND_ORIGINS = [
        "http://localhost:3421",
        "http://127.0.0.1:3421",
        "http://localhost:5500",
        "http://127.0.0.1:5500",
    ]

# Render mounts the persistent disk at /var/data. Local development uses backend/data.
STORAGE_DIR = Path(os.environ.get("STORAGE_DIR", str(Path(__file__).parent / "data")))
SESSION_FILE = STORAGE_DIR / SESSION

ACTION_PATHS = {
    "/api/login/start",
    "/api/login/submit_code",
    "/api/login/submit_2fa",
    "/api/logout",
    "/api/dialogs/read_all",
    "/api/dialog/leave",
    "/api/dialog/archive",
    "/api/dialog/delete_history",
}
action_timestamps = deque()
auth_attempts = {}

# ── App Setup ─────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    print(f"[OK] LuminaryTAMS API starting — telegram_configured={TELEGRAM_CONFIGURED}")
    if not AUTH_CONFIGURED:
        print("[CONFIG] Set TAMS_APP_PASSWORD (minimum 24 characters) before using protected API routes.")
    yield
    if client is not None and client.is_connected():
        await client.disconnect()

app = FastAPI(title="LuminaryTAMS API", docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

client: TelegramClient = None
ws_clients: list[WebSocket] = []
login_state = {"step": "idle", "phone_code_hash": None}


# ── Application access authentication ─────────────────────────────────────────
def _b64url(data: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def issue_access_token() -> str:
    payload = _b64url(json.dumps({
        "exp": int(time.time()) + TOKEN_TTL_SECONDS,
        "nonce": secrets.token_hex(12),
    }, separators=(",", ":")).encode("utf-8"))
    signature = _b64url(hmac.new(
        TAMS_APP_PASSWORD.encode("utf-8"),
        payload.encode("ascii"),
        hashlib.sha256,
    ).digest())
    return f"{payload}.{signature}"


def valid_access_token(token: str) -> bool:
    if not AUTH_CONFIGURED or not token or "." not in token:
        return False
    try:
        payload, supplied_signature = token.split(".", 1)
        expected_signature = _b64url(hmac.new(
            TAMS_APP_PASSWORD.encode("utf-8"),
            payload.encode("ascii"),
            hashlib.sha256,
        ).digest())
        if not hmac.compare_digest(supplied_signature, expected_signature):
            return False
        padded = payload + ("=" * (-len(payload) % 4))
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        return isinstance(claims.get("exp"), int) and claims["exp"] > int(time.time())
    except (ValueError, TypeError, json.JSONDecodeError):
        return False


def _allow_login_attempt(ip: str) -> bool:
    now = time.monotonic()
    attempts = auth_attempts.setdefault(ip, deque())
    while attempts and now - attempts[0] > 600:
        attempts.popleft()
    if len(attempts) >= 5:
        return False
    attempts.append(now)
    return True


@app.post("/api/auth/login")
async def app_login(body: dict, request: Request):
    if not AUTH_CONFIGURED:
        raise HTTPException(
            status_code=503,
            detail="Application access is not configured. Set TAMS_APP_PASSWORD in the service environment.",
        )
    remote_ip = request.client.host if request.client else "unknown"
    if not _allow_login_attempt(remote_ip):
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again later.")
    supplied = body.get("password", "")
    if not isinstance(supplied, str) or not hmac.compare_digest(supplied, TAMS_APP_PASSWORD):
        raise HTTPException(status_code=401, detail="Invalid application password.")
    return {
        "access_token": issue_access_token(),
        "token_type": "bearer",
        "expires_in": TOKEN_TTL_SECONDS,
    }


@app.middleware("http")
async def require_application_access(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith("/api/"):
        return await call_next(request)
    if path in {"/api/health", "/api/auth/login"}:
        return await call_next(request)
    if not AUTH_CONFIGURED:
        return JSONResponse(
            status_code=503,
            content={"detail": "Application access is not configured."},
        )
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not valid_access_token(token.strip()):
        return JSONResponse(status_code=401, content={"detail": "Authentication required."})
    if request.method == "POST" and path in ACTION_PATHS:
        now = time.monotonic()
        while action_timestamps and now - action_timestamps[0] >= 60:
            action_timestamps.popleft()
        if len(action_timestamps) >= RATE_LIMIT:
            return JSONResponse(
                status_code=429,
                content={"detail": "Action rate limit reached. Try again shortly."},
            )
        action_timestamps.append(now)
    return await call_next(request)




# ── Helpers ───────────────────────────────────────────────────────────────────
async def broadcast(event: str, data: dict):
    msg = json.dumps({"event": event, "data": data})
    for ws in list(ws_clients):
        try:
            await ws.send_text(msg)
        except Exception:
            ws_clients.remove(ws)


async def safe_action(fn, *args, **kwargs):
    """Call a Telethon function, auto-retrying on FloodWait."""
    while True:
        try:
            return await fn(*args, **kwargs)
        except FloodWaitError as e:
            wait = e.seconds + FLOOD_BUFFER
            await broadcast("flood_wait", {"seconds": wait})
            await asyncio.sleep(wait)


def get_client():
    global client
    if not TELEGRAM_CONFIGURED:
        raise HTTPException(
            status_code=503,
            detail="Telegram is not configured. Set API_ID and API_HASH in the service environment.",
        )
    if client is None:
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        client = TelegramClient(str(SESSION_FILE), API_ID, API_HASH)
    return client


cached_pfp = None
current_qr_login = None
current_qr_task = None


async def qr_waiter_task(qr_login_obj):
    try:
        await qr_login_obj.wait()
        login_state["step"] = "authorized"
    except asyncio.CancelledError:
        pass
    except SessionPasswordNeededError:
        login_state["step"] = "2fa_needed"
    except Exception as e:
        login_state["step"] = "idle"
        print("QR waiter error:", e)


# ── Auth Routes ───────────────────────────────────────────────────────────────
@app.get("/api/health")
async def health():
    # Public liveness endpoint: never expose account/session/profile information here.
    return {
        "status": "ok",
        "service": "LuminaryTAMS",
        "telegram_configured": TELEGRAM_CONFIGURED,
        "application_auth_configured": AUTH_CONFIGURED,
    }


@app.get("/api/status")
async def status():
    global cached_pfp
    c = get_client()
    if not c.is_connected():
        await c.connect()

    authorized = await c.is_user_authorized()
    if authorized:
        login_state["step"] = "authorized"
        me = await c.get_me()
        if cached_pfp is None:
            try:
                pfp_bytes = await c.download_profile_photo(me, file=bytes)
                if pfp_bytes:
                    cached_pfp = base64.b64encode(pfp_bytes).decode("utf-8")
            except Exception:
                pass
        pfp_base64 = cached_pfp
        return {
            "connected": True,
            "authorized": True,
            "name": f"{me.first_name or ''} {me.last_name or ''}".strip(),
            "username": me.username,
            "phone": me.phone,
            "id": me.id,
            "pfp": pfp_base64,
            "session": SESSION,
        }
    return {
        "connected": True,
        "authorized": False,
        "step": login_state.get("step", "idle"),
    }


@app.post("/api/login/start")
async def login_start(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    c = get_client()
    await c.connect()

    if await c.is_user_authorized():
        return {"status": "already_authorized"}

    method = body.get("method", LOGIN_METHOD)
    if method not in {"phone", "qr"}:
        raise HTTPException(status_code=400, detail="Login method must be phone or qr.")

    if method == "qr":
        global current_qr_login, current_qr_task
        if current_qr_task and not current_qr_task.done():
            current_qr_task.cancel()

        current_qr_login = await c.qr_login()
        tg_url = current_qr_login.url

        qr = qrcode.QRCode(box_size=6, border=2)
        qr.add_data(tg_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf)
        qr_b64 = base64.b64encode(buf.getvalue()).decode()

        login_state["step"] = "qr_pending"
        current_qr_task = asyncio.create_task(qr_waiter_task(current_qr_login))
        return {"status": "qr_generated", "qr_base64": qr_b64, "tg_url": tg_url}

    else:
        phone = str(body.get("phone") or PHONE).strip()
        if not phone:
            raise HTTPException(status_code=400, detail="Enter the Telegram phone number.")
        sent = await c.send_code_request(phone)
        login_state["step"] = "code_sent"
        login_state["phone_code_hash"] = sent.phone_code_hash
        login_state["phone"] = phone
        return {"status": "code_sent"}


@app.post("/api/login/submit_code")
async def submit_code(body: dict):
    code = str(body.get("code", "")).strip()
    if not login_state.get("phone") or not login_state.get("phone_code_hash"):
        raise HTTPException(status_code=409, detail="Start a phone login before submitting an OTP.")
    if not code:
        raise HTTPException(status_code=400, detail="Enter the Telegram OTP.")
    c = get_client()
    try:
        await c.sign_in(
            phone=login_state["phone"],
            code=code,
            phone_code_hash=login_state["phone_code_hash"],
        )
        login_state["step"] = "authorized"
        me = await c.get_me()
        await broadcast("authorized", {"name": me.first_name})
        return {"status": "authorized"}
    except SessionPasswordNeededError:
        login_state["step"] = "2fa_needed"
        return {"status": "2fa_needed"}
    except PhoneCodeInvalidError:
        return {"status": "error", "message": "Invalid code, try again."}
    except PhoneCodeExpiredError:
        return {"status": "error", "message": "Code expired, restart login."}


@app.post("/api/login/submit_2fa")
async def submit_2fa(body: dict):
    c = get_client()
    try:
        await c.sign_in(password=body.get("password", ""))
        login_state["step"] = "authorized"
        me = await c.get_me()
        await broadcast("authorized", {"name": me.first_name})
        return {"status": "authorized"}
    except Exception:
        return {"status": "error", "message": "Telegram 2FA verification failed."}


@app.post("/api/logout")
async def logout():
    global client, cached_pfp, current_qr_login, current_qr_task
    if current_qr_task and not current_qr_task.done():
        current_qr_task.cancel()
    c = get_client()
    try:
        await c.log_out()
    except Exception:
        pass
    client = None
    cached_pfp = None
    current_qr_login = None
    current_qr_task = None
    # Clean up session files
    SESSION_FILE.with_suffix(".session").unlink(missing_ok=True)
    SESSION_FILE.with_suffix(".session-journal").unlink(missing_ok=True)
    login_state["step"] = "idle"
    return {"status": "logged_out"}


# ── Data Routes ───────────────────────────────────────────────────────────────
@app.get("/api/dialogs")
async def get_dialogs(limit: int = 100):
    c = get_client()
    if not await c.is_user_authorized():
        return {"error": "not_authorized"}
    dialogs = await c.get_dialogs(limit=limit)
    result = []
    for d in dialogs:
        result.append({
            "id": d.id,
            "name": d.name,
            "type": ("channel" if d.is_channel else "group" if d.is_group else "chat"),
            "unread": d.unread_count,
            "pinned": d.pinned,
            "archived": d.archived,
            "date": str(d.date) if d.date else None,
        })
    return {"dialogs": result}


@app.post("/api/dialogs/read_all")
async def read_all_dialogs(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    c = get_client()
    if not await c.is_user_authorized():
        return {"error": "not_authorized"}

    type_ = body.get("type", "all")
    dialogs = await c.get_dialogs(limit=200)
    count = 0

    for d in dialogs:
        if type_ == "group" and not d.is_group:
            continue
        if type_ == "channel" and not d.is_channel:
            continue
        if type_ == "chat" and (d.is_group or d.is_channel):
            continue

        if d.unread_count > 0:
            try:
                await c(ReadHistoryRequest(peer=d.entity, max_id=0))
                count += 1
            except Exception as e:
                print(f"Error marking {d.name} as read: {e}")

    return {"status": "ok", "marked_read": count}


@app.post("/api/dialog/leave")
async def leave_dialog(body: dict):
    c = get_client()
    if not await c.is_user_authorized():
        return {"error": "not_authorized"}
    dialogs = await c.get_dialogs()
    dialog = next((d for d in dialogs if d.id == int(body["id"])), None)
    if not dialog:
        try:
            entity = await c.get_entity(int(body["id"]))
            await safe_action(c.delete_dialog, entity)
            return {"status": "left", "id": body["id"]}
        except Exception as e:
            return {"status": "error", "message": f"Channel not found: {str(e)}"}
    await safe_action(c.delete_dialog, dialog.entity)
    return {"status": "left", "id": body["id"]}


@app.post("/api/dialog/archive")
async def archive_dialog(body: dict):
    from telethon.tl.functions.folders import EditPeerFoldersRequest
    from telethon.tl.types import InputFolderPeer
    c = get_client()
    if not await c.is_user_authorized():
        return {"error": "not_authorized"}
    dialogs = await c.get_dialogs()
    dialog = next((d for d in dialogs if d.id == int(body["id"])), None)
    if not dialog:
        try:
            entity = await c.get_entity(int(body["id"]))
            peer = await c.get_input_entity(entity)
        except Exception as e:
            return {"status": "error", "message": f"Channel not found: {str(e)}"}
    else:
        peer = await c.get_input_entity(dialog.entity)

    await c(EditPeerFoldersRequest(
        folder_peers=[InputFolderPeer(peer=peer, folder_id=1)]
    ))
    return {"status": "archived", "id": body["id"]}


@app.post("/api/dialog/delete_history")
async def delete_history(body: dict):
    c = get_client()
    if not await c.is_user_authorized():
        return {"error": "not_authorized"}
    dialogs = await c.get_dialogs()
    dialog = next((d for d in dialogs if d.id == int(body["id"])), None)
    if not dialog:
        try:
            entity = await c.get_entity(int(body["id"]))
            await safe_action(c.delete_dialog, entity, revoke=body.get("revoke", False))
            return {"status": "deleted", "id": body["id"]}
        except Exception as e:
            return {"status": "error", "message": f"Chat not found: {str(e)}"}
    await safe_action(c.delete_dialog, dialog.entity, revoke=body.get("revoke", False))
    return {"status": "deleted", "id": body["id"]}


# ── WebSocket ─────────────────────────────────────────────────────────────────
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    # Browser WebSocket cannot set Authorization headers; use the negotiated
    # subprotocol pair ["tams-auth", "<short-lived-access-token>"] instead.
    protocols = ws.scope.get("subprotocols", [])
    token = protocols[1] if len(protocols) > 1 and protocols[0] == "tams-auth" else ""
    if not valid_access_token(token):
        await ws.close(code=4401)
        return
    await ws.accept(subprotocol="tams-auth")
    ws_clients.append(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        if ws in ws_clients:
            ws_clients.remove(ws)


# Serve the bundled frontend during local development. API routes above take precedence.
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")


if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=PORT, reload=False, log_level="info")
