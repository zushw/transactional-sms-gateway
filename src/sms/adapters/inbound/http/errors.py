"""Domain-error → HTTP mapping. This is the only layer that knows HTTP status codes."""

from __future__ import annotations

import structlog
from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from sms.adapters.inbound.http.deps import InvalidApiKeyError
from sms.adapters.inbound.http.schemas import ErrorResponse
from sms.domain.errors import (
    ConsentRequiredError,
    ConsentRevokedError,
    DomainError,
    DuplicateIdempotencyKeyError,
    InvalidIdempotencyKeyError,
    InvalidMessageBodyError,
    InvalidPhoneNumberError,
    InvalidTimezoneError,
    RecipientTimezoneRequiredError,
    UnknownFromNumberError,
    UnsupportedDestinationCountryError,
    VerificationRateLimitedError,
    VerificationUnavailableError,
)

_logger = structlog.get_logger(__name__)

# Domain errors that are the caller's fault map to 400; idempotency-key reuse is a 409 and a
# consent failure a 422. A DomainError with no mapping reaching HTTP is a bug, and becomes a
# logged 500 rather than leaking an unintended status.
_STATUS_BY_ERROR: dict[type[DomainError], int] = {
    InvalidPhoneNumberError: status.HTTP_400_BAD_REQUEST,
    InvalidMessageBodyError: status.HTTP_400_BAD_REQUEST,
    InvalidTimezoneError: status.HTTP_400_BAD_REQUEST,
    InvalidIdempotencyKeyError: status.HTTP_400_BAD_REQUEST,
    RecipientTimezoneRequiredError: status.HTTP_400_BAD_REQUEST,
    UnknownFromNumberError: status.HTTP_400_BAD_REQUEST,
    UnsupportedDestinationCountryError: status.HTTP_400_BAD_REQUEST,
    DuplicateIdempotencyKeyError: status.HTTP_409_CONFLICT,
    ConsentRequiredError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    ConsentRevokedError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    # 429 says "wait", 503 says "retry". The caller maps refusals by code and reacts
    # differently to each, so collapsing them would have it back off ten minutes over a Redis
    # blip (D-032).
    VerificationRateLimitedError: status.HTTP_429_TOO_MANY_REQUESTS,
    VerificationUnavailableError: status.HTTP_503_SERVICE_UNAVAILABLE,
}


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _error_response(
    request: Request, status_code: int, code: str, message: str, details: dict[str, object]
) -> JSONResponse:
    body = ErrorResponse(
        code=code, message=message, details=details, request_id=_request_id(request)
    )
    return JSONResponse(status_code=status_code, content=jsonable_encoder(body))


async def _handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
    status_code = _STATUS_BY_ERROR.get(type(exc))
    if status_code is None:
        _logger.error("unmapped_domain_error", code=exc.code, error=str(exc))
        return _error_response(
            request, status.HTTP_500_INTERNAL_SERVER_ERROR, "internal_error", "Internal error", {}
        )
    return _error_response(request, status_code, exc.code, exc.message, exc.details)


async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return _error_response(
        request,
        status.HTTP_400_BAD_REQUEST,
        "validation_error",
        "Invalid request",
        {"errors": jsonable_encoder(exc.errors(), exclude={"input"})},
    )


_CODE_BY_HTTP_STATUS = {
    status.HTTP_401_UNAUTHORIZED: "unauthorized",
    status.HTTP_403_FORBIDDEN: "forbidden",
    status.HTTP_404_NOT_FOUND: "not_found",
    status.HTTP_405_METHOD_NOT_ALLOWED: "method_not_allowed",
}


async def _handle_invalid_api_key(request: Request, exc: InvalidApiKeyError) -> JSONResponse:
    return _error_response(
        request,
        status.HTTP_401_UNAUTHORIZED,
        "invalid_api_key",
        "Invalid or missing X-API-Key",
        {},
    )


async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = _CODE_BY_HTTP_STATUS.get(exc.status_code, "http_error")
    return _error_response(request, exc.status_code, code, str(exc.detail), {})


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    _logger.exception("unhandled_error")
    return _error_response(
        request, status.HTTP_500_INTERNAL_SERVER_ERROR, "internal_error", "Internal error", {}
    )


def register_error_handlers(app: FastAPI) -> None:
    # Justification for the ignore[arg-type] below: Starlette types every handler as taking a
    # bare Exception; narrowing the parameter is safe (dispatch is by exception class) and
    # keeps the handlers honestly typed.
    app.add_exception_handler(DomainError, _handle_domain_error)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, _handle_validation_error)  # type: ignore[arg-type]
    app.add_exception_handler(InvalidApiKeyError, _handle_invalid_api_key)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, _handle_unexpected_error)
