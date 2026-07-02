"""
bot/structured_replies.py

Pure database reads — no AI involved. Mirrors the Botpress "Standard Nodes"
for WiFi, Check-in Info, and My Booking Details.

All three functions pull from session.context (populated at verification time)
so they are near-instant with no extra DB round-trip for WiFi and check-in.
Booking details re-fetches from Supabase to get the freshest reservation data.
"""

from database import get_supabase_client


# ---------------------------------------------------------------------------
# WiFi Info
# ---------------------------------------------------------------------------

def get_wifi_info(session_context: dict) -> str:
    wifi_name = session_context.get("wifi_name") or "Not available"
    wifi_password = session_context.get("wifi_password") or "Not available"

    return (
        f"Your WiFi details:\n"
        f"📶 Network: {wifi_name}\n"
        f"🔑 Password: {wifi_password}"
    )


# ---------------------------------------------------------------------------
# Check-in Info
# ---------------------------------------------------------------------------

def get_checkin_info(session_context: dict) -> str:
    property_name = session_context.get("property_name", "your property")
    property_address = session_context.get("property_address")
    check_in_date = session_context.get("check_in_date")
    check_out_date = session_context.get("check_out_date")
    instructions = session_context.get("check_in_instructions")

    lines = [f"🏠 *Check-in Information — {property_name}*\n"]

    if property_address:
        lines.append(f"📍 Address: {property_address}")

    if check_in_date:
        lines.append(f"📅 Check-in: {check_in_date}")
    if check_out_date:
        lines.append(f"📅 Check-out: {check_out_date}")

    lines.append("")  # blank line before instructions

    if instructions:
        lines.append(f"📋 *Instructions:*\n{instructions}")
    else:
        lines.append(
            "ℹ️ Check-in instructions haven't been added yet.\n"
            "Please reply *5* to speak with the manager directly."
        )

    lines.append("\nNeed help? Reply *5* to speak with the manager.")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Booking Details
# ---------------------------------------------------------------------------

async def get_booking_details(session_context: dict) -> str:
    reservation_id = session_context.get("reservation_id")

    if not reservation_id:
        return (
            "⚠️ We couldn't find your booking details right now.\n"
            "Please reply *5* to speak with the manager."
        )

    supabase = get_supabase_client()

    try:
        res = (
            supabase.table("reservations")
            .select(
                "guest_name, check_in_date, check_out_date, "
                "num_guests, special_requests, status, "
                "properties(address)"
            )
            .eq("id", reservation_id)
            .single()
            .execute()
        )
        row = res.data if res.data else {}
    except Exception as exc:
        print(f"[structured_replies] DB error fetching booking details: {exc}")
        row = {}

    prop = row.get("properties") or {}

    guest_name      = row.get("guest_name")      or session_context.get("guest_name", "Guest")
    check_in        = row.get("check_in_date")   or session_context.get("check_in_date", "N/A")
    check_out       = row.get("check_out_date")  or session_context.get("check_out_date", "N/A")
    num_guests      = row.get("num_guests")      or session_context.get("num_guests", "N/A")
    status          = row.get("status")          or session_context.get("status", "confirmed")
    property_name   = session_context.get("property_name", "your property")
    property_address = prop.get("address") or session_context.get("property_address", "Not available")

    return (
        f"Here are your booking details, {guest_name}! 🏠\n"
        f"📍 Property: {property_name}\n"
        f"📬 Address: {property_address}\n"
        f"📅 Check-in: {check_in}\n"
        f"📅 Check-out: {check_out}\n"
        f"👥 Guests: {num_guests}\n"
        f"✅ Status: {status.title() if status else 'Confirmed'}\n\n"
        f"Is there anything else I can help you with?"
    )


# ---------------------------------------------------------------------------
# Main Menu text — centralised so every path sends the identical menu
# ---------------------------------------------------------------------------

MAIN_MENU = (
    "What can I help you with today?\n\n"
    "1️⃣  WiFi Details\n"
    "2️⃣  Check-in Instructions\n"
    "3️⃣  My Booking Details\n"
    "4️⃣  Report a Problem\n"
    "5️⃣  Speak to Manager\n\n"
    "Reply with a number (1–5)."
)
