"""
routers/maintenance.py

Periodic housekeeping run as an in-process asyncio task (started from main.py's
lifespan). This replaces the pg_cron job that the migration notes but never
created, so the two append-only-ish tables don't grow without bound:

  - whatsapp_message_dedup — inbound message-ID dedup rows are only useful for
    as long as Meta might retry (~48 h). Older rows are purged.
  - bot_sessions — sessions whose last_active_at is far past the conversational
    TTL are dead weight; they're purged well after expiry so no live guest is
    affected.

All work is best-effort: any error is logged and the loop keeps running. If
you later move to a managed scheduler (pg_cron / a cron container), delete this
module and register the equivalent SQL there instead.
"""

import asyncio
import os
from datetime import datetime, timedelta, timezone

from database import get_supabase_client

# How often the purge loop wakes up.
PURGE_INTERVAL_SECONDS = int(os.getenv("PURGE_INTERVAL_SECONDS", str(6 * 60 * 60)))

# Dedup rows older than this are safe to delete (Meta stops retrying long before).
DEDUP_RETENTION_HOURS = int(os.getenv("DEDUP_RETENTION_HOURS", "48"))

# Sessions inactive longer than this are purged. Kept well beyond the 24 h
# conversational TTL so an expired-but-recent session can still be inspected.
SESSION_RETENTION_DAYS = int(os.getenv("SESSION_RETENTION_DAYS", "30"))


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def purge_expired_rows() -> None:
    """Run one purge pass. Never raises — errors are logged and swallowed."""
    supabase = get_supabase_client()
    now = datetime.now(timezone.utc)

    dedup_cutoff = _iso(now - timedelta(hours=DEDUP_RETENTION_HOURS))
    try:
        supabase.table("whatsapp_message_dedup").delete().lt(
            "received_at", dedup_cutoff
        ).execute()
    except Exception as exc:
        print(f"[maintenance] dedup purge failed ({type(exc).__name__}): {exc}")

    session_cutoff = _iso(now - timedelta(days=SESSION_RETENTION_DAYS))
    try:
        supabase.table("bot_sessions").delete().lt(
            "last_active_at", session_cutoff
        ).execute()
    except Exception as exc:
        print(f"[maintenance] session purge failed ({type(exc).__name__}): {exc}")


async def purge_loop() -> None:
    """
    Background loop: purge on startup, then every PURGE_INTERVAL_SECONDS.
    Cancelled cleanly on app shutdown (see main.py lifespan).
    """
    while True:
        # Run the (synchronous) DB deletes off the event loop.
        await asyncio.to_thread(purge_expired_rows)
        try:
            await asyncio.sleep(PURGE_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            break
