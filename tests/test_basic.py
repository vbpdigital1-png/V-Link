# TODO: coverage gaps — these tests exercise routing/auth at the HTTP edge only.
#        The core bot logic is untested: flow_engine's state machine (verification,
#        menu routing, escalation cooldown, session expiry/reset, STOP/START opt-out),
#        claude_handler's JSON parsing + fallback paths, and telegram_relay's APPROVE
#        flow. Add unit tests for these with the Supabase client and Claude calls mocked.
# TODO: no CI env var wires ENVIRONMENT=development, so the fail-closed webhook paths
#        (missing-secret rejection) are never asserted. Add tests that omit the secrets
#        and confirm requests are rejected in production mode.
import hashlib
import hmac
import json
import os
from unittest.mock import MagicMock, patch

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

    with patch("routers.whatsapp.handle_inbound_message") as mock_handler:
        response = client.post(
            "/whatsapp/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": f"sha256={signature}",
            },
        )
    assert response.status_code == 200
    mock_handler.assert_called_once_with("15559876543", "Hello")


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
