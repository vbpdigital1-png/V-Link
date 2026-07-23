"""
bot/flow_engine.py

Central session state machine for the Vanguard OS WhatsApp bot.

Single public entry point:
    await handle_inbound_message(phone, text)

On every inbound message:
  1. Look up or create a bot_sessions row for this guest_phone.
     A session is "expired" when last_active_at > 24 h ago — treat as new.
  2. Update last_active_at.
  3. Log the inbound message to guest_conversations.
  4. Route to the correct handler based on current_step.
  5. Log every outbound message to guest_conversations.

All calls to verify_guest, notify_manager, and find_vendor are DIRECT Python
function calls — no HTTP hops. This is intentional and critical.
"""

import html
import re
import uuid
from datetime import datetime, timezone, timedelta

from database import get_supabase_client

# Direct function imports — no HTTP hops (see spec §7 Security)
from routers.guests import verify_guest_by_phone, verify_guest_by_info, find_manager_by_name
from routers.notifications import notify_manager_telegram, lookup_manager_chat_id
from routers.vendors import find_vendor_for_property, find_vendor_via_google_places

from bot.structured_replies import (
    get_wifi_info,
    get_checkin_info,
    get_booking_details,
    MAIN_MENU,
)
from bot import claude_handler

# Outbound send is imported lazily inside handlers to avoid circular imports
# (whatsapp.py imports flow_engine, so we can't import whatsapp at module level)


def _esc(v) -> str:
    """Escape a guest/DB-supplied value for safe embedding in a Telegram HTML message."""
    return html.escape(str(v)) if v is not None else ""


SESSION_TTL_HOURS = 24
CONVERSE_HISTORY_LIMIT = 10  # last N messages fed to Sonnet as context


# ===========================================================================
# Public entry point
# ===========================================================================

async def handle_inbound_message(phone: str, text: str) -> bool:
    """
    Process one inbound WhatsApp message for a guest.
    Called from routers/whatsapp.py as a BackgroundTask.
    Never raises — all errors are caught and logged internally.

    Returns True on success, False if processing raised. The caller uses this to
    release the message-dedup claim on failure so Meta's retry is re-processed.
    """
    try:
        await _handle(phone, text.strip())
        return True
    except Exception as exc:
        print(f"[flow_engine] Unhandled error for phone (masked): {type(exc).__name__}: {exc}")
        return False


# ===========================================================================
# Internal orchestrator
# ===========================================================================

STOP_KEYWORDS = {"stop", "unsubscribe", "opt out", "optout", "cancel"}
RESUME_KEYWORDS = {"start", "unstop", "subscribe"}


async def _handle(phone: str, text: str) -> None:
    supabase = get_supabase_client()
    session = await _get_or_create_session(supabase, phone)

    # Always refresh last_active_at
    supabase.table("bot_sessions").update(
        {"last_active_at": datetime.now(timezone.utc).isoformat()}
    ).eq("id", session["id"]).execute()

    normalized_text = text.strip().lower()

    if normalized_text in STOP_KEYWORDS:
        from routers.whatsapp import send_whatsapp_message
        supabase.table("bot_sessions").update(
            {"opted_out": True}
        ).eq("id", session["id"]).execute()
        await send_whatsapp_message(
            phone,
            "You've been unsubscribed and won't receive further messages from this assistant. "
            "Reply START at any time to resume.",
        )
        return

    if session.get("opted_out"):
        if normalized_text in RESUME_KEYWORDS:
            supabase.table("bot_sessions").update(
                {"opted_out": False}
            ).eq("id", session["id"]).execute()
        else:
            # Honor the opt-out — do not re-engage until the guest explicitly resumes.
            return

    # Log inbound
    _log_conversation(
        supabase=supabase,
        session=session,
        direction="inbound",
        event_type=_inbound_event_type(session["current_step"]),
        raw_message=text,
        message_summary=text[:200],
        ai_handled=False,
    )

    step = session["current_step"]

    if step == "start":
        await _handle_start(supabase, session, phone, text)
    elif step == "main_menu":
        await _handle_main_menu(supabase, session, phone, text)
    elif step == "report_problem_awaiting_detail":
        await _handle_report_problem(supabase, session, phone, text)
    elif step in ("speak_to_manager", "other_freeform"):
        await _handle_converse(supabase, session, phone, text, step)
    elif step == "unverified_ask_property":
        await _handle_unverified_ask_property(supabase, session, phone, text)
    elif step == "unverified_ask_name":
        await _handle_unverified_ask_name(supabase, session, phone, text)
    elif step == "unverified_ask_booking_phone":
        await _handle_unverified_ask_booking_phone(supabase, session, phone, text)
    elif step == "unverified_ask_manager_name":
        await _handle_unverified_ask_manager_name(supabase, session, phone, text)
    elif step == "unverified_awaiting_approval":
        await _handle_unverified_awaiting_approval(supabase, session, phone, text)
    elif step == "unverified_end":
        # Guest re-messaged after failing verification — try again fresh
        await _reset_and_restart(supabase, session, phone, text)
    else:
        # Unknown step — reset to start
        await _reset_and_restart(supabase, session, phone, text)


# ===========================================================================
# Step handlers
# ===========================================================================

async def _handle_start(supabase, session: dict, phone: str, text: str) -> None:
    """Brand-new session: run guest verification."""
    from routers.whatsapp import send_whatsapp_message

    if session.get("_expired_reset"):
        await send_whatsapp_message(
            phone,
            "Looks like it's been a while since we last spoke — let's get you verified again. 🙂",
        )

    result = await verify_guest_by_phone(phone)

    if result.get("verified"):
        # Populate session context
        ctx = {
            "guest_name": result.get("guest_name"),
            "property_name": result.get("property_name"),
            "property_address": result.get("property_address"),
            "wifi_name": result.get("wifi_name"),
            "wifi_password": result.get("wifi_password"),
            "check_in_instructions": result.get("check_in_instructions"),
            "check_in_date": result.get("check_in_date"),
            "check_out_date": result.get("check_out_date"),
            "num_guests": result.get("num_guests"),
            "special_requests": result.get("special_requests"),
            "status": result.get("status"),
            "manager_id": result.get("manager_id"),
            "reservation_id": result.get("reservation_id"),
            "property_id": result.get("property_id"),
            "telegram_chat_id": result.get("telegram_chat_id"),
        }

        supabase.table("bot_sessions").update({
            "is_verified": True,
            "current_step": "main_menu",
            "context": ctx,
            "manager_id": result.get("manager_id"),
            "reservation_id": result.get("reservation_id"),
            "property_id": result.get("property_id"),
        }).eq("id", session["id"]).execute()

        guest_name = result.get("guest_name", "there")
        property_name = result.get("property_name", "your property")

        greeting = (
            f"👋 Welcome, {guest_name}!\n\n"
            f"I'm your virtual assistant for *{property_name}*. "
            f"I'm here to help make your stay as comfortable as possible.\n\n"
            f"{MAIN_MENU}"
        )

        await send_whatsapp_message(phone, greeting)

        _log_conversation(
            supabase=supabase,
            session={**session, "context": ctx, "manager_id": result.get("manager_id"),
                     "reservation_id": result.get("reservation_id"),
                     "property_id": result.get("property_id")},
            direction="outbound",
            event_type="verification",
            raw_message=greeting,
            message_summary="Verification success — sent greeting + menu",
            ai_handled=False,
        )

    else:
        # Primary verification failed — begin info-collection flow
        supabase.table("bot_sessions").update({
            "current_step": "unverified_ask_property",
        }).eq("id", session["id"]).execute()

        reply = (
            "Hi there! 👋\n\n"
            "I couldn't find an active booking linked to your number automatically.\n\n"
            "No worries — let me try to look you up manually.\n\n"
            "🏠 *What property are you staying at?* (e.g. 'Sea Breeze Apartment')"
        )
        await send_whatsapp_message(phone, reply)


async def _handle_unverified_ask_property(supabase, session: dict, phone: str, text: str) -> None:
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    ctx["collected_property"] = text[:200]
    supabase.table("bot_sessions").update({
        "context": ctx,
        "current_step": "unverified_ask_name",
    }).eq("id", session["id"]).execute()
    session["context"] = ctx

    reply = "👤 Got it. What is *your full name* as it appears on the booking?"
    await send_whatsapp_message(phone, reply)


async def _handle_unverified_ask_name(supabase, session: dict, phone: str, text: str) -> None:
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    ctx["collected_name"] = text[:200]
    supabase.table("bot_sessions").update({
        "context": ctx,
        "current_step": "unverified_ask_booking_phone",
    }).eq("id", session["id"]).execute()
    session["context"] = ctx

    reply = "📱 And what *phone number was used when making the booking*? (Include the country code, e.g. +27...)"
    await send_whatsapp_message(phone, reply)


async def _handle_unverified_ask_booking_phone(supabase, session: dict, phone: str, text: str) -> None:
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    ctx["collected_booking_phone"] = text[:50]
    supabase.table("bot_sessions").update({"context": ctx}).eq("id", session["id"]).execute()
    session["context"] = ctx

    property_input = ctx.get("collected_property", "")
    guest_name_input = ctx.get("collected_name", "")
    booking_phone = ctx.get("collected_booking_phone", "")

    result = await verify_guest_by_info(property_input, guest_name_input, booking_phone)

    if result.get("verified"):
        new_ctx = {
            **ctx,
            "guest_name": result.get("guest_name"),
            "property_name": result.get("property_name"),
            "wifi_name": result.get("wifi_name"),
            "wifi_password": result.get("wifi_password"),
            "check_in_instructions": result.get("check_in_instructions"),
            "check_in_date": result.get("check_in_date"),
            "check_out_date": result.get("check_out_date"),
            "num_guests": result.get("num_guests"),
            "special_requests": result.get("special_requests"),
            "status": result.get("status"),
            "manager_id": result.get("manager_id"),
            "reservation_id": result.get("reservation_id"),
            "property_id": result.get("property_id"),
            "telegram_chat_id": result.get("telegram_chat_id"),
        }

        supabase.table("bot_sessions").update({
            "is_verified": True,
            "current_step": "main_menu",
            "context": new_ctx,
            "manager_id": result.get("manager_id"),
            "reservation_id": result.get("reservation_id"),
            "property_id": result.get("property_id"),
        }).eq("id", session["id"]).execute()

        guest_name_display = result.get("guest_name", "there")
        property_name_display = result.get("property_name", "your property")

        greeting = (
            f"👋 Welcome, {guest_name_display}!\n\n"
            f"I'm your virtual assistant for *{property_name_display}*. "
            f"I'm here to help make your stay as comfortable as possible.\n\n"
            f"{MAIN_MENU}"
        )
        await send_whatsapp_message(phone, greeting)

    else:
        supabase.table("bot_sessions").update({
            "current_step": "unverified_ask_manager_name",
        }).eq("id", session["id"]).execute()

        reply = (
            "❓ I still couldn't match your booking. One more question — "
            "*who is your host or property manager?* (Their name or company name)"
        )
        await send_whatsapp_message(phone, reply)


async def _handle_unverified_ask_manager_name(supabase, session: dict, phone: str, text: str) -> None:
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    ctx["collected_manager_name"] = text[:200]

    manager_result = await find_manager_by_name(text)
    if manager_result.get("found"):
        chat_id = manager_result.get("telegram_chat_id")
    else:
        chat_id = _get_fallback_telegram_chat_id()

    if chat_id:
        message = (
            f"🔎 <b>Unverified Guest — Manual Access Request</b>\n\n"
            f"Guest details provided:\n"
            f"  Name: {_esc(ctx.get('collected_name', 'unknown'))}\n"
            f"  Property: {_esc(ctx.get('collected_property', 'unknown'))}\n"
            f"  Booking phone given: {_esc(ctx.get('collected_booking_phone', 'unknown'))}\n"
            f"  Messaging from: {_esc(phone)}\n\n"
            f"Could not be matched to any active reservation.\n\n"
            f"Reply <b>APPROVE</b> to this message to grant bot access.\n"
            f"Reply <b>DENY</b> to dismiss."
        )
        await notify_manager_telegram(
            chat_id=chat_id,
            message=message,
            guest_phone=phone,
            session_id=session["id"],
        )
        ctx["approving_chat_id"] = chat_id
        ctx["approval_requested_at"] = datetime.now(timezone.utc).isoformat()

    supabase.table("bot_sessions").update({
        "context": ctx,
        "current_step": "unverified_awaiting_approval",
    }).eq("id", session["id"]).execute()
    session["context"] = ctx

    reply = (
        "✅ I've notified the property manager to review your access request. "
        "Please hold on — they'll approve you directly from Telegram and you'll "
        "receive a message here once you're confirmed. 🙏"
    )
    await send_whatsapp_message(phone, reply)


APPROVAL_REMINDER_HOURS = 2


async def _handle_unverified_awaiting_approval(supabase, session: dict, phone: str, text: str) -> None:
    """
    Guest re-messaged while waiting on manager APPROVE/DENY. If it's been longer
    than APPROVAL_REMINDER_HOURS since the request (or last reminder), re-notify
    the manager so nobody is silently stranded on an unanswered request.
    """
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    requested_at = ctx.get("approval_requested_at")

    should_renotify = True
    if requested_at:
        try:
            req_dt = datetime.fromisoformat(requested_at.replace("Z", "+00:00"))
            should_renotify = (
                datetime.now(timezone.utc) - req_dt >= timedelta(hours=APPROVAL_REMINDER_HOURS)
            )
        except Exception:
            should_renotify = True  # unparseable timestamp — allow a reminder

    sent = False
    if should_renotify:
        chat_id = ctx.get("approving_chat_id") or _get_fallback_telegram_chat_id()
        if chat_id:
            reminder = (
                f"⏰ <b>Reminder — Guest still awaiting access approval</b>\n\n"
                f"  Name: {_esc(ctx.get('collected_name', 'unknown'))}\n"
                f"  Property: {_esc(ctx.get('collected_property', 'unknown'))}\n"
                f"  Messaging from: {_esc(phone)}\n\n"
                f"They've messaged again. Reply <b>APPROVE</b> to grant access "
                f"or <b>DENY</b> to dismiss."
            )
            sent = await notify_manager_telegram(
                chat_id=chat_id,
                message=reminder,
                guest_phone=phone,
                session_id=session["id"],
            )
            # Only reset the reminder timer when a reminder actually went out, so a
            # failed send is retried on the guest's next message instead of being
            # suppressed for another APPROVAL_REMINDER_HOURS window.
            if sent:
                ctx["approval_requested_at"] = datetime.now(timezone.utc).isoformat()
                supabase.table("bot_sessions").update(
                    {"context": ctx}
                ).eq("id", session["id"]).execute()
                session["context"] = ctx

    if sent:
        # Only claim we re-notified the manager when a reminder was truly delivered.
        reply = (
            "⏳ Thanks for your patience — I've just sent the property manager "
            "another reminder about your access request. They'll respond here as "
            "soon as they can. If it's urgent, please contact them directly."
        )
    else:
        reply = (
            "⏳ Your access request is still being reviewed by the property manager. "
            "We'll message you here as soon as they respond. "
            "If it's urgent, please contact them directly."
        )

    await send_whatsapp_message(phone, reply)


async def _handle_main_menu(supabase, session: dict, phone: str, text: str) -> None:
    """Parse the guest's menu selection and route accordingly."""
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    choice = _parse_menu_choice(text)

    if choice == "wifi":
        reply = get_wifi_info(ctx)
        await send_whatsapp_message(phone, reply)
        _log_conversation(
            supabase=supabase, session=session,
            direction="outbound", event_type="wifi_lookup",
            raw_message=reply, message_summary="Sent WiFi details",
            ai_handled=False,
        )
        # Stay at main_menu

    elif choice == "checkin":
        reply = get_checkin_info(ctx)
        await send_whatsapp_message(phone, reply)
        _log_conversation(
            supabase=supabase, session=session,
            direction="outbound", event_type="menu_selection",
            raw_message=reply, message_summary="Sent check-in instructions",
            ai_handled=False,
        )

    elif choice == "booking":
        reply = await get_booking_details(ctx)
        await send_whatsapp_message(phone, reply)
        _log_conversation(
            supabase=supabase, session=session,
            direction="outbound", event_type="menu_selection",
            raw_message=reply, message_summary="Sent booking details",
            ai_handled=False,
        )

    elif choice == "report_problem":
        supabase.table("bot_sessions").update(
            {"current_step": "report_problem_awaiting_detail"}
        ).eq("id", session["id"]).execute()

        reply = (
            "I'm sorry to hear there's an issue. 🛠️\n\n"
            "Please describe the problem in as much detail as you can "
            "(e.g. location in the property, when it started, any error messages) "
            "and I'll get the right help to you."
        )
        await send_whatsapp_message(phone, reply)
        _log_conversation(
            supabase=supabase, session=session,
            direction="outbound", event_type="menu_selection",
            raw_message=reply, message_summary="Prompted for problem description",
            ai_handled=False,
        )

    elif choice == "speak_manager":
        supabase.table("bot_sessions").update(
            {"current_step": "speak_to_manager"}
        ).eq("id", session["id"]).execute()

        result = await claude_handler.converse(
            recent_messages=[],
            session_context=ctx,
            step="speak_to_manager",
            current_user_message=text,
        )
        await send_whatsapp_message(phone, result["reply"])
        _log_conversation(
            supabase=supabase, session=session,
            direction="outbound", event_type="ai_response",
            raw_message=result["reply"],
            message_summary="Speak to Manager — AI opener",
            ai_handled=True,
        )

        if result["should_escalate"]:
            await _escalate_to_manager(supabase, session, phone, text, "speak_to_manager")
        elif result["resolved"]:
            # AI self-resolved on the opener — return to main menu
            supabase.table("bot_sessions").update(
                {"current_step": "main_menu"}
            ).eq("id", session["id"]).execute()
        # else: stay in speak_to_manager for follow-up turns

    else:
        # Catch-all / unmatched — route to freeform AI
        supabase.table("bot_sessions").update(
            {"current_step": "other_freeform"}
        ).eq("id", session["id"]).execute()

        history = _get_history_for_converse(supabase, phone, text)
        result = await claude_handler.converse(
            recent_messages=history,
            session_context=ctx,
            step="other_freeform",
            current_user_message=text,
        )
        await send_whatsapp_message(phone, result["reply"])
        _log_conversation(
            supabase=supabase, session=session,
            direction="outbound", event_type="ai_response",
            raw_message=result["reply"],
            message_summary="Freeform AI response",
            ai_handled=True,
        )

        if result["should_escalate"]:
            await _escalate_to_manager(supabase, session, phone, text, "other_freeform")
        elif result["resolved"]:
            supabase.table("bot_sessions").update(
                {"current_step": "main_menu"}
            ).eq("id", session["id"]).execute()


async def _handle_report_problem(supabase, session: dict, phone: str, text: str) -> None:
    """Classify urgency, find vendor if urgent, notify manager."""
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    property_id = ctx.get("property_id") or session.get("property_id")

    classification = await claude_handler.classify_urgency(issue_text=text, context=ctx)
    is_urgent = classification["urgent"]
    category = classification["category"]
    summary = classification["summary"]

    chat_id = ctx.get("telegram_chat_id")
    manager_id = ctx.get("manager_id") or session.get("manager_id")

    if not chat_id and manager_id:
        chat_id = await lookup_manager_chat_id(manager_id)

    if is_urgent:
        # Try to find a relevant vendor via Google Places (primary)
        # Falls back to local vendor DB if Google key not configured or search fails
        vendor = {}
        property_address = ctx.get("property_address", "")

        if property_address:
            vendor = await find_vendor_via_google_places(
                property_address=property_address,
                category=category,
            )

        if not vendor.get("found") and property_id:
            # Fallback: local vendor DB
            vendor = await find_vendor_for_property(
                property_id=str(property_id),
                issue_type=category,
            )

        # Notify manager — urgent
        if chat_id:
            vendor_block = ""
            if vendor.get("found"):
                vendor_block = (
                    f"\n\n🔧 <b>Suggested vendor (Google Places):</b>\n"
                    f"  Name: {vendor['vendor_name']}\n"
                    f"  Phone: {vendor.get('phone', 'not listed')}\n"
                    f"  Type: {vendor.get('service_type', category)}"
                )
                if vendor.get("address"):
                    vendor_block += f"\n  Address: {vendor['address']}"
                if vendor.get("rating"):
                    vendor_block += (
                        f"\n  Rating: ⭐ {vendor['rating']}/5"
                        f" ({vendor.get('review_count', '?')} reviews)"
                    )
            else:
                vendor_block = "\n\n⚠️ No vendor found — manual dispatch required."

            await notify_manager_telegram(
                chat_id=chat_id,
                message=(
                    f"🚨 <b>URGENT Problem Report</b>\n\n"
                    f"👤 Guest: {_esc(ctx.get('guest_name', 'Unknown'))}\n"
                    f"🏠 Property: {_esc(ctx.get('property_name', 'Unknown'))}\n"
                    f"📅 Check-in: {_esc(ctx.get('check_in_date', 'N/A'))} → Check-out: {_esc(ctx.get('check_out_date', 'N/A'))}\n\n"
                    f"📂 Category: {_esc(category)}\n"
                    f"📝 Summary: {_esc(summary)}\n\n"
                    f"💬 Guest message:\n{_esc(text[:500])}"
                    f"{vendor_block}"
                ),
                guest_phone=phone,
                session_id=session["id"],
                extra_context={"property": ctx.get("property_name", "unknown")},
            )

        reply = (
            "🚨 I've flagged this as urgent and notified the property manager immediately.\n\n"
            "They'll be in contact with you as soon as possible to resolve this.\n\n"
            "If this is a safety emergency, please call local emergency services (112/999/911)."
        )

    else:
        # Non-urgent — log and notify manager
        if chat_id:
            await notify_manager_telegram(
                chat_id=chat_id,
                message=(
                    f"📋 <b>Problem Report (non-urgent)</b>\n\n"
                    f"👤 Guest: {_esc(ctx.get('guest_name', 'Unknown'))}\n"
                    f"🏠 Property: {_esc(ctx.get('property_name', 'Unknown'))}\n"
                    f"📅 Check-in: {_esc(ctx.get('check_in_date', 'N/A'))} → Check-out: {_esc(ctx.get('check_out_date', 'N/A'))}\n\n"
                    f"📂 Category: {_esc(category)}\n"
                    f"📝 Summary: {_esc(summary)}\n\n"
                    f"💬 Guest message:\n{_esc(text[:500])}"
                ),
                guest_phone=phone,
                session_id=session["id"],
                extra_context={"property": ctx.get("property_name", "unknown")},
            )

        reply = (
            "✅ Thanks for letting us know. The property manager has been notified and "
            "will follow up with you shortly.\n\n"
            "Is there anything else I can help you with?"
        )

    await send_whatsapp_message(phone, reply)

    _log_conversation(
        supabase=supabase, session=session,
        direction="outbound",
        event_type="problem_report",
        raw_message=reply,
        message_summary=f"Problem classified: {'urgent' if is_urgent else 'non-urgent'} — {summary}",
        ai_handled=True,
    )

    # Return to main menu
    supabase.table("bot_sessions").update(
        {"current_step": "main_menu"}
    ).eq("id", session["id"]).execute()


async def _handle_converse(
    supabase, session: dict, phone: str, text: str, step: str
) -> None:
    """Multi-turn conversational AI handler (Sonnet)."""
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    # The current inbound was already logged by _handle(), so it's the trailing
    # user turn in history; drop it here since converse() appends it again.
    history = _get_history_for_converse(supabase, phone, text)

    result = await claude_handler.converse(
        recent_messages=history,
        session_context=ctx,
        step=step,
        current_user_message=text,
    )

    await send_whatsapp_message(phone, result["reply"])
    _log_conversation(
        supabase=supabase, session=session,
        direction="outbound", event_type="ai_response",
        raw_message=result["reply"],
        message_summary=f"AI response ({'escalating' if result['should_escalate'] else 'continuing'})",
        ai_handled=True,
    )

    if result["should_escalate"]:
        await _escalate_to_manager(supabase, session, phone, text, step)
    elif result["resolved"]:
        supabase.table("bot_sessions").update(
            {"current_step": "main_menu"}
        ).eq("id", session["id"]).execute()


ESCALATION_COOLDOWN_MINUTES = 10


async def _escalate_to_manager(
    supabase, session: dict, phone: str, trigger_message: str, step: str
) -> None:
    """
    Fire Telegram alert FIRST, then tell guest. Per spec: Telegram before guest reply.

    A repeat escalation within ESCALATION_COOLDOWN_MINUTES of the last one
    for this guest skips the Telegram alert (so a manager isn't spammed by
    a guest repeatedly asking for a human about the same thing) but still
    replies to the guest as normal.
    """
    from routers.whatsapp import send_whatsapp_message

    ctx = session.get("context") or {}
    chat_id = ctx.get("telegram_chat_id")
    manager_id = ctx.get("manager_id") or session.get("manager_id")

    last_escalated_at = ctx.get("last_escalated_at")
    on_cooldown = False
    if last_escalated_at:
        try:
            last_dt = datetime.fromisoformat(last_escalated_at.replace("Z", "+00:00"))
            on_cooldown = datetime.now(timezone.utc) - last_dt < timedelta(minutes=ESCALATION_COOLDOWN_MINUTES)
        except Exception:
            pass

    if not chat_id and manager_id:
        chat_id = await lookup_manager_chat_id(manager_id)

    if chat_id and not on_cooldown:
        await notify_manager_telegram(
            chat_id=chat_id,
            message=(
                f"🙋 <b>Manager Escalation Request</b>\n"
                f"Guest needs a human. Last message:\n\n"
                f"<i>{_esc(trigger_message[:400])}</i>"
            ),
            guest_phone=phone,
            session_id=session["id"],
            extra_context={
                "property": ctx.get("property_name", "unknown"),
                "guest": ctx.get("guest_name", "unknown"),
                "step": step,
            },
        )
        ctx["last_escalated_at"] = datetime.now(timezone.utc).isoformat()

    escalation_note = (
        "I've notified the property manager and they'll be with you shortly. 🙏\n\n"
        "In the meantime, if there's anything else I can look up for you, "
        "reply with the menu number."
    )
    await send_whatsapp_message(phone, escalation_note)

    _log_conversation(
        supabase=supabase, session=session,
        direction="outbound", event_type="manager_escalation",
        raw_message=escalation_note,
        message_summary="Escalated to manager via Telegram; guest notified",
        ai_handled=False,
    )

    supabase.table("bot_sessions").update(
        {"current_step": "main_menu", "context": ctx}
    ).eq("id", session["id"]).execute()


async def _reset_and_restart(supabase, session: dict, phone: str, text: str) -> None:
    """Reset session to 'start' and re-run verification (expired or unknown step)."""
    supabase.table("bot_sessions").update({
        "current_step": "start",
        "is_verified": False,
        "context": {},
        "manager_id": None,
        "reservation_id": None,
        "property_id": None,
    }).eq("id", session["id"]).execute()

    await _handle_start(supabase, {**session, "current_step": "start", "context": {}}, phone, text)


# ===========================================================================
# Session management
# ===========================================================================

async def _get_or_create_session(supabase, phone: str) -> dict:
    """
    Return the active bot_sessions row for this phone, or create a new one.
    A session is considered expired if last_active_at > SESSION_TTL_HOURS ago.

    The returned dict carries a transient "_expired_reset" flag (not a real
    column) set to True when an existing, previously-verified session was
    just reset due to expiry — callers use this to tell the guest why
    they're being asked to verify again, instead of resetting silently.
    """
    try:
        res = (
            supabase.table("bot_sessions")
            .select("*")
            .eq("guest_phone", phone)
            .order("last_active_at", desc=True)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        print(f"[flow_engine] Error fetching session: {exc}")
        return await _create_session(supabase, phone)

    if not res.data:
        return await _create_session(supabase, phone)

    row = res.data[0]
    last_active = row.get("last_active_at")

    if last_active:
        try:
            last_dt = datetime.fromisoformat(last_active.replace("Z", "+00:00"))
            age = datetime.now(timezone.utc) - last_dt
            expired = age > timedelta(hours=SESSION_TTL_HOURS)
        except Exception as exc:
            # Malformed timestamp — treat as expired rather than trusting a
            # value we can't actually verify is within the 24h window.
            print(f"[flow_engine] Malformed last_active_at ({last_active!r}): {exc} — treating session as expired")
            expired = True

        if expired:
            was_verified = bool(row.get("is_verified"))
            new_session = await _create_session(supabase, phone)
            new_session["_expired_reset"] = was_verified
            return new_session

    return row


async def _create_session(supabase, phone: str) -> dict:
    """
    Create a fresh bot_sessions row and return it.

    Raises if the insert fails — callers must not proceed on a phantom
    in-memory session, since its id would never match a real row and every
    subsequent .eq("id", ...) update/lookup would silently no-op, losing
    all session state on the very next message.
    """
    new_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    payload = {
        "id": new_id,
        "guest_phone": phone,
        "current_step": "start",
        "is_verified": False,
        "context": {},
        "last_active_at": now,
        "created_at": now,
    }
    supabase.table("bot_sessions").insert(payload).execute()
    return payload


# ===========================================================================
# Conversation logging
# ===========================================================================

def _log_conversation(
    supabase,
    session: dict,
    direction: str,
    event_type: str,
    raw_message: str,
    message_summary: str,
    ai_handled: bool,
) -> None:
    """
    Append a row to the existing guest_conversations table.
    Never raises — logging failures must not break the conversation flow.

    manager_id, reservation_id, and property_id are NOT NULL on this table.
    Before a guest is verified, none of them are known yet, so logging is
    skipped rather than attempted-and-failed on every pre-verification
    message (this only affects the brief "start"/unverified window — once
    verified, every message is logged normally).
    """
    ctx = session.get("context") or {}
    manager_id = session.get("manager_id") or ctx.get("manager_id")
    reservation_id = session.get("reservation_id") or ctx.get("reservation_id")
    property_id = session.get("property_id") or ctx.get("property_id")

    if not (manager_id and reservation_id and property_id):
        print(f"[flow_engine] Skipping conversation log — guest not yet verified (event_type={event_type})")
        return

    try:
        supabase.table("guest_conversations").insert({
            "manager_id": manager_id,
            "reservation_id": reservation_id,
            "property_id": property_id,
            "guest_phone": session.get("guest_phone"),
            "event_type": event_type,
            "direction": direction,
            "message_summary": message_summary[:500],
            "raw_message": raw_message[:4000],
            "ai_handled": ai_handled,
        }).execute()
    except Exception as exc:
        print(f"[flow_engine] Conversation log failed ({type(exc).__name__}): {exc}")


def _get_recent_messages(supabase, phone: str) -> list[dict]:
    """
    Fetch the last N conversation rows for this guest phone and format them
    as a Claude-compatible message history list.
    """
    try:
        res = (
            supabase.table("guest_conversations")
            .select("direction, raw_message")
            .eq("guest_phone", phone)
            .order("created_at", desc=True)
            .limit(CONVERSE_HISTORY_LIMIT)
            .execute()
        )
        rows = list(reversed(res.data or []))
        return [
            {
                "role": "user" if r["direction"] == "inbound" else "assistant",
                "content": r["raw_message"] or "",
            }
            for r in rows
        ]
    except Exception as exc:
        print(f"[flow_engine] Could not fetch message history: {exc}")
        return []


def _get_history_for_converse(supabase, phone: str, current_text: str) -> list[dict]:
    """
    Like _get_recent_messages, but drops the trailing user turn when it is the
    current inbound message (which _handle() logs before routing here). converse()
    appends current_user_message itself, so leaving it in history would duplicate
    the guest's latest turn in the prompt.
    """
    history = _get_recent_messages(supabase, phone)
    if (
        history
        and history[-1]["role"] == "user"
        and history[-1]["content"].strip() == current_text.strip()
    ):
        return history[:-1]
    return history


# ===========================================================================
# Helpers
# ===========================================================================

# Numeric menu selections take priority and must be an exact/leading match so a
# digit embedded in free-form text ("I have 1 broken lamp") doesn't mis-route.
_MENU_NUMERIC = {
    "1": "wifi",
    "2": "checkin",
    "3": "booking",
    "4": "report_problem",
    "5": "speak_manager",
}

# Keyword fallbacks — matched on word boundaries (ordered by menu priority).
_MENU_KEYWORDS: list[tuple[str, set[str]]] = [
    ("wifi", {"wifi", "wi-fi", "wi fi", "password", "internet", "network"}),
    ("checkin", {"check-in", "checkin", "check in", "instructions", "access", "keys", "door"}),
    ("booking", {"booking", "reservation", "details", "my booking", "dates"}),
    ("report_problem", {"problem", "issue", "broken", "not working", "report", "maintenance", "help"}),
    ("speak_manager", {"manager", "speak", "human", "person", "talk", "contact", "call"}),
]


def _parse_menu_choice(text: str) -> str:
    """
    Map guest reply to one of the 5 menu options or 'other'.

    Numeric selections (exact "1"-"5", or a leading "1." / "2)" etc.) win first.
    Otherwise keywords are matched on word boundaries so a substring inside a larger
    word — or a stray digit inside a sentence — doesn't trigger a false positive.
    """
    t = text.strip().lower()

    # Exact numeric choice, or a leading number token like "1", "1.", "2)".
    if t in _MENU_NUMERIC:
        return _MENU_NUMERIC[t]
    leading = re.match(r"^\s*([1-5])\b", t)
    if leading:
        return _MENU_NUMERIC[leading.group(1)]

    for choice, keywords in _MENU_KEYWORDS:
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}\b", t):
                return choice
    return "other"


def _inbound_event_type(step: str) -> str:
    mapping = {
        "start": "verification",
        "main_menu": "menu_selection",
        "report_problem_awaiting_detail": "problem_report",
        "speak_to_manager": "ai_response",
        "other_freeform": "ai_response",
        "unverified_end": "verification",
        "unverified_ask_property": "verification",
        "unverified_ask_name": "verification",
        "unverified_ask_booking_phone": "verification",
        "unverified_ask_manager_name": "verification",
        "unverified_awaiting_approval": "verification",
    }
    return mapping.get(step, "menu_selection")


def _get_fallback_telegram_chat_id() -> str | None:
    """
    For unverified guests, we don't know which manager to alert.
    Returns a fallback chat ID from env if configured.
    """
    import os
    return os.getenv("TELEGRAM_FALLBACK_CHAT_ID")
