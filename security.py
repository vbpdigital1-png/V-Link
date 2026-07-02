import hmac
import os
from dotenv import load_dotenv
from fastapi import HTTPException, Security, status
from fastapi.security.api_key import APIKeyHeader

load_dotenv()

API_KEY_NAME = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)


def is_dev_mode() -> bool:
    """
    True only when ENVIRONMENT is explicitly set to a development-style value.
    Defaults to False (production-safe) if unset — webhook/auth checks that
    offer a "bypass if secret missing" convenience for local testing must
    gate that bypass behind this, never behind an unset-secret check alone,
    so a forgotten env var in Railway fails closed instead of silently
    opening the endpoint.
    """
    return os.getenv("ENVIRONMENT", "production").strip().lower() in (
        "development", "dev", "local",
    )


def get_api_key(api_key: str = Security(api_key_header)) -> str:
    secret = os.getenv("API_KEY")
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="API_KEY is not configured",
        )
    # Constant-time comparison — a naive `==` leaks timing information an
    # attacker could use to brute-force the key one byte at a time.
    if api_key and hmac.compare_digest(api_key, secret):
        return api_key
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unauthorized",
        headers={"WWW-Authenticate": "API-Key"},
    )
