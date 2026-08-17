"""structlog configuration: JSON output, request_id propagation via contextvars and
PII masking (phone numbers are masked to +1******1234 / +55******5678 in every log entry)."""

from __future__ import annotations

import logging
import re
from functools import lru_cache

import structlog
from structlog.typing import EventDict, WrappedLogger

from sms.config.metrics import MetricsConfig, add_emf_metrics
from sms.domain.errors import InvalidPhoneNumberError
from sms.domain.model.phone import PhoneNumber

# Any E.164 candidate, not just +1: a country-code-specific pattern would silently let every
# foreign number through in full (D-026 put Brazilian numbers in reach). The calling code is
# not recoverable by regex — codes are 1-3 digits and not self-delimiting — so the match is
# handed to the value object, which is also what makes the rendering identical to
# ``PhoneNumber.masked``.
#
# ``%2B`` is matched as well as ``+``: DELETE /v1/consents/{phone} carries the number in the
# URL path, where it arrives percent-encoded. That path is the opt-out route, so a pattern
# that only knew about a literal '+' would leak a number on the most compliance-sensitive
# request the API serves.
_PHONE_RE = re.compile(r"(?:\+|%2[Bb])\d{7,15}")


@lru_cache(maxsize=8192)
def _masked(raw: str) -> str:
    # Cached: this runs per match on every log event in the request path, and building the
    # value object costs a full parse + validation.
    normalized = re.sub(r"^%2[Bb]", "+", raw)
    try:
        return PhoneNumber(normalized).masked
    except InvalidPhoneNumberError:
        # A digit run that is not a real number. Mask it anyway rather than risk leaking
        # something that merely failed to parse.
        return f"+{'*' * 6}{normalized[-4:]}"


def _mask_match(match: re.Match[str]) -> str:
    return _masked(match.group())


def _mask_text(value: str) -> str:
    return _PHONE_RE.sub(_mask_match, value)


def _mask_value(value: object) -> object:
    if isinstance(value, str):
        return _mask_text(value)
    if isinstance(value, dict):
        return {key: _mask_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return type(value)(_mask_value(item) for item in value)
    return value


def mask_pii(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    """Processor: masks E.164 US phone numbers anywhere in the event payload."""
    return {key: _mask_value(value) for key, value in event_dict.items()}


class MaskPiiFilter(logging.Filter):
    """Applies the same masking to stdlib ``logging`` records.

    structlog processors only see structlog events, and uvicorn's access logger is plain
    stdlib logging — it would otherwise write the request path verbatim, which for
    ``DELETE /v1/consents/{phone}`` means the recipient's number in clear text.

    Uvicorn formats the access line lazily (``%s`` against ``record.args``), so the path lives
    in the args rather than in the message; both are masked.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _mask_text(record.msg)
        if isinstance(record.args, dict):
            record.args = {key: _mask_value(value) for key, value in record.args.items()}
        elif record.args is not None:
            record.args = tuple(_mask_value(value) for value in record.args)
        return True


def resolve_log_level(log_level: str) -> int:
    """Level name to stdlib level, falling back to INFO for an unrecognised name.

    Shared with the settings validator on purpose: that validator refuses to boot when the
    level would silence the events the metrics are derived from, and a second copy of this
    mapping could disagree with the level the logger actually installs.
    """
    return logging.getLevelNamesMapping().get(log_level.upper(), logging.INFO)


def configure_logging(log_level: str, *, metrics: MetricsConfig | None = None) -> None:
    """Install the processor chain. ``metrics`` None leaves the EMF processor out entirely.

    Kept taking a level string rather than Settings so the smoke scripts, which have no
    Settings to hand, can configure logging with a literal.
    """
    level = resolve_log_level(log_level)

    # Attach to the root logger so any stdlib logger inherits it, and to uvicorn's loggers
    # explicitly: uvicorn installs its own handlers with propagate=False, so the root filter
    # alone would never run for them.
    _pii_filter = MaskPiiFilter()
    for name in ("", "uvicorn", "uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if not any(isinstance(existing, MaskPiiFilter) for existing in logger.filters):
            logger.addFilter(_pii_filter)

    # The EMF processor sits *before* mask_pii on purpose: it lifts values out of the event
    # into dimensions, and anything it lifts must go through the same mask as everything else.
    # Ordering it after would create a second, unmasked path to the log line.
    metric_processors: list[structlog.typing.Processor] = (
        [add_emf_metrics(metrics)] if metrics is not None else []
    )

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            *metric_processors,
            mask_pii,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=True,
    )
