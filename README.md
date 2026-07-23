# Vanguard OS API — WhatsApp Bot Version

FastAPI backend for the V-Link short-term-rental platform: guest verification,
manager notifications, vendor lookup, and a Claude-powered WhatsApp guest
support bot with Telegram manager relay.

## Local development

```powershell
cd "C:\Users\bvoge\OneDrive\Desktop\V-Link\vanguard-api"
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env   # then fill in real values
uvicorn main:app --reload
```

- Health check: `GET http://127.0.0.1:8000/health`
- Swagger UI: `http://127.0.0.1:8000/docs` (disable in prod via `ENABLE_DOCS=false`)

## Required environment variables

See `.env.example` for the full list and inline descriptions. At minimum:

- `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` — database access.
- `API_KEY` — required in the `X-API-Key` header for `/guests`, `/notifications`, `/vendors`.
- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_FALLBACK_CHAT_ID` — manager relay.
- `TELEGRAM_WEBHOOK_SECRET` — random secret (e.g. `openssl rand -hex 32`) registered with Telegram via `setWebhook(secret_token=...)`. Telegram echoes it back as `X-Telegram-Bot-Api-Secret-Token` on every delivery; `/telegram/webhook` rejects all requests without it in production. **Required in Railway.**
- `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID` — WhatsApp Cloud API.
- `WHATSAPP_TEMPLATE_NAME`, `WHATSAPP_TEMPLATE_LANG` — re-engagement template for guests outside the 24h session window.
- `ANTHROPIC_API_KEY` — Claude (bot conversation + urgency classification).
- `CLAUDE_HAIKU_MODEL`, `CLAUDE_SONNET_MODEL` — optional model overrides; the code ships with current defaults, so set these only to roll models forward or pin a cheaper model in tests.
- `GOOGLE_PLACES_API_KEY` — optional; enables live vendor search for urgent problem reports. When unset the bot falls back to the `local_vendors` table, so it's safe to omit.
- `PUBLIC_BASE_URL` — this deployment's public URL; used on startup to auto-register the Telegram webhook. Leave unset for local dev.
- `ENVIRONMENT` — set to `development` (or `dev`/`local`) **only for local testing** to bypass missing-secret checks with a warning instead of a hard reject. Unset or `production` (the default) is correct for Railway — do not set this in prod.
- `ALLOWED_ORIGINS`, `TRUSTED_HOSTS`, `RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW`, `REQUEST_MAX_SIZE`, `ENABLE_DOCS` — production hardening (see `main.py`/`security.py`).

`/whatsapp/webhook` and `/telegram/webhook` are intentionally exempt from the
`X-API-Key` requirement — Meta and Telegram can't send that header, so each
route verifies requests itself (HMAC-SHA256 signature for WhatsApp;
`X-Telegram-Bot-Api-Secret-Token` for Telegram).

## Security

Both webhook endpoints use a **fail-closed** pattern: if the relevant secret
(`WHATSAPP_APP_SECRET` / `WHATSAPP_VERIFY_TOKEN` for WhatsApp;
`TELEGRAM_WEBHOOK_SECRET` for Telegram) is not set in the environment, the
endpoint rejects all requests rather than silently bypassing verification. The
only exception is when `ENVIRONMENT=development` (or `dev`/`local`) is
explicitly set — that enables a bypass with a warning, for local testing
without real API credentials.

This means a forgotten secret in a Railway deployment fails safely (the
webhook stops working) rather than opening the endpoint to unauthenticated
callers. When adding new webhook routes or auth-gated checks in the future,
gate any "missing secret" bypass behind `is_dev_mode()` from `security.py`,
not behind a bare `if not secret:` check.

## Database

The live Supabase project (`V-Link`) already has the core platform schema
(`managers`, `properties`, `reservations`, `tasks`, `local_vendors`,
`guest_conversations`, etc.) managed elsewhere. This repo only owns the
bot-specific tables — see `migrations/add_bot_sessions_and_dedup.sql`:

- `bot_sessions` — per-guest conversation state machine.
- `whatsapp_message_dedup` — inbound message-ID deduplication (Meta retries).
- `bot_sessions.opted_out` — WhatsApp STOP/unsubscribe compliance flag.

Apply migrations via the Supabase Dashboard SQL editor, the Supabase CLI, or
the Supabase MCP `apply_migration` tool.

## Deployment

This service is designed to run on **Railway** (or any platform that builds
the `Dockerfile` and terminates TLS itself) — set `PUBLIC_BASE_URL` to the
Railway-assigned domain so the Telegram webhook self-registers on startup.

A self-hosted Docker + nginx path is also provided for environments without
a managed TLS-terminating platform:

```powershell
docker compose up --build
```

This runs the app container behind an nginx reverse proxy with TLS — place
your certificate at `./certs/fullchain.pem` and `./certs/privkey.pem` first.
**On Railway, skip docker-compose/nginx entirely** — Railway already
terminates TLS and proxies to the container's exposed port.

## Testing

```powershell
pytest -q
```

CI (`.github/workflows/python-app.yml`) runs a syntax check, the test suite,
and `pip-audit` on every push/PR to `main`.
