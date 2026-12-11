# LuminaryTAMS — Luminary Telegram Account Management System

**LuminaryTAMS** is a Union Project directly under Luminary Technicals. It currently provides a private, single-Telegram-account management service powered by Telethon and FastAPI.

## Architecture

- Frontend: static web app in `frontend/` (deployed separately).
- Backend: Python FastAPI + Telethon in `backend/`.
- Telegram session: stored under `STORAGE_DIR`; Render uses the persistent disk mounted at `/var/data`.
- Application access: password exchange at `POST /api/auth/login`, returning a short-lived bearer token. All other `/api/*` routes require that token.

## Local setup (Windows)

1. Install Python 3.10 or later.
2. Copy `backend/data/backend.env.example` to `backend/data/backend.env`.
3. Set `API_ID`, `API_HASH`, and a strong `TAMS_APP_PASSWORD` (at least 24 characters). Keep these values private.
4. Run `backend/scripts/setup.bat` once.
5. Run `backend/scripts/start.bat`.
6. Open `http://localhost:3421`.

The backend intentionally does not start a mock Telegram account when Telegram credentials are missing. It returns a configuration error until real Telegram API credentials are present.

## Backend API authentication

First exchange the application password for a token:

```http
POST /api/auth/login
Content-Type: application/json

{"password":"<TAMS_APP_PASSWORD>"}
```

Then send the returned token on all other API requests:

```http
Authorization: Bearer <access_token>
```

The browser WebSocket uses the subprotocol pair `["tams-auth", "<access_token>"]`. Tokens expire after the configured `TAMS_TOKEN_TTL_SECONDS` (default 12 hours). The frontend must complete this login flow before using the protected API.

## Render deployment

The root `render.yaml` defines only the backend service and places it in the existing **Telegram AMS / production** project environment.

Required Render environment variables:

- `API_ID`: Telegram application ID from https://my.telegram.org.
- `API_HASH`: Telegram application hash from https://my.telegram.org.
- `TAMS_APP_PASSWORD`: strong private application password, minimum 24 characters.

The Blueprint configures the Render-hosted same-origin frontend at `https://luminarytams-backend.onrender.com`, `SESSION_NAME`, `STORAGE_DIR`, rate limits, Singapore region and a 1 GB persistent disk. The disk is required so the Telethon session survives restarts and deploys.

The persistent disk requires a paid Render web-service plan. Review the Render plan and disk before applying the Blueprint. Do not deploy this backend as a public, unauthenticated Telegram controller.

## Health check

`GET /api/health` is a public liveness endpoint. It reports whether Telegram credentials and application authentication are configured, but never returns Telegram profile or session information.

## Security

- Never commit `backend/data/backend.env`, Telegram credentials, or Telethon `.session` files.
- Use Render environment variables for production secrets.
- Keep the frontend origin allowlist precise.
- The service currently manages one Telegram account and one Telethon session.
- Telegram account operations are destructive or privacy-sensitive; use the confirmation steps in the frontend before executing them.
