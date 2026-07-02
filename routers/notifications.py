"""
routers/notifications.py

Existing manager notification routes — MINIMALLY REFACTORED.

Changes from original:
  - Core Telegram-send logic extracted into `notify_manager_telegram()` so
    the WhatsApp bot can call it directly (no HTTP hop).
  - Escalation alerts now embed a structured token  [GUEST:<phone>|SESSION:<id>]
    at the end of the message body so telegram_relay.py can route manager
    replies back to the correct WhatsApp guest session.
  - The existing `/notify-manager` route signature is 100% unchanged.

DO NOT modify route signatures. Import `notify_manager_telegram` from bot code.
"""

import os
import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from security import get_api_key

router = APIRouter(prefix="/notifications", tags=["notifications"], dependencies=[Depends(get_api_key)])

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"


# ---------------------------------------------------------------------------
# Pydantic models (existing)
# ---------------------------------------------------------------------------

class NotifyManagerRequest(BaseModel):
    manager_id: str
    message: str
    telegram_chat_id: str | None = None


# ---------------------------------------------------------------------------
# Core logic — callable directly from bot code (no HTTP hop)
# ---------------------------------------------------------------------------

async def notify_manager_telegram(
    chat_id: str,
    message: str,
    guest_phone: str | None = None,
    session_id: str | None = None,
    extra_context: dict | None = None,
) -> bool:
    """
    Send a Telegram message to a manager's chat.

    Appends a routing token when guest_phone is provided so that
    telegram_relay.py can match a manager reply to the correct guest session:

        [GUEST:+1234567890|SESSION:uuid-here]

    Returns True on success, False on failure (never raises — callers must
    not depend on Telegram being reachable).
    """
    if not TELEGRAM_BOT_TOKEN:
        print("[notifications] TELEGRAM_BOT_TOKEN not set — skipping Telegram send")
        return False

    body = message

    # Append extra context block if provided
    if extra_context:
        ctx_lines = "\n".join(f"  {k}: {v}" for k, v in extra_context.items())
        body = f"{body}\n\n📋 Context:\n{ctx_lines}"

    # Routing token — MUST remain at the end of the message for reliable parsing
    if guest_phone:
        token_parts = [f"GUEST:{guest_phone}"]
        if session_id:
            token_parts.append(f"SESSION:{session_id}")
        routing_token = "|".join(token_parts)
        body = f"{body}\n\n[{routing_token}]"

    payload = {
        "chat_id": chat_id,
        "text": body,
        "parse_mode": "HTML",
    }

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{TELEGRAM_API_BASE}/sendMessage",
                json=payload,
            )
            resp.raise_for_status()
            return True
    except Exception as exc:
        # Log without exposing token or chat_id values
        print(f"[notifications] Telegram send failed: {type(exc).__name__}: {exc}")
        return False


async def lookup_manager_chat_id(manager_id: str) -> str | None:
    """
    Fetch telegram_chat_id for a manager from Supabase.
    Used when the caller only has manager_id, not the chat_id directly.
    """
    from database import get_supabase_client
    supabase = get_supabase_client()
    try:
        res = (
            supabase.table("managers")
            .select("telegram_chat_id")
            .eq("id", manager_id)
            .single()
            .execute()
        )
        return res.data.get("telegram_chat_id") if res.data else None
    except Exception as exc:
        print(f"[notifications] Failed to look up manager chat_id: {exc}")
        return None


# ---------------------------------------------------------------------------
# Existing HTTP route — signature unchanged
# ---------------------------------------------------------------------------

@router.post("/notify-manager")
async def notify_manager(request: NotifyManagerRequest):
    """Existing route — unchanged signature."""
    chat_id = request.telegram_chat_id

    # Fallback: look up chat_id from manager_id if not supplied directly
    if not chat_id and request.manager_id:
        chat_id = await lookup_manager_chat_id(request.manager_id)

    if not chat_id:
        return {"success": False, "detail": "No Telegram chat ID found for this manager"}

    success = await notify_manager_telegram(
        chat_id=chat_id,
        message=request.message,
    )
    return {"success": success}
