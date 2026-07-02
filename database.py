"""
database.py

Supabase client singleton for the Vanguard OS API.

All routers and bot modules import get_supabase_client() from here.
The client is initialised once at module load using the service role key
so it bypasses RLS — this is intentional, as all RLS policies on sensitive
tables are set to deny-all and access is controlled in application code.

SECURITY: SUPABASE_SERVICE_KEY is read from env and never logged.
"""

import os
from functools import lru_cache
from supabase import create_client, Client

_SUPABASE_URL = os.getenv("SUPABASE_URL", "")
_SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")


@lru_cache(maxsize=1)
def get_supabase_client() -> Client:
    """
    Return a cached Supabase client initialised with the service role key.

    The @lru_cache decorator ensures only one client instance is created per
    process, which is safe for the service-role key (not user-scoped).

    Raises RuntimeError at startup if environment variables are missing,
    so misconfiguration fails fast rather than silently at request time.
    """
    if not _SUPABASE_URL or not _SUPABASE_SERVICE_KEY:
        raise RuntimeError(
            "SUPABASE_URL and SUPABASE_SERVICE_KEY must be set in environment. "
            "Check your .env file or Railway service variables."
        )

    return create_client(_SUPABASE_URL, _SUPABASE_SERVICE_KEY)
