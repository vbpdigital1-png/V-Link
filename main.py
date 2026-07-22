"""
main.py — Vanguard OS FastAPI entry point.

Routers registered here:
  Existing (unchanged signatures):
    /guests         — verify-guest, booking-details
    /notifications  — notify-manager
    /vendors        — find-vendor

  New (WhatsApp bot):
    /whatsapp       — webhook GET/POST, outbound send
    /telegram       — inbound webhook for manager→guest relay
"""

import asyncio
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from dotenv import load_dotenv

# Existing routers
from routers.guests import router as guests_router
from routers.notifications import router as notifications_router
from routers.vendors import router as vendors_router

# New bot routers
from routers.whatsapp import router as whatsapp_router
from routers.telegram_relay import router as telegram_relay_router

load_dotenv()


def get_allowed_origins():
    origins = os.getenv("ALLOWED_ORIGINS", "")
    return [origin.strip() for origin in origins.split(",") if origin.strip()]


def get_trusted_hosts():
    hosts = os.getenv("TRUSTED_HOSTS", "")
    host_list = [host.strip() for host in hosts.split(",") if host.strip()]
    if host_list:
        host_list.append("testserver")
    return host_list


def get_max_request_size():
    try:
        return int(os.getenv("REQUEST_MAX_SIZE", "1048576"))
    except ValueError:
        return 1048576


def get_rate_limit_settings():
    try:
        return int(os.getenv("RATE_LIMIT_REQUESTS", "60")), int(os.getenv("RATE_LIMIT_WINDOW", "60"))
    except ValueError:
        return 60, 60


def get_docs_urls():
    if os.getenv("ENABLE_DOCS", "true").lower() in ("false", "0", "no"):
        return None, None, None
    return "/docs", "/redoc", "/openapi.json"


docs_url, redoc_url, openapi_url = get_docs_urls()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup — register the Telegram webhook against this deployment's
    # public URL. Set PUBLIC_BASE_URL (e.g. https://v-link-production.up.railway.app)
    # in the environment; skipped if unset (e.g. local dev without a public URL).
    base_url = os.getenv("PUBLIC_BASE_URL", "")
    if base_url:
        from routers.telegram_relay import register_telegram_webhook
        # TODO: the return value is ignored — if Telegram webhook registration fails
        #       (bad token, network blip) the app still starts and silently stops
        #       relaying manager replies. Log/alert on a False result, and consider
        #       a bounded retry so a transient failure at boot doesn't disable relay
        #       for the whole process lifetime.
        await register_telegram_webhook(base_url)
    else:
        print("[startup] PUBLIC_BASE_URL not set — skipping Telegram webhook registration")
    yield


app = FastAPI(
    title="Vanguard OS API",
    description="Multi-tenant B2B short-term rental management platform",
    version="2.0.0",
    docs_url=docs_url,
    redoc_url=redoc_url,
    openapi_url=openapi_url,
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# CORS — restricted to ALLOWED_ORIGINS (comma-separated). No origins = no
# cross-origin browser access; webhook callers (Meta/Telegram) aren't
# affected by CORS since they're server-to-server.
# ---------------------------------------------------------------------------
allowed_origins = get_allowed_origins()
if allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

# ---------------------------------------------------------------------------
# Trusted hosts — set TRUSTED_HOSTS to your public hostname(s) in production.
# ---------------------------------------------------------------------------
trusted_hosts = get_trusted_hosts()
if trusted_hosts:
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=trusted_hosts,
    )

# TODO: This rate limiter is in-process only. The Dockerfile runs uvicorn with
#       --workers 4, so each worker keeps its own rate_limit_store and the real
#       limit becomes RATE_LIMIT_REQUESTS × 4. On Railway with multiple replicas
#       it's multiplied again. Move shared rate-limit state to Redis (or an
#       external gateway) before relying on this in production.
# TODO: rate_limit_store grows unbounded — every distinct client IP is added and
#       never evicted, so this leaks memory over the process lifetime. Add periodic
#       eviction of entries whose window has expired (or use a TTL-backed store).
rate_limit_store = {}
rate_limit_lock = asyncio.Lock()


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    max_size = get_max_request_size()
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            content_length_value = int(content_length)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
        if content_length_value > max_size:
            raise HTTPException(status_code=413, detail="Request payload too large")

    max_requests, window_seconds = get_rate_limit_settings()
    # TODO: request.client.host is the immediate peer, which behind Railway's proxy
    #       (or the bundled nginx) is the proxy IP — so all traffic collapses onto a
    #       single bucket and one noisy client can rate-limit everyone. Parse the
    #       left-most X-Forwarded-For entry (validated against a trusted proxy) here.
    # TODO: this rate limit also applies to /whatsapp/webhook and /telegram/webhook.
    #       Meta/Telegram deliveries all share provider IPs, so a burst of legitimate
    #       webhook traffic can trip the 429 and cause dropped messages + retry storms.
    #       Exempt the webhook routes (or key them differently) from this limiter.
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()

    async with rate_limit_lock:
        state = rate_limit_store.get(client_ip)
        if state is None or now - state["window_start"] >= window_seconds:
            state = {"count": 0, "window_start": now}
        state["count"] += 1
        rate_limit_store[client_ip] = state
        remaining = max_requests - state["count"]
        if state["count"] > max_requests:
            raise HTTPException(status_code=429, detail="Too many requests")

    response = await call_next(request)
    response.headers["X-RateLimit-Limit"] = str(max_requests)
    response.headers["X-RateLimit-Remaining"] = str(max(0, remaining))

    forwarded_proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    if forwarded_proto.lower() == "https":
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains; preload"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Cache-Control"] = "no-store"

    return response


# ---------------------------------------------------------------------------
# Register routers
# ---------------------------------------------------------------------------
app.include_router(guests_router)
app.include_router(notifications_router)
app.include_router(vendors_router)
app.include_router(whatsapp_router)
app.include_router(telegram_relay_router)


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------
# TODO: this is a liveness check only — it always returns 200 even when Supabase,
#       Telegram, or the WhatsApp API are unreachable. Add a separate readiness
#       probe that verifies the Supabase connection so orchestrators don't route
#       traffic to an instance that can't actually serve requests.
@app.get("/health")
async def health():
    return {"status": "ok", "service": "vanguard-os-api"}


# ---------------------------------------------------------------------------
# Root
# ---------------------------------------------------------------------------
@app.get("/")
async def root():
    return {"message": "Vanguard OS API — running"}
