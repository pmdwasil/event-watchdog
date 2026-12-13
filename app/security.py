"""Optional API key for write endpoints.

* ``WATCHDOG_API_KEY`` unset or empty: auth is off, so local runs need no setup.
* ``WATCHDOG_API_KEY`` set: every endpoint that changes data needs an ``X-API-Key`` header
  with that value. Without it the answer is 401 ``missing_api_key``; with a wrong value it is
  401 ``invalid_api_key``.

Read-only endpoints (GET), ``/health``, the dashboard page and its static files stay open.
Write routes declare ``dependencies=[WRITE_AUTH]``; a test checks that every non-GET API
route does, so a new write endpoint can't be added unprotected by accident.

The key is compared in constant time and never logged.
"""

import hmac

from fastapi import Depends, Security
from fastapi.security import APIKeyHeader

from app.config import get_settings
from app.errors import ApiError

API_KEY_HEADER = "X-API-Key"

# auto_error=False: a missing header is our decision (auth may be off), not FastAPI's.
# Declaring it as a security scheme also gives Swagger UI an "Authorize" button.
_api_key_header = APIKeyHeader(name=API_KEY_HEADER, auto_error=False,
                               description="Needed on write endpoints when WATCHDOG_API_KEY is set")


def configured_key() -> str | None:
    key = get_settings().api_key
    value = key.get_secret_value().strip() if key is not None else ""
    return value or None


def auth_enabled() -> bool:
    return configured_key() is not None


def require_api_key(provided: str | None = Security(_api_key_header)) -> None:
    expected = configured_key()
    if expected is None:
        return  # auth disabled
    if not provided:
        raise ApiError(401, "missing_api_key",
                       f"This endpoint changes data and needs an {API_KEY_HEADER} header (WATCHDOG_API_KEY is set).")
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        raise ApiError(401, "invalid_api_key", f"The {API_KEY_HEADER} header doesn't match WATCHDOG_API_KEY.")


WRITE_AUTH = Depends(require_api_key)
