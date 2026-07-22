"""
routers/whatsapp.py

WhatsApp Cloud API integration for the Vanguard OS bot.

Routes:
    GET  /whatsapp/webhook  — Meta verification handshake
    POST /whatsapp/webhook  — Inbound message receiver

Helper:
    send_whatsapp_message(phone, text)  — outbound send via Graph API

Security (non-negotiable):
  - HMAC-SHA256 signature verification on EVERY POST before any processing.
  - Message-ID deduplication against whatsapp_message_dedup table.
  - Processing dispatched as FastAPI BackgroundTask so 200 returns to Meta
    before any Claude call completes (prevents Meta retry storms).
  - WHATSAPP_ACCESS_TOKEN never logged.

Outside the 24 h session window, free-form text sends are rejected by Meta
(error code 131026); send_whatsapp_message() falls back to the pre-approved
WHATSAPP_TEMPLATE_NAME template in that case.
"""

import hashlib
import hmac
import os
import httpx

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from database import get_supabase_client
from bot.flow_engine import handle_inbound_message
from security import is_dev_mode

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])

# ---------------------------------------------------------------------------
# Environment variables
# ---------------------------------------------------------------------------
WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
WHATSAPP_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "")
WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")

# Pre-approved template used to re-open the 24 h session when a free-form
# text send is rejected with error code 131026 ("re-engagement message").
# The template must take exactly one body parameter (the message text).
WHATSAPP_TEMPLATE_NAME = os.getenv("WHATSAPP_TEMPLATE_NAME", "")
WHATSAPP_TEMPLATE_LANG = os.getenv("WHATSAPP_TEMPLATE_LANG", "en_US")

_OUTSIDE_SESSION_WINDOW_ERROR_CODE = 131026

_GRAPH_API_VERSION = "v20.0"
_GRAPH_API_BASE = "https://graph.facebook.com"


# ===========================================================================
# GET /whatsapp/webhook — Meta verification handshake
# ===========================================================================

@router.get("/webhook")
async def verify_webhook(request: Request):
    """
    Meta sends a GET with hub.mode, hub.verify_token, hub.challenge when
    you first register (or re-register) your webhook URL. We must echo back
    hub.challenge as plain text if the verify token matches.
    """
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if not WHATSAPP_VERIFY_TOKEN:
        if is_dev_mode():
            print("[whatsapp] WARNING: WHATSAPP_VERIFY_TOKEN not configured — dev mode, accepting handshake")
            return Response(content=challenge, media_type="text/plain")
        raise HTTPException(status_code=403, detail="Webhook verification failed")

    if mode == "subscribe" and hmac.compare_digest(token or "", WHATSAPP_VERIFY_TOKEN):
        return Response(content=challenge, media_type="text/plain")

    raise HTTPException(status_code=403, detail="Webhook verification failed")


# ===========================================================================
# POST /whatsapp/webhook — Inbound message receiver
# ===========================================================================

@router.post("/webhook")
async def receive_message(request: Request, background_tasks: BackgroundTasks):
    """
    Receive inbound WhatsApp messages from Meta.

    Order of operations (strict):
      1. Verify HMAC-SHA256 signature — reject 401 if invalid.
      2. Parse payload.
      3. Deduplicate by message_id — return 200 immediately if seen before.
      4. Dispatch processing as a BackgroundTask.
      5. Return 200 to Meta immediately.

    Meta retries on non-200 or timeout, so we MUST return 200 quickly.
    """
    # -- 1. Signature verification ----------------------------------------------
    raw_body = await request.body()
    _verify_signature(request, raw_body)  # raises HTTPException(401) on failure

    # -- 2. Parse payload -------------------------------------------------------
    try:
        payload = await request.json()
    except Exception:
        # Malformed JSON — ack to Meta so it stops retrying, then ignore
        return {"status": "ok"}

    # Traverse the nested Meta payload structure
    messages = _extract_messages(payload)

    for msg in messages:
        phone = msg.get("phone")
        text = msg.get("text")
        message_id = msg.get("message_id")

        if not phone or not text or not message_id:
            continue  # Status updates (read receipts etc.) — skip silently

        # -- 3. Deduplication ---------------------------------------------------
        if _is_duplicate(message_id):
            continue  # Already processing — skip

        # -- 4. Dispatch as background task -------------------------------------
        background_tasks.add_task(handle_inbound_message, phone, text)

    # -- 5. Always return 200 to Meta -------------------------------------------
    return {"status": "ok"}


# ===========================================================================
# Outbound helper
# ===========================================================================

async def send_whatsapp_message(phone: str, text: str) -> bool:
    """
    Send a free-form text message to a guest via the WhatsApp Cloud API.

    Returns True on success, False on failure.
    Never raises — a failed send must not crash the webhook handler or
    any background task calling this function.

    If the guest is outside the 24 h session window (error code 131026),
    falls back to the pre-approved WHATSAPP_TEMPLATE_NAME template with the
    message text as its single body parameter.
    """
    if not WHATSAPP_ACCESS_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        print("[whatsapp] Missing WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID — simulating send:")
        print(f"   To: {phone}")
        print(f"   Message: {text}")
        return True

    url = f"{_GRAPH_API_BASE}/{_GRAPH_API_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        # Token value never logged — only presence is confirmed
        "Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone,
        "type": "text",
        "text": {"body": text, "preview_url": False},
    }

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                return True

            error = resp.json().get("error", {}) if _is_json(resp) else {}
            if error.get("code") == _OUTSIDE_SESSION_WINDOW_ERROR_CODE:
                print(f"[whatsapp] Outside 24h session window — falling back to template")
                return await _send_whatsapp_template(client, headers, url, phone, text)

            # Log status + error code only — no token, no message content
            print(f"[whatsapp] Send failed: HTTP {resp.status_code} — {error.get('message', 'unknown error')}")
            return False
    except Exception as exc:
        print(f"[whatsapp] Send exception ({type(exc).__name__}): {exc}")
        return False


def _is_json(resp: httpx.Response) -> bool:
    try:
        resp.json()
        return True
    except Exception:
        return False


async def _send_whatsapp_template(
    client: httpx.AsyncClient,
    headers: dict,
    url: str,
    phone: str,
    text: str,
) -> bool:
    """
    Send the pre-approved re-engagement template as a fallback when a
    free-form text send is rejected for being outside the 24 h window.
    Returns False (without attempting the call) if no template is configured.
    """
    if not WHATSAPP_TEMPLATE_NAME:
        print("[whatsapp] No WHATSAPP_TEMPLATE_NAME configured — cannot send outside-window fallback")
        return False

    template_payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone,
        "type": "template",
        "template": {
            "name": WHATSAPP_TEMPLATE_NAME,
            "language": {"code": WHATSAPP_TEMPLATE_LANG},
            "components": [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": text}],
                }
            ],
        },
    }

    try:
        resp = await client.post(url, headers=headers, json=template_payload)
        if resp.status_code == 200:
            return True
        error = resp.json().get("error", {}) if _is_json(resp) else {}
        print(f"[whatsapp] Template send failed: HTTP {resp.status_code} — {error.get('message', 'unknown error')}")
        return False
    except Exception as exc:
        print(f"[whatsapp] Template send exception ({type(exc).__name__}): {exc}")
        return False


# ===========================================================================
# Internal helpers
# ===========================================================================

def _verify_signature(request: Request, raw_body: bytes) -> None:
    """
    Verify the X-Hub-Signature-256 header against WHATSAPP_APP_SECRET.
    Raises HTTPException(401) if invalid or header is missing.
    This is the only thing stopping anyone from POSTing fake guest messages.
    """
    if not WHATSAPP_APP_SECRET:
        if is_dev_mode():
            # Only bypass in explicit dev mode (ENVIRONMENT=development) —
            # a missing secret in production must fail closed, not silently
            # accept unsigned requests.
            print("[whatsapp] WARNING: WHATSAPP_APP_SECRET not configured — dev mode, bypassing signature verification")
            return
        raise HTTPException(status_code=401, detail="Webhook not configured — rejecting all requests")

    signature_header = request.headers.get("X-Hub-Signature-256", "")
    if not signature_header.startswith("sha256="):
        raise HTTPException(status_code=401, detail="Missing or malformed signature header")

    expected_sig = signature_header[7:]  # Strip "sha256=" prefix
    computed_sig = hmac.new(
        key=WHATSAPP_APP_SECRET.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, computed_sig):
        raise HTTPException(status_code=401, detail="Signature mismatch — request rejected")


def _is_duplicate(message_id: str) -> bool:
    """
    Attempt to insert message_id into whatsapp_message_dedup.
    If the insert fails with a unique-constraint violation, it's a duplicate.
    Returns True if duplicate, False if first time seeing this ID.
    """
    # TODO: this table grows forever — nothing purges old rows. The migration notes
    #       "rows older than 48h are safe to purge" but no cron/cleanup job exists.
    #       Add a scheduled delete (pg_cron or an app task) or the table and its index
    #       will grow unbounded and slow every insert over time.
    # TODO: dedup is not atomic with processing — the row is inserted here, but if the
    #       BackgroundTask later crashes the message is marked "seen" yet never handled,
    #       and Meta's retry is skipped. Consider marking complete only after processing.
    supabase = get_supabase_client()
    try:
        supabase.table("whatsapp_message_dedup").insert(
            {"message_id": message_id}
        ).execute()
        return False  # Insert succeeded — not a duplicate
    except Exception as exc:
        err_str = str(exc).lower()
        if "unique" in err_str or "duplicate" in err_str or "23505" in err_str:
            return True  # Constraint violation — duplicate
        # Different error — log and treat as non-duplicate to avoid blocking
        print(f"[whatsapp] Dedup check error ({type(exc).__name__}): {exc}")
        return False


def _extract_messages(payload: dict) -> list[dict]:
    """
    Parse Meta's webhook payload envelope to extract individual messages.
    Returns a list of {"phone", "text", "message_id"} dicts.
    Non-text message types (image, audio, etc.) are skipped for v1.
    """
    results = []
    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                messages = value.get("messages", [])
                for msg in messages:
                    if msg.get("type") != "text":
                        # TODO: non-text inbound (image, audio, location, button/list
                        #       replies, interactive) is dropped silently — the guest
                        #       gets no acknowledgement and may think the bot is broken.
                        #       At minimum reply "I can only read text messages right now";
                        #       button/list reply types should be mapped to menu choices.
                        continue  # Skip non-text for v1
                    results.append({
                        "phone": msg.get("from"),
                        "text": msg.get("text", {}).get("body", ""),
                        "message_id": msg.get("id"),
                        "timestamp": msg.get("timestamp"),
                    })
    except Exception as exc:
        print(f"[whatsapp] Payload parse error: {exc}")
    return results
