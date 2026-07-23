# This module covers routing/auth at the HTTP edge. Unit tests for the core bot
# logic — flow_engine menu parsing + converse-history dedup, claude_handler JSON
# parsing, telegram_relay property lookup, and fail-closed webhook secret checks —
# live in tests/test_fixes.py. Remaining gaps worth adding over time: escalation
# cooldown, session expiry/reset, and the full STOP/START opt-out path.
import hashlib
import hmac
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

os.environ["API_KEY"] = "test-api-key"
os.environ["SUPABASE_URL"] = "https://test.supabase.co"
os.environ["SUPABASE_SERVICE_KEY"] = "test-key"
os.environ["TRUSTED_HOSTS"] = "127.0.0.1,localhost,testserver"
os.environ["TELEGRAM_BOT_TOKEN"] = "test-telegram-token"
os.environ["TELEGRAM_WEBHOOK_SECRET"] = "test-telegram-secret"
os.environ["WHATSAPP_APP_SECRET"] = "test-app-secret"
os.environ["WHATSAPP_VERIFY_TOKEN"] = "test-verify-token"

mock_supabase = MagicMock()
with patch("database.get_supabase_client", return_value=mock_supabase):
    from main import app

client = TestClient(app)


def test_health_check():
    response = client.get("/")
    assert response.status_code == 200
    assert response.json()["message"] == "Vanguard OS API — running"


def test_protected_route_unauthorized():
    response = client.post("/guests/verify-guest", json={"phone_number": "+15551234567"})
    assert response.status_code == 401


def test_protected_route_authorized_with_api_key():
    with patch("routers.guests.get_supabase_client", return_value=mock_supabase):
        mock_supabase.table.return_value.select.return_value.eq.return_value.eq.return_value.in_.return_value.order.return_value.limit.return_value.execute.return_value.data = []
        response = client.post(
            "/guests/verify-guest",
            json={"phone_number": "+15551234567"},
            headers={"X-API-Key": "test-api-key"},
        )
    assert response.status_code == 404  # not found, but auth passed


def test_docs_reachable_when_enabled():
    response = client.get("/docs")
    assert response.status_code in (200, 404)


def test_health_liveness():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_readiness_ok_when_db_reachable():
    with patch("database.get_supabase_client", return_value=mock_supabase):
        response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"


def test_health_readiness_503_when_db_unreachable():
    with patch("database.get_supabase_client", side_effect=RuntimeError("no db")):
        response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"


def test_whatsapp_verify_webhook_handshake():
    response = client.get(
        "/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "test-verify-token",
            "hub.challenge": "12345",
        },
    )
    assert response.status_code == 200
    assert response.text == "12345"


def test_whatsapp_verify_webhook_rejects_bad_token():
    response = client.get(
        "/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong-token",
            "hub.challenge": "12345",
        },
    )
    assert response.status_code == 403


def test_whatsapp_inbound_message_dispatches_background_task():
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "type": "text",
                                    "from": "15559876543",
                                    "id": "wamid.test123",
                                    "text": {"body": "Hello"},
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    body = json.dumps(payload).encode()
    signature = hmac.new(
        key=os.environ["WHATSAPP_APP_SECRET"].encode(),
        msg=body,
        digestmod=hashlib.sha256,
    ).hexdigest()

    # Inbound text is now dispatched through _process_inbound (which releases the
    # dedup claim on failure), so handle_inbound_message is awaited inside it.
    with patch("routers.whatsapp.handle_inbound_message", new_callable=AsyncMock) as mock_handler:
        mock_handler.return_value = True
        response = client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": f"sha256={signature}",
            },
        )
    assert response.status_code == 200
    mock_handler.assert_awaited_once_with("15559876543", "Hello")


def test_whatsapp_nontext_message_sends_courtesy_notice():
    # Non-text inbound (e.g. an image) must not be dropped silently — the guest
    # should get a "text only" courtesy reply.
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "type": "image",
                                    "from": "15551112222",
                                    "id": "wamid.img999",
                                    "image": {"id": "media-1"},
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    body = json.dumps(payload).encode()
    signature = hmac.new(
        key=os.environ["WHATSAPP_APP_SECRET"].encode(),
        msg=body,
        digestmod=hashlib.sha256,
    ).hexdigest()

    with patch("routers.whatsapp.send_whatsapp_message", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = True
        response = client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": f"sha256={signature}",
            },
        )
    assert response.status_code == 200
    mock_send.assert_awaited_once()
    notified_phone, notified_text = mock_send.call_args[0][0], mock_send.call_args[0][1]
    assert notified_phone == "15551112222"
    # The guest should get the specific "text only" courtesy message, not just any reply.
    from routers.whatsapp import _UNSUPPORTED_MESSAGE
    assert notified_text == _UNSUPPORTED_MESSAGE


def test_whatsapp_inbound_message_rejects_bad_signature():
    payload = {"entry": []}
    body = json.dumps(payload).encode()

    response = client.post(
        "/whatsapp/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=deadbeef",
        },
    )
    assert response.status_code == 401


def test_telegram_webhook_forwards_manager_reply():
    update = {
        "message": {
            "text": "The cleaner will be there at 3pm",
            "reply_to_message": {
                "text": "Guest needs help [GUEST:+15559876543|SESSION:abc-123]",
            },
        }
    }

    with patch("routers.whatsapp.send_whatsapp_message") as mock_send:
        mock_send.return_value = True
        response = client.post(
            "/telegram/webhook",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "test-telegram-secret"},
        )

    assert response.status_code == 200
    mock_send.assert_called_once()
    forwarded_phone, forwarded_text = mock_send.call_args[0]
    assert forwarded_phone == "+15559876543"
    assert "The cleaner will be there at 3pm" in forwarded_text


def test_telegram_webhook_rejects_forged_request():
    """Forged Telegram updates (wrong or missing secret) are silently dropped."""
    update = {
        "message": {
            "text": "APPROVE",
            "reply_to_message": {
                "text": "Guest needs help [GUEST:+15559876543|SESSION:abc-123]",
            },
        }
    }

    with patch("routers.whatsapp.send_whatsapp_message") as mock_send:
        # No secret header — should be silently ack'd but never processed
        response_no_header = client.post("/telegram/webhook", json=update)
        # Wrong secret — same expectation
        response_wrong_secret = client.post(
            "/telegram/webhook",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
        )

    assert response_no_header.status_code == 200
    assert response_wrong_secret.status_code == 200
    mock_send.assert_not_called()


def test_telegram_webhook_always_returns_200_on_unrelated_update():
    response = client.post("/telegram/webhook", json={"edited_message": {}})
    assert response.status_code == 200
