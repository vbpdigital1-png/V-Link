"""
tests/test_fixes.py

Unit tests for the previously-untested logic flagged in the code review:
  - flow_engine menu parsing (numeric priority + word-boundary keywords)
  - flow_engine converse-history de-duplication
  - claude_handler JSON parsing (tolerant of markdown fences)
  - telegram_relay property lookup (refuses ambiguous matches)
  - fail-closed webhook secret verification (production vs dev)

These exercise pure/near-pure logic with the Supabase client and Claude calls
mocked, so they run without network or real credentials.
"""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

# Env needed for module import side-effects (mirrors tests/test_basic.py).
os.environ.setdefault("API_KEY", "test-api-key")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-key")

from bot import claude_handler, flow_engine
from routers import telegram_relay


# ---------------------------------------------------------------------------
# flow_engine._parse_menu_choice
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("1", "wifi"),
    ("2", "checkin"),
    ("3", "booking"),
    ("4", "report_problem"),
    ("5", "speak_manager"),
    ("1.", "wifi"),
    ("5)", "speak_manager"),
    ("WiFi please", "wifi"),
    ("my booking details", "booking"),
    ("something is broken", "report_problem"),
    ("I want to speak to a human", "speak_manager"),
])
def test_parse_menu_choice_matches(text, expected):
    assert flow_engine._parse_menu_choice(text) == expected


def test_parse_menu_choice_ignores_embedded_digit():
    # Old substring logic matched "4" inside this sentence and mis-routed to
    # report_problem; the fixed parser must not treat an embedded digit as a choice.
    assert flow_engine._parse_menu_choice("there are 4 people staying here") == "other"


def test_parse_menu_choice_word_boundary():
    # "helpful" contains "help" but must not trigger the report_problem keyword.
    assert flow_engine._parse_menu_choice("you have been so helpful") == "other"


# ---------------------------------------------------------------------------
# flow_engine._get_history_for_converse
# ---------------------------------------------------------------------------

def test_history_for_converse_drops_current_trailing_turn():
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello!"},
        {"role": "user", "content": "the current message"},
    ]
    with patch("bot.flow_engine._get_recent_messages", return_value=history):
        out = flow_engine._get_history_for_converse(None, "+1", "the current message")
    assert out == history[:-1]


def test_history_for_converse_keeps_history_when_no_trailing_match():
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello!"},
    ]
    with patch("bot.flow_engine._get_recent_messages", return_value=history):
        out = flow_engine._get_history_for_converse(None, "+1", "a different message")
    assert out == history


# ---------------------------------------------------------------------------
# claude_handler._parse_json_response
# ---------------------------------------------------------------------------

def test_parse_json_bare():
    assert claude_handler._parse_json_response('{"urgent": true}') == {"urgent": True}


def test_parse_json_fenced():
    raw = '```json\n{"urgent": false, "category": "cleaning"}\n```'
    assert claude_handler._parse_json_response(raw) == {"urgent": False, "category": "cleaning"}


def test_parse_json_plain_fence():
    raw = '```\n{"resolved": true}\n```'
    assert claude_handler._parse_json_response(raw) == {"resolved": True}


def test_parse_json_embedded_object():
    raw = 'Sure! Here you go:\n{"should_escalate": true}\nHope that helps.'
    assert claude_handler._parse_json_response(raw) == {"should_escalate": True}


def test_parse_json_invalid_raises():
    # Documented to raise json.JSONDecodeError; assert specifically so an unrelated
    # exception from a future refactor doesn't silently pass this test.
    with pytest.raises(json.JSONDecodeError):
        claude_handler._parse_json_response("not json at all")


# ---------------------------------------------------------------------------
# telegram_relay._lookup_property_by_name
# ---------------------------------------------------------------------------

def _mock_supabase_returning(rows):
    """Build a Supabase client mock whose query chain resolves to rows."""
    result = MagicMock()
    result.data = rows
    supabase = MagicMock()
    supabase.table.return_value.select.return_value.ilike.return_value.eq.return_value.limit.return_value.execute.return_value = result
    return supabase


def test_lookup_property_single_match_returns_row():
    rows = [{
        "id": "p1", "property_name": "Sea Breeze",
        "wifi_name": "net", "wifi_password": "pw",
        "check_in_instructions": "door code 1234", "manager_id": "m1",
        "managers": {"telegram_chat_id": "chat-123"},
    }]
    with patch.object(telegram_relay, "get_supabase_client", return_value=_mock_supabase_returning(rows)):
        row = telegram_relay._lookup_property_by_name("Sea Breeze")
    assert row is not None
    assert row["id"] == "p1"
    assert row["telegram_chat_id"] == "chat-123"


def test_lookup_property_ambiguous_returns_none():
    rows = [
        {"id": "p1", "property_name": "Sea Breeze", "managers": {}},
        {"id": "p2", "property_name": "Sea Breeze 2", "managers": {}},
    ]
    with patch.object(telegram_relay, "get_supabase_client", return_value=_mock_supabase_returning(rows)):
        assert telegram_relay._lookup_property_by_name("Sea Breeze") is None


def test_escape_like_escapes_wildcards():
    # Backslash first, then the LIKE wildcards, so literal names aren't treated
    # as patterns by ILIKE.
    assert telegram_relay._escape_like("Beach_House") == "Beach\\_House"
    assert telegram_relay._escape_like("50% Off") == "50\\% Off"
    assert telegram_relay._escape_like("a\\b") == "a\\\\b"
    assert telegram_relay._escape_like("Plain Name") == "Plain Name"


def test_lookup_property_blank_name_returns_none():
    # No DB call should be needed for a blank name.
    with patch.object(telegram_relay, "get_supabase_client") as get_client:
        assert telegram_relay._lookup_property_by_name("   ") is None
        get_client.assert_not_called()


# ---------------------------------------------------------------------------
# telegram_relay._verify_telegram_secret — fail-closed in production
# ---------------------------------------------------------------------------

def _req(headers):
    r = MagicMock()
    r.headers = headers  # a real dict so .get() behaves normally
    return r


def test_telegram_secret_fail_closed_when_unset_in_production():
    with patch.object(telegram_relay, "TELEGRAM_WEBHOOK_SECRET", ""), \
         patch.object(telegram_relay, "is_dev_mode", return_value=False):
        assert telegram_relay._verify_telegram_secret(_req({})) is False


def test_telegram_secret_bypassed_in_dev_mode():
    with patch.object(telegram_relay, "TELEGRAM_WEBHOOK_SECRET", ""), \
         patch.object(telegram_relay, "is_dev_mode", return_value=True):
        assert telegram_relay._verify_telegram_secret(_req({})) is True


def test_telegram_secret_matches_valid_header():
    with patch.object(telegram_relay, "TELEGRAM_WEBHOOK_SECRET", "s3cret"):
        good = _req({"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
        bad = _req({"X-Telegram-Bot-Api-Secret-Token": "nope"})
        assert telegram_relay._verify_telegram_secret(good) is True
        assert telegram_relay._verify_telegram_secret(bad) is False
