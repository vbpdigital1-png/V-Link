"""
routers/vendors.py

Existing vendor-lookup routes — MINIMALLY REFACTORED.

Changes from original:
  - Core vendor-lookup logic extracted into `find_vendor_for_property()` so
    the WhatsApp bot can call it directly (no HTTP hop).
  - The existing `/find-vendor` route signature is 100% unchanged.

DO NOT modify route signatures. Import `find_vendor_for_property` from bot code.
"""

import os

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from database import get_supabase_client
from security import get_api_key

# TODO: GOOGLE_PLACES_API_KEY is read here and drives the primary urgent-vendor
#        lookup, but it isn't listed in .env.example or the README's env section.
#        Document it (and note the feature degrades to the local_vendors DB fallback
#        when unset) so deployers know the Google Places path exists and how to enable it.
GOOGLE_PLACES_API_KEY = os.getenv("GOOGLE_PLACES_API_KEY", "")

_CATEGORY_TO_SEARCH_TERM: dict[str, str] = {
    "plumbing":    "emergency plumber",
    "electrical":  "emergency electrician",
    "locksmith":   "24 hour locksmith",
    "hvac":        "HVAC air conditioning repair",
    "safety":      "emergency property maintenance",
    "cleaning":    "professional cleaning service",
    "appliance":   "appliance repair technician",
    "general":     "property maintenance handyman",
    "maintenance": "property maintenance handyman",
}

router = APIRouter(prefix="/vendors", tags=["vendors"], dependencies=[Depends(get_api_key)])


# ---------------------------------------------------------------------------
# Pydantic models (existing)
# ---------------------------------------------------------------------------

class FindVendorRequest(BaseModel):
    property_id: str
    issue_type: str | None = None


# ---------------------------------------------------------------------------
# Core logic — callable directly from bot code (no HTTP hop)
# ---------------------------------------------------------------------------

async def find_vendor_for_property(
    property_id: str,
    issue_type: str | None = None,
) -> dict:
    """
    Find the best matching local vendor for a property and issue type.

    local_vendors has no property_id column — vendors are scoped by
    manager_id + city, so we first resolve the property's manager_id and
    city, then query local_vendors against those.

    Returns a dict with keys:
        found           bool
        vendor_name     str | None
        phone           str | None
        service_type    str | None
        notes           str | None
    """
    supabase = get_supabase_client()

    try:
        prop_res = (
            supabase.table("properties")
            .select("manager_id, city")
            .eq("id", property_id)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        print(f"[vendors] DB error fetching property: {exc}")
        return {"found": False}

    if not prop_res.data:
        return {"found": False}

    manager_id = prop_res.data[0].get("manager_id")
    city = prop_res.data[0].get("city")

    try:
        query = (
            supabase.table("local_vendors")
            .select("id, vendor_name, phone_number, specialty, notes, is_preferred, rating")
            .eq("manager_id", manager_id)
            .eq("city", city)
            .eq("is_active", True)
        )

        # Filter by specialty if issue_type maps to one of the locked enum values
        if issue_type:
            normalized = _normalize_issue_type(issue_type)
            if normalized:
                query = query.eq("specialty", normalized)

        res = (
            query.order("is_preferred", desc=True)
            .order("rating", desc=True)
            .limit(1)
            .execute()
        )

    except Exception as exc:
        print(f"[vendors] DB error during vendor lookup: {exc}")
        return {"found": False}

    if not res.data:
        return {"found": False}

    row = res.data[0]
    return {
        "found": True,
        "vendor_name": row.get("vendor_name"),
        "phone": row.get("phone_number"),
        "service_type": row.get("specialty"),
        "notes": row.get("notes"),
    }


async def find_vendor_via_google_places(
    property_address: str,
    category: str,
) -> dict:
    """
    Search Google Places (API v1) for the best available vendor near the property.

    Criteria:
      - Currently open (openNow filter applied server-side by Google)
      - Rating >= 4.0 with at least 5 reviews
      - Nearest first within relevance ranking
      - Falls back to best available if no result clears the rating bar

    Returns a dict compatible with find_vendor_for_property():
      {"found": bool, "vendor_name", "phone", "service_type", "notes", "rating", "address"}

    Returns {"found": False} if GOOGLE_PLACES_API_KEY is not set, or on any error.
    Never raises.
    """
    if not GOOGLE_PLACES_API_KEY:
        print("[vendors] GOOGLE_PLACES_API_KEY not configured — skipping Google Places search")
        return {"found": False}

    search_term = _CATEGORY_TO_SEARCH_TERM.get(category.lower(), "property maintenance handyman")
    text_query = f"{search_term} near {property_address}"

    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
        "X-Goog-FieldMask": (
            "places.displayName,"
            "places.formattedAddress,"
            "places.nationalPhoneNumber,"
            "places.internationalPhoneNumber,"
            "places.rating,"
            "places.userRatingCount,"
            "places.businessStatus,"
            "places.currentOpeningHours"
        ),
    }
    payload = {
        "textQuery": text_query,
        "openNow": True,
        "maxResultCount": 5,
        "rankPreference": "RELEVANCE",
    }

    try:
        async with httpx.AsyncClient(timeout=12) as client:
            resp = await client.post(url, headers=headers, json=payload)

        if resp.status_code != 200:
            print(f"[vendors] Google Places API error: HTTP {resp.status_code}")
            return {"found": False}

        places = resp.json().get("places", [])
        if not places:
            print(f"[vendors] Google Places returned no results for: {text_query}")
            return {"found": False}

        # Keep only OPERATIONAL businesses
        operational = [
            p for p in places
            if p.get("businessStatus", "OPERATIONAL") == "OPERATIONAL"
        ]
        if not operational:
            operational = places  # don't gate on businessStatus if none is set

        # Prefer rating >= 4.0 with >= 5 reviews; fall back to any result
        strong = [
            p for p in operational
            if p.get("rating", 0) >= 4.0 and p.get("userRatingCount", 0) >= 5
        ]
        candidates = strong if strong else operational

        # Sort by rating descending
        candidates.sort(key=lambda p: p.get("rating", 0), reverse=True)
        best = candidates[0]

        name    = best.get("displayName", {}).get("text", "Unknown")
        phone   = (
            best.get("nationalPhoneNumber")
            or best.get("internationalPhoneNumber")
            or "Not listed"
        )
        rating  = best.get("rating", 0)
        count   = best.get("userRatingCount", 0)
        address = best.get("formattedAddress", "")

        print(f"[vendors] Google Places found: {name} ({rating}★, {count} reviews)")

        return {
            "found":        True,
            "vendor_name":  name,
            "phone":        phone,
            "service_type": search_term,
            "address":      address,
            "rating":       rating,
            "review_count": count,
            "notes":        f"Google Places · ⭐ {rating}/5 ({count} reviews)",
        }

    except Exception as exc:
        print(f"[vendors] Google Places search failed ({type(exc).__name__}): {exc}")
        return {"found": False}


def _normalize_issue_type(issue_type: str) -> str | None:
    """
    Map Claude's urgency category label to a `specialty` value from the
    local_vendors locked enum (vendor_specialty). Returns None if no clear
    mapping — the enum values are case-sensitive and must match exactly.
    """
    mapping = {
        "plumbing": "Plumbing",
        "water": "Plumbing",
        "leak": "Plumbing",
        "electrical": "Electrical",
        "power": "Electrical",
        "heating": "HVAC",
        "cooling": "HVAC",
        "hvac": "HVAC",
        "locksmith": "Locksmith",
        "lock": "Locksmith",
        "locked_out": "Locksmith",
        "cleaning": "Cleaning",
        "pest": "Pest Control",
        "pest_control": "Pest Control",
        "pool": "Pool & Spa",
        "spa": "Pool & Spa",
        "garden": "Garden & Landscaping",
        "landscaping": "Garden & Landscaping",
        "security": "Security",
        "laundry": "Laundry",
        "concierge": "Concierge",
        "appliance": "Appliance Repair",
        "appliance_repair": "Appliance Repair",
        "general": "General Maintenance",
        "maintenance": "General Maintenance",
    }
    key = issue_type.lower().replace(" ", "_")
    return mapping.get(key)


# ---------------------------------------------------------------------------
# Existing HTTP route — signature unchanged
# ---------------------------------------------------------------------------

@router.post("/find-vendor")
async def find_vendor(request: FindVendorRequest):
    """Existing route — unchanged signature."""
    result = await find_vendor_for_property(
        property_id=request.property_id,
        issue_type=request.issue_type,
    )
    if not result.get("found"):
        raise HTTPException(status_code=404, detail="No vendor found for this property/issue type")
    return result
