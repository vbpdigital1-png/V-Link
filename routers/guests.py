"""
routers/guests.py

Existing guest verification routes — MINIMALLY REFACTORED.

Changes from original:
  - Core verification logic extracted into `verify_guest_by_phone(phone)` so
    the WhatsApp bot can call it as a direct Python function (no HTTP hop).
  - The existing `/verify-guest` and `/booking-details` route signatures are
    100% unchanged — nothing external breaks.

DO NOT modify route signatures. Import `verify_guest_by_phone` from bot code.
"""

import re

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from database import get_supabase_client
from security import get_api_key

router = APIRouter(prefix="/guests", tags=["guests"], dependencies=[Depends(get_api_key)])


# ---------------------------------------------------------------------------
# Pydantic models (existing)
# ---------------------------------------------------------------------------

class VerifyGuestRequest(BaseModel):
    phone_number: str


class BookingDetailsRequest(BaseModel):
    phone_number: str


# ---------------------------------------------------------------------------
# Core logic — callable directly from bot code (no HTTP hop)
# ---------------------------------------------------------------------------

def _normalise_phone(phone: str) -> str:
    """Normalise a phone number to E.164 format with leading +."""
    phone = re.sub(r"[\s\-()]", "", phone.strip())
    if not phone.startswith("+"):
        phone = "+" + phone
    return phone


async def verify_guest_by_phone(phone: str) -> dict:
    """
    Look up an active reservation by guest phone number.

    Returns a dict with keys:
        verified        bool
        guest_name      str | None
        property_name   str | None
        wifi_name       str | None
        wifi_password   str | None
        check_in_instructions str | None
        check_in_date   str | None
        check_out_date  str | None
        num_guests      int | None
        special_requests str | None
        status          str | None
        manager_id      str | None
        reservation_id  str | None
        property_id     str | None
        telegram_chat_id str | None
    """
    supabase = get_supabase_client()

    phone = _normalise_phone(phone)

    try:
        res = (
            supabase.table("reservations")
            .select(
                "id, guest_name, phone_number, check_in_date, check_out_date, "
                "status, num_guests, special_requests, manager_id, property_id, "
                "properties(property_name, address, wifi_name, wifi_password, check_in_instructions), "
                "managers(telegram_chat_id)"
            )
            .eq("phone_number", phone)
            .eq("is_anonymised", False)
            .in_("status", ["confirmed", "checked_in"])
            .order("check_in_date", desc=True)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        # Log error without exposing internals; treat as unverified
        print(f"[guests] DB error during verification (phone masked): {exc}")
        return {"verified": False}

    if not res.data:
        return {"verified": False}

    row = res.data[0]
    prop = row.get("properties") or {}
    mgr = row.get("managers") or {}

    return {
        "verified": True,
        "guest_name": row.get("guest_name"),
        "property_name": prop.get("property_name"),
        "property_address": prop.get("address"),
        "wifi_name": prop.get("wifi_name"),
        "wifi_password": prop.get("wifi_password"),
        "check_in_instructions": prop.get("check_in_instructions"),
        "check_in_date": str(row.get("check_in_date", "")),
        "check_out_date": str(row.get("check_out_date", "")),
        "num_guests": row.get("num_guests"),
        "special_requests": row.get("special_requests"),
        "status": row.get("status"),
        "manager_id": str(row["manager_id"]) if row.get("manager_id") else None,
        "reservation_id": str(row["id"]),
        "property_id": str(row["property_id"]) if row.get("property_id") else None,
        "telegram_chat_id": mgr.get("telegram_chat_id"),
    }


async def verify_guest_by_info(
    property_input: str, guest_name: str, booking_phone: str | None
) -> dict:
    """
    Secondary verification by property name + guest name + optional booking phone.

    When booking_phone is supplied it is normalised and required to match the
    reservation's phone_number, so property + name alone can't cross-match two
    guests with similar names at the same property.
    Returns the same dict shape as verify_guest_by_phone.
    """
    supabase = get_supabase_client()
    try:
        query = (
            supabase.table("reservations")
            .select(
                "id, guest_name, phone_number, check_in_date, check_out_date, "
                "status, num_guests, special_requests, manager_id, property_id, "
                "properties!inner(property_name, wifi_name, wifi_password, check_in_instructions), "
                "managers(telegram_chat_id)"
            )
            .eq("is_anonymised", False)
            .in_("status", ["confirmed", "checked_in"])
            .ilike("guest_name", f"%{guest_name}%")
            .filter("properties.property_name", "ilike", f"%{property_input}%")
        )
        # Tighten identity proof: require the booking phone to match when given.
        if booking_phone:
            query = query.eq("phone_number", _normalise_phone(booking_phone))
        res = (
            query.order("check_in_date", desc=True)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        print(f"[guests] DB error during secondary verification: {exc}")
        return {"verified": False}

    if not res.data:
        return {"verified": False}

    row = res.data[0]
    prop = row.get("properties") or {}
    mgr = row.get("managers") or {}

    return {
        "verified": True,
        "guest_name": row.get("guest_name"),
        "property_name": prop.get("property_name"),
        "wifi_name": prop.get("wifi_name"),
        "wifi_password": prop.get("wifi_password"),
        "check_in_instructions": prop.get("check_in_instructions"),
        "check_in_date": str(row.get("check_in_date", "")),
        "check_out_date": str(row.get("check_out_date", "")),
        "num_guests": row.get("num_guests"),
        "special_requests": row.get("special_requests"),
        "status": row.get("status"),
        "manager_id": str(row["manager_id"]) if row.get("manager_id") else None,
        "reservation_id": str(row["id"]),
        "property_id": str(row["property_id"]) if row.get("property_id") else None,
        "telegram_chat_id": mgr.get("telegram_chat_id"),
    }


async def find_manager_by_name(name_input: str) -> dict:
    """
    Look up a manager by company name (case-insensitive partial match).
    Returns {"found": True, ...} or {"found": False}.
    """
    supabase = get_supabase_client()
    try:
        res = (
            supabase.table("managers")
            .select("id, company_name, telegram_chat_id")
            .ilike("company_name", f"%{name_input}%")
            .eq("is_active", True)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        print(f"[guests] DB error during manager lookup: {exc}")
        return {"found": False}

    if not res.data:
        return {"found": False}

    row = res.data[0]
    chat_id = row.get("telegram_chat_id")
    if not chat_id or chat_id == "PLACEHOLDER_TELEGRAM_CHAT_ID":
        return {"found": False}

    return {
        "found": True,
        "manager_id": str(row["id"]),
        "telegram_chat_id": chat_id,
        "company_name": row.get("company_name", ""),
    }


async def get_booking_details_by_phone(phone: str) -> dict:
    """
    Fetch full booking details for a phone number.
    Reused by structured_replies.py for the 'My Booking Details' menu option.
    """
    return await verify_guest_by_phone(phone)


async def get_booking_details_by_reservation_id(reservation_id: str) -> dict:
    """
    Fetch booking details by reservation_id directly.
    Returns a flat dict or {} on any error.
    """
    supabase = get_supabase_client()
    try:
        res = (
            supabase.table("reservations")
            .select(
                "guest_name, check_in_date, check_out_date, num_guests, status, "
                "properties(property_name, address)"
            )
            .eq("id", reservation_id)
            .eq("is_anonymised", False)
            .single()
            .execute()
        )
        if not res.data:
            return {}
        row = res.data
        prop = row.get("properties") or {}
        return {
            "guest_name": row.get("guest_name"),
            "check_in_date": str(row.get("check_in_date", "")),
            "check_out_date": str(row.get("check_out_date", "")),
            "num_guests": row.get("num_guests"),
            "status": row.get("status"),
            "property_name": prop.get("property_name"),
            "property_address": prop.get("address"),
        }
    except Exception as exc:
        print(f"[guests] get_booking_details_by_reservation_id error: {exc}")
        return {}


# ---------------------------------------------------------------------------
# Existing HTTP routes — signatures unchanged
# ---------------------------------------------------------------------------

@router.post("/verify-guest")
async def verify_guest(request: VerifyGuestRequest):
    """Existing route — unchanged signature."""
    result = await verify_guest_by_phone(request.phone_number)
    if not result.get("verified"):
        raise HTTPException(status_code=404, detail="Guest not found or booking not active")
    return result


@router.post("/booking-details")
async def booking_details(request: BookingDetailsRequest):
    """Existing route — unchanged signature."""
    result = await get_booking_details_by_phone(request.phone_number)
    if not result.get("verified"):
        raise HTTPException(status_code=404, detail="No active booking found for this number")
    return result


@router.get("/booking-details")
async def booking_details_by_id(reservation_id: str = Query(...)):
    """Fetch booking details by reservation_id (GET, query param)."""
    result = await get_booking_details_by_reservation_id(reservation_id)
    if not result:
        raise HTTPException(status_code=404, detail="Reservation not found or anonymised")
    return result
