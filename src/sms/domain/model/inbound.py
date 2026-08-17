"""Inbound SMS: keyword matching (STOP/HELP/START families) and the inbound record."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sms.domain.model.phone import PhoneNumber


class Keyword(StrEnum):
    STOP = "stop"
    HELP = "help"
    START = "start"


# CTIA keyword families, plus the Portuguese equivalents Brazilian carriers expect. Matching
# is exact on the trimmed, case-folded body: "please stop" is NOT an opt-out, per standard
# carrier/CTIA handling.
#
# The Portuguese words are defensive rather than active: international sending from a US
# toll-free number is one-way, so no Brazilian reply ever reaches the inbound consumer (see
# D-026). They cost nothing and are here for the day a dedicated short code exists.
_STOP_WORDS = frozenset(
    {
        "STOP",
        "STOPALL",
        "UNSUBSCRIBE",
        "CANCEL",
        "END",
        "QUIT",
        "SAIR",
        "PARAR",
        "CANCELAR",
        "DESCADASTRAR",
    }
)
_HELP_WORDS = frozenset({"HELP", "INFO", "AJUDA"})
# "SIM" is deliberately absent: the keyword sets are global, not per country, and an opt-in
# word fails *open* — a US recipient who revoked and later texts "SIM" (a SIM card question,
# say) would silently have consent restored. The opt-out words above fail closed, so carrying
# the Portuguese ones costs nothing.
_START_WORDS = frozenset({"START", "UNSTOP", "YES", "INICIAR"})


def match_keyword(body: str) -> Keyword | None:
    normalized = body.strip().upper()
    if normalized in _STOP_WORDS:
        return Keyword.STOP
    if normalized in _HELP_WORDS:
        return Keyword.HELP
    if normalized in _START_WORDS:
        return Keyword.START
    return None


@dataclass(eq=False, slots=True)
class InboundMessage:
    id: uuid.UUID
    provider: str
    provider_sid: str
    from_number: PhoneNumber
    to_number: PhoneNumber
    body: str | None  # None once purged by the 30-day retention job
    matched_keyword: Keyword | None
    received_at: datetime
    processed_at: datetime | None
    body_purged_at: datetime | None
