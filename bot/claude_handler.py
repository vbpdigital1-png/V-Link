"""
bot/claude_handler.py

All Claude API calls live here. Two models, two responsibilities:

  classify_urgency()  — claude-haiku-4-5-20251001
      Cheap, fast single-turn classification for the Report a Problem flow.
      Returns urgency flag + category + summary. No conversation history needed.

  converse()          — claude-sonnet-4-6
      Multi-turn conversational handler for Speak to Manager and Other flows.
      Receives the last-N messages from guest_conversations as context.
      Returns reply text + escalation flag + resolved flag.

Security: ANTHROPIC_API_KEY is read from env and NEVER logged.
"""

import json
import os
from anthropic import AsyncAnthropic

# Initialise client once at module load — key read from env, not stored in logs
_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

# Model strings — pinned to real, current Anthropic model IDs.
# Both are overridable via env so the models can be rolled forward without a code
# change (and so tests can pin a cheap model).
_HAIKU_MODEL = os.getenv("CLAUDE_HAIKU_MODEL", "claude-haiku-4-5-20251001")
_SONNET_MODEL = os.getenv("CLAUDE_SONNET_MODEL", "claude-sonnet-4-5")

# How many prior conversation turns to send as context for Sonnet
_CONVERSE_HISTORY_LIMIT = 10


def _parse_json_response(raw: str) -> dict:
    """
    Parse a JSON object from a model response, tolerating markdown code fences.

    The prompts instruct the model to reply with bare JSON, but models often
    still wrap the payload in ```json ... ``` fences. Strip a leading/trailing
    fence before parsing so a well-formed-but-fenced response isn't discarded.
    Raises json.JSONDecodeError (or ValueError) if no JSON object can be found.
    """
    text = raw.strip()
    if text.startswith("```"):
        # Drop the opening fence line (``` or ```json) and any closing fence.
        text = text.split("\n", 1)[1] if "\n" in text else ""
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
        text = text.strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Last resort: extract the outermost {...} span and parse that.
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(text[start:end + 1])
        raise


# ---------------------------------------------------------------------------
# Urgency classifier  (Haiku — cheap + fast)
# ---------------------------------------------------------------------------

_URGENCY_SYSTEM = """You are a property management triage assistant.
Classify the guest's reported problem as urgent or non-urgent.

URGENT: anything involving safety, water leaks, flooding, fire, gas, power
outage, broken locks/security, medical emergency, or any issue that makes
the property uninhabitable.

NON-URGENT: cosmetic issues, minor inconveniences, noise complaints,
missing amenity items, slow WiFi, cleaning requests, preference questions.

Reply with ONLY valid JSON — no markdown, no explanation:
{
  "urgent": true | false,
  "category": "<one of: plumbing|electrical|locksmith|hvac|safety|cleaning|general|maintenance>",
  "summary": "<15-word max plain-English summary of the issue>"
}"""


async def classify_urgency(issue_text: str, context: dict | None = None) -> dict:
    """
    Classify a guest's problem report as urgent or non-urgent.

    Args:
        issue_text: The guest's raw message describing the problem.
        context:    Optional session context dict. The property name is passed to
                    the model as light grounding; sensitive fields (WiFi password,
                    etc.) are never included.

    Returns:
        {"urgent": bool, "category": str, "summary": str}
        Falls back to {"urgent": True, "category": "general", "summary": issue_text[:80]}
        on any error — fail safe to urgent so a real problem isn't silently dropped.
    """
    # Ground the classifier with only non-sensitive context (property name).
    user_content = issue_text
    if context and context.get("property_name"):
        user_content = f"[Property: {context['property_name']}]\n{issue_text}"

    try:
        response = await _client.messages.create(
            model=_HAIKU_MODEL,
            max_tokens=128,
            system=_URGENCY_SYSTEM,
            messages=[
                {"role": "user", "content": user_content}
            ],
        )
        result = _parse_json_response(response.content[0].text)
        return {
            "urgent": bool(result.get("urgent", True)),
            "category": result.get("category", "general"),
            "summary": result.get("summary", issue_text[:80]),
        }
    except Exception as exc:
        print(f"[claude_handler] classify_urgency error ({type(exc).__name__}) — defaulting to urgent")
        return {
            "urgent": True,
            "category": "general",
            "summary": issue_text[:80],
        }


# ---------------------------------------------------------------------------
# Multi-turn conversational handler  (Sonnet — quality judgement calls)
# ---------------------------------------------------------------------------

def _build_sonnet_system(session_context: dict, step: str) -> str:
    property_name = session_context.get("property_name", "the property")
    guest_name = session_context.get("guest_name", "the guest")
    wifi_name = session_context.get("wifi_name", "")
    wifi_password = session_context.get("wifi_password", "")
    check_in_instructions = session_context.get("check_in_instructions", "")
    check_in_date = session_context.get("check_in_date", "")
    check_out_date = session_context.get("check_out_date", "")

    return f"""You are a friendly, professional virtual assistant for {property_name},
a short-term rental property. You are helping {guest_name} via WhatsApp.

== PROPERTY CONTEXT ==
Property: {property_name}
WiFi Network: {wifi_name}
WiFi Password: {wifi_password}
Check-in date: {check_in_date}
Check-out date: {check_out_date}
Check-in instructions: {check_in_instructions}

== YOUR ROLE ==
You are the first line of support. Try to resolve the guest's question yourself
using the property context above. You can help with:
- WiFi issues (give them the credentials directly)
- Check-in questions (refer to the instructions above)
- Local tips and recommendations
- Minor requests and information questions
- General hospitality questions

== ESCALATION RULES (STRICTLY FOLLOW) ==
Escalate to the human manager IMMEDIATELY if ANY of the following are true:
1. The guest is upset, frustrated, or using negative language repeatedly
2. There is a safety or maintenance issue (water, electricity, locks, fire, gas)
3. The guest explicitly asks for a human / the manager
4. Money, refunds, or payment disputes are involved
5. The issue is still unresolved after 2 of your attempts to help

When you decide to escalate, you MUST:
- Set "should_escalate" to true in your response
- Tell the guest warmly that you're connecting them with the manager
- Do NOT attempt another resolution after deciding to escalate

== RESPONSE FORMAT ==
Reply with ONLY valid JSON — no markdown fences, no extra text:
{{
  "reply": "<your WhatsApp message to the guest — keep it warm, concise, mobile-friendly>",
  "should_escalate": true | false,
  "resolved": true | false
}}

"resolved" means the guest's issue was fully addressed and no follow-up is needed.
"should_escalate" takes priority over "resolved" — if escalating, set resolved to false."""


async def converse(
    recent_messages: list[dict],
    session_context: dict,
    step: str,
    current_user_message: str,
) -> dict:
    """
    Multi-turn conversation using Claude Sonnet.

    Args:
        recent_messages:      Last N rows from guest_conversations for this guest.
                              Each is {"role": "user"|"assistant", "content": str}
        session_context:      Session context dict (property info, guest info).
        step:                 Current flow step ('speak_to_manager' | 'other_freeform').
        current_user_message: The guest's latest raw message.

    Returns:
        {"reply": str, "should_escalate": bool, "resolved": bool}
        Falls back to escalation on any error — never silently drops the guest.
    """
    system_prompt = _build_sonnet_system(session_context, step)

    # Build message history — recent context + current message
    messages = list(recent_messages)  # shallow copy
    messages.append({"role": "user", "content": current_user_message})

    # Guard: Claude requires alternating user/assistant turns
    messages = _sanitize_message_history(messages)

    try:
        response = await _client.messages.create(
            model=_SONNET_MODEL,
            max_tokens=512,
            system=system_prompt,
            messages=messages,
        )
        result = _parse_json_response(response.content[0].text)
        return {
            "reply": result.get("reply", "I'm looking into that for you."),
            "should_escalate": bool(result.get("should_escalate", False)),
            "resolved": bool(result.get("resolved", False)),
        }
    except Exception as exc:
        print(f"[claude_handler] converse error ({type(exc).__name__}) — escalating as safe fallback")
        return {
            "reply": (
                "I'm sorry, I'm having trouble processing your request right now. "
                "Let me connect you with the manager who can help you directly."
            ),
            "should_escalate": True,
            "resolved": False,
        }


def _sanitize_message_history(messages: list[dict]) -> list[dict]:
    """
    Ensure message history alternates user/assistant, starting with user.
    Merges consecutive same-role messages by joining with newline.
    Claude's API will reject non-alternating histories.
    """
    if not messages:
        return messages

    sanitized = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if sanitized and sanitized[-1]["role"] == role:
            sanitized[-1]["content"] += f"\n{content}"
        else:
            sanitized.append({"role": role, "content": content})

    # Must start with user turn
    if sanitized and sanitized[0]["role"] != "user":
        sanitized = sanitized[1:]

    return sanitized
