"""Shared HTTP schemas. Endpoint-specific request/response models live next to their router."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ErrorResponse(BaseModel):
    """Single error contract for every non-2xx response."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "code": "validation_error",
                    "message": "Invalid request",
                    "details": {"field": "to"},
                    "request_id": "8b1c2f0e-4a5d-4f0a-9c3b-2f6e7d8a9b0c",
                }
            ]
        }
    )

    code: str = Field(description="Stable machine-readable error code")
    message: str = Field(description="Human-readable summary")
    details: dict[str, object] = Field(default_factory=dict)
    request_id: str | None = Field(
        default=None, description="Propagated X-Request-ID (or generated)"
    )
