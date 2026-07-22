"""
routers/telegram_relay.py

Two-way Telegram ↔ WhatsApp manager relay for the Vanguard OS bot.

Routes:
    POST /telegram/webhook  — Receives Telegram updates (manager replies)

Startup utility:
    register_telegram_webhook()  — Call once to set your Railway URL as the
                                   Telegram bot's webhook target.

How it works:
  1. Every manager escalation alert sent via notifications.py embeds a routing
     token at the end of the message:
         [GUEST:+1234567890|SESSION:uuid-here]

  2. When a manager replies to that Telegram message, this handler:
       a. Parses the routing token from the original message text.
       b. Finds the matching guest_phone.
       c. Forwards the manager's reply to the guest via send_whatsapp_message().
       d. Logs the outbound message to guest_conversations.

  3. Returns 200 to Telegram always — Telegram retries on non-200 so we must
     never return an error status even if forwarding fails.

Matching strategy:
  - Primary: reply_to_message — manager replies directly to the alert thread.
    We read the original message's text to extract the routing token.
  - Fallback: manager prefixes their message with the guest phone number,
    e.g. "+1234567890 The cleaner will be there at 3pm" (documented in the
    alert message itself for non-thread clients).
"""

import hmac
import html  # TODO: imported but unused in this module — remove it, or actually escape
             #       manager_text before embedding it in the HTML-parse-mode Telegram
             #       payloads / WhatsApp replies below (see _process_update / _approve_guest).
import os
import re
import httpx

from fastapi import APIRouter, Request, Response
from database import get_supabase_client
from security import is_dev_mode

router = APIRouter(prefix="/telegram", tags=["telegram"])

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
_TELEGRAM_API_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

# Telegram's own webhook auth mechanism: setWebhook(secret_token=...) makes
# Telegram echo this value back in the X-Telegram-Bot-Api-Secret-Token header
# on every request. Without this, /telegram/webhook has NO verification that
# a request actually came from Telegram — the URL path is predictable
# (/telegram/webhook) and anyone who finds it can POST a forged "manager
# reply" containing APPROVE, granting themselves guest access + WiFi
# credentials, or relay arbitrary messages to any guest. This closes that.
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")

# Routing token pattern embedded by notifications.py in every escalation alert
# Example: [GUEST:+447911123456|SESSION:3fa85f64-5717-4562-b3fc-2c963f66afa6]
_ROUTING_TOKEN_RE = re.compile(
    r"\[GUEST:(\+?[\d\s\-]+)\|?(?:SESSION:([\w\-]+))?\]",
    re.IGNORECASE,
)


# ===========================================================================
# POST /telegram/webhook — inbound Telegram update (manager reply)
# ===========================================================================

@router.post("/webhook")
async def telegram_webhook(request: Request):
    """
    Receive Telegram updates. Only processes Message updates where the
    manager replies to an alert thread (reply_to_message) or uses the
    phone prefix fallback. Everything else is silently acknowledged.

    Always returns 200 — Telegram retries on any other status. Requests
    that fail secret-token verification are acknowledged but NOT processed,
    so an attacker probing the endpoint gets no signal either way.
    """
    if not _verify_telegram_secret(request):
        return Response(status_code=200)

    try:
        update = await request.json()
    except Exception:
        return Response(status_code=200)

    await _process_update(update)
    return Response(status_code=200)


def _verify_telegram_secret(request: Request) -> bool:
    """
    Verify the X-Telegram-Bot-Api-Secret-Token header set by Telegram on
    every webhook delivery (see register_telegram_webhook, which registers
    this same value via setWebhook's secret_token param).

    Fails closed in production if TELEGRAM_WEBHOOK_SECRET isn't configured —
    only bypassed in explicit dev mode (ENVIRONMENT=development), matching
    the pattern used for the WhatsApp webhook checks.
    """
    if not TELEGRAM_WEBHOOK_SECRET:
        if is_dev_mode():
            print("[telegram_relay] WARNING: TELEGRAM_WEBHOOK_SECRET not configured — dev mode, bypassing verification")
            return True
        print("[telegram_relay] TELEGRAM_WEBHOOK_SECRET not configured — rejecting all requests")
        return False

    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    return hmac.compare_digest(received, TELEGRAM_WEBHOOK_SECRET)


async def _process_update(update: dict) -> None:
    """Extract the manager's reply and forward it to the guest on WhatsApp."""
    # TODO: telegram_webhook() calls this without a try/except, but _approve_guest()
    #       and _find_session_by_phone() issue raw Supabase calls that can raise. An
    #       unhandled exception here bubbles up to a 500 response, which breaks the
    #       "always return 200" contract in the docstring and triggers Telegram retries
    #       (and duplicate guest approvals). Wrap the body so processing errors are
    #       logged but the endpoint still returns 200.
    message = update.get("message")
    if not message:
        return  # Not a message update (could be edited_message, callback_query, etc.)

    # We only care about text messages from managers
    manager_text = message.get("text", "").strip()
    if not manager_text:
        return

    guest_phone = _extract_guest_phone(message)
    if not guest_phone:
        # Can't identify which guest this reply targets — log and bail
        print("[telegram_relay] Could not extract guest_phone from manager reply — skipping")
        return

    # Identify the bot_sessions row for additional context
    session = _find_session_by_phone(guest_phone)

    # Intercept APPROVE / DENY before forwarding to guest
    command = manager_text.strip().upper()
    if command in ("APPROVE", "DENY"):
        if command == "APPROVE":
            await _approve_guest(update, guest_phone, manager_text)
        # DENY: silently acknowledge — no WhatsApp message to guest
        return  # do not fall through to the normal forward logic

    # Forward to guest on WhatsApp
    from routers.whatsapp import send_whatsapp_message

    forwarded = (
        f"💬 *Message from your property manager:*\n\n{manager_text}"
    )
    success = await send_whatsapp_message(guest_phone, forwarded)

    if success:
        _log_relay(guest_phone, manager_text, forwarded, session)
        print(f"[telegram_relay] Manager reply forwarded to guest (phone masked)")
    else:
        print(f"[telegram_relay] Failed to forward manager reply to guest — WhatsApp send error")


def _extract_guest_phone(message: dict) -> str | None:
    """
    Try to extract the guest phone from the Telegram message using two strategies:

    1. reply_to_message: manager replied to the alert thread — parse the
       routing token from the original message text.
    2. Prefix fallback: manager started their message with the phone number.
    """
    # Strategy 1: Reply to original alert message
    reply_to = message.get("reply_to_message")
    if reply_to:
        original_text = reply_to.get("text", "") or reply_to.get("caption", "")
        match = _ROUTING_TOKEN_RE.search(original_text)
        if match:
            return match.group(1).strip()

    # Strategy 2: Manager prefixed their message with phone number
    # Pattern: "+44XXXXXXXXXX message text" or "0044XXXXXXXXXX message text"
    text = message.get("text", "")
    prefix_match = re.match(r"^(\+?[\d]{7,15})\s+", text)
    if prefix_match:
        return prefix_match.group(1).strip()

    return None


def _find_session_by_phone(guest_phone: str) -> dict | None:
    """Look up the most recent active session for this guest phone."""
    supabase = get_supabase_client()
    try:
        res = (
            supabase.table("bot_sessions")
            .select("id, guest_phone, current_step, manager_id, reservation_id, property_id, context")
            .eq("guest_phone", guest_phone)
            .order("last_active_at", desc=True)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None
    except Exception:
        return None


def _log_relay(
    guest_phone: str,
    manager_text: str,
    forwarded_text: str,
    session: dict | None,
) -> None:
    """
    Log the relayed manager reply to guest_conversations.
    direction='outbound', event_type='manager_reply', ai_handled=false.

    manager_id, reservation_id, and property_id are NOT NULL on this table,
    so skip the insert (rather than failing) if no matching bot_sessions
    row was found for this guest.
    """
    manager_id = session.get("manager_id") if session else None
    reservation_id = session.get("reservation_id") if session else None
    property_id = session.get("property_id") if session else None

    if not (manager_id and reservation_id and property_id):
        print("[telegram_relay] Skipping conversation log — no session/ids found for guest")
        return

    supabase = get_supabase_client()
    try:
        supabase.table("guest_conversations").insert({
            "manager_id": manager_id,
            "reservation_id": reservation_id,
            "property_id": property_id,
            "guest_phone": guest_phone,
            "event_type": "manager_reply",
            "direction": "outbound",
            "message_summary": f"Manager replied: {manager_text[:100]}",
            "raw_message": forwarded_text[:4000],
            "ai_handled": False,
        }).execute()
    except Exception as exc:
        print(f"[telegram_relay] Conversation log failed: {exc}")


# ===========================================================================
# Approval flow helpers
# ===========================================================================

async def _approve_guest(update: dict, guest_phone: str, manager_text: str) -> None:
    """
    Manager sent APPROVE via Telegram in reply to an unverified-guest alert.
    Grant the guest bot access and notify them on WhatsApp.
    """
    from routers.whatsapp import send_whatsapp_message
    from bot.structured_replies import MAIN_MENU

    session = _find_session_by_phone(guest_phone)
    if not session:
        print(f"[telegram_relay] APPROVE received but no session found for guest (phone masked)")
        return

    ctx = session.get("context") or {}
    guest_name = ctx.get("collected_name", "Guest")
    property_name = ctx.get("collected_property", "your property")

    property_data = _lookup_property_by_name(property_name)

    approved_ctx = {
        **ctx,
        "guest_name": guest_name,
        "property_name": property_name,
        "manager_approved": True,
    }
    if property_data:
        approved_ctx.update({
            "wifi_name": property_data.get("wifi_name"),
            "wifi_password": property_data.get("wifi_password"),
            "check_in_instructions": property_data.get("check_in_instructions"),
            "property_id": str(property_data.get("id", "")),
            "manager_id": str(property_data.get("manager_id", "")),
            "telegram_chat_id": property_data.get("telegram_chat_id"),
        })

    supabase = get_supabase_client()
    supabase.table("bot_sessions").update({
        "is_verified": True,
        "current_step": "main_menu",
        "context": approved_ctx,
        "property_id": property_data.get("id") if property_data else None,
        "manager_id": property_data.get("manager_id") if property_data else None,
    }).eq("id", session["id"]).execute()

    welcome = (
        f"✅ Great news, {guest_name}! The property manager has approved your access.\n\n"
        f"Welcome to the assistant for *{property_name}*.\n\n"
        f"{MAIN_MENU}"
    )
    await send_whatsapp_message(guest_phone, welcome)
    print(f"[telegram_relay] Guest approved by manager — access granted (phone masked)")


def _lookup_property_by_name(name_input: str) -> dict | None:
    """
    Find a property row by name (case-insensitive partial match).
    Also joins managers to get telegram_chat_id.
    Returns the property row dict or None.
    """
    # TODO: this does an unbounded ilike "%name%" match and grabs the first row, so an
    #       APPROVE can bind a guest to the wrong property when names overlap (e.g.
    #       "Sea Breeze" vs "Sea Breeze 2") — silently leaking another property's WiFi
    #       and check-in details. Match more strictly, and if more than one row matches
    #       ask the manager to disambiguate instead of picking arbitrarily.
    supabase = get_supabase_client()
    try:
        res = (
            supabase.table("properties")
            .select("id, property_name, wifi_name, wifi_password, check_in_instructions, manager_id, managers(telegram_chat_id)")
            .ilike("property_name", f"%{name_input}%")
            .eq("is_active", True)
            .limit(1)
            .execute()
        )
        if res.data:
            row = res.data[0]
            mgr = row.pop("managers", {}) or {}
            row["telegram_chat_id"] = mgr.get("telegram_chat_id")
            return row
        return None
    except Exception as exc:
        print(f"[telegram_relay] Property lookup failed: {exc}")
        return None


# ===========================================================================
# Startup utility — register Telegram webhook
# ===========================================================================

async def register_telegram_webhook(base_url: str) -> bool:
    """
    Register this FastAPI app's /telegram/webhook endpoint as the Telegram
    bot's webhook target.

    Call this once after deployment (or add to app startup event if you want
    it auto-registered):
        from routers.telegram_relay import register_telegram_webhook
        await register_telegram_webhook("https://v-link-production.up.railway.app")

    Returns True on success.
    """
    if not TELEGRAM_BOT_TOKEN:
        print("[telegram_relay] TELEGRAM_BOT_TOKEN not set — cannot register webhook")
        return False

    webhook_url = f"{base_url.rstrip('/')}/telegram/webhook"

    payload = {
        "url": webhook_url,
        "allowed_updates": ["message"],
        "drop_pending_updates": True,
    }
    if TELEGRAM_WEBHOOK_SECRET:
        # Telegram echoes this back on every delivery as
        # X-Telegram-Bot-Api-Secret-Token — see _verify_telegram_secret().
        payload["secret_token"] = TELEGRAM_WEBHOOK_SECRET
    else:
        print("[telegram_relay] WARNING: TELEGRAM_WEBHOOK_SECRET not set — registering webhook WITHOUT secret_token verification")

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{_TELEGRAM_API_BASE}/setWebhook",
                json=payload,
            )
            data = resp.json()
            if data.get("ok"):
                print(f"[telegram_relay] Webhook registered: {webhook_url}")
                return True
            else:
                print(f"[telegram_relay] Webhook registration failed: {data.get('description')}")
                return False
    except Exception as exc:
        print(f"[telegram_relay] Webhook registration error: {exc}")
        return False
