"""Message body value object with GSM-7/UCS-2 segment calculation.

Segment rules (GSM 03.38 / SMPP concatenation):
- GSM-7: 160 chars in a single segment, 153 per segment when concatenated. Characters from the
  extension table cost 2 septets each.
- UCS-2 (any character outside the GSM-7 tables — emoji, curly quotes, …): 70 UTF-16 code units
  in a single segment, 67 per segment when concatenated. Characters beyond the BMP (emoji) take
  2 code units.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

from sms.domain.errors import InvalidMessageBodyError

# Twilio hard limit for the body of a single Message resource.
MAX_BODY_LENGTH = 1600

GSM7_SINGLE_SEGMENT_LIMIT = 160
GSM7_MULTI_SEGMENT_LIMIT = 153
UCS2_SINGLE_SEGMENT_LIMIT = 70
UCS2_MULTI_SEGMENT_LIMIT = 67

# GSM 03.38 basic character set (each char = 1 septet).
_GSM7_BASIC = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑܧ¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
# GSM 03.38 extension table (each char = ESC + char = 2 septets).
_GSM7_EXTENSION = frozenset("\f^{}\\[~]|€")


class Encoding(StrEnum):
    GSM7 = "gsm7"
    UCS2 = "ucs2"


@dataclass(frozen=True, slots=True)
class SegmentInfo:
    encoding: Encoding
    segment_count: int
    # Septets for GSM-7, UTF-16 code units for UCS-2. Kept to make the math observable in tests
    # and debuggable in production.
    units: int


@dataclass(frozen=True, slots=True)
class MessageBody:
    value: str

    def __post_init__(self) -> None:
        if not self.value.strip():
            raise InvalidMessageBodyError("Message body must not be empty")
        if len(self.value) > MAX_BODY_LENGTH:
            raise InvalidMessageBodyError(
                f"Message body must have at most {MAX_BODY_LENGTH} characters",
                {"length": len(self.value)},
            )

    @property
    def segments(self) -> SegmentInfo:
        return _segment_info(self.value)


def _segment_info(text: str) -> SegmentInfo:
    if all(char in _GSM7_BASIC or char in _GSM7_EXTENSION for char in text):
        septets = sum(2 if char in _GSM7_EXTENSION else 1 for char in text)
        if septets <= GSM7_SINGLE_SEGMENT_LIMIT:
            return SegmentInfo(Encoding.GSM7, 1, septets)
        return SegmentInfo(Encoding.GSM7, math.ceil(septets / GSM7_MULTI_SEGMENT_LIMIT), septets)

    code_units = len(text.encode("utf-16-be")) // 2
    if code_units <= UCS2_SINGLE_SEGMENT_LIMIT:
        return SegmentInfo(Encoding.UCS2, 1, code_units)
    return SegmentInfo(Encoding.UCS2, math.ceil(code_units / UCS2_MULTI_SEGMENT_LIMIT), code_units)
