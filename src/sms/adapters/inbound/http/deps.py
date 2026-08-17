"""Shared FastAPI dependencies."""

from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import Depends, Request, Security
from fastapi.security import APIKeyHeader

from sms.config.composition import AppComponents


class InvalidApiKeyError(Exception):
    """Missing or unknown X-API-Key. Mapped to 401 by the HTTP error handlers."""


def get_components(request: Request) -> AppComponents:
    components: AppComponents = request.app.state.components
    return components


Components = Annotated[AppComponents, Depends(get_components)]

# Declared as an OpenAPI security scheme rather than a bare header parameter: this is what
# makes the spec advertise the requirement and gives Swagger UI an Authorize box whose value
# persists across operations (a plain header shows up as an optional per-request field).
#
# auto_error=False on purpose: the built-in error would be a FastAPI 403 that bypasses
# InvalidApiKeyError, and with it the single {code, message, details, request_id} contract.
_api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="Per-service API key, issued per calling service (D-001).",
)


def authenticate(
    components: Components,
    api_key: Annotated[str | None, Security(_api_key_header)] = None,
) -> str:
    """Resolve the calling service from its API key. Compares against every configured key
    (no early exit) with constant-time comparison."""
    provided = (api_key or "").encode()
    matched: str | None = None
    for service, key in components.settings.api_keys.items():
        if secrets.compare_digest(provided, key.encode()):
            matched = service
    if matched is None:
        raise InvalidApiKeyError
    return matched


Requester = Annotated[str, Depends(authenticate)]
