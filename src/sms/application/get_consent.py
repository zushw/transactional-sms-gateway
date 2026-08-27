"""Read the consent state of a destination number: the current status, and on request the
trail behind it.

Both answers come from **one** ordered read. Deriving the status from the head of the trail
rather than asking for it separately is not an optimisation: a revocation committed between two
queries would be answered as ``granted`` beside a trail whose newest event is that revocation,
and the response would contradict itself in the one place a caller would trust it.

This is a read. It does not weaken the consent gate and it does not replace it — consent can be
revoked between this lookup and the send that follows, which is why ``POST /v1/messages`` still
answers 422 (D-003 — registered consent is a precondition for sending, with an append-only
trail).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import structlog

from sms.domain.model.consent import ConsentStatus, ConsentTrailEntry
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)

# How many events a requested trail carries at most. A number accumulates consent events at
# human pace — a grant, the occasional STOP, a re-grant — so 50 is far above a real history and
# exists to bound the read rather than to paginate it.
TRAIL_LIMIT = 50


@dataclass(frozen=True, slots=True)
class ConsentView:
    phone_number: PhoneNumber
    status: ConsentStatus
    # Of the most recent event; None when the number has no trail at all.
    occurred_at: datetime | None
    # None means the caller did not ask for the trail; an empty tuple means it asked and there is
    # nothing to show. The two are different answers and the response keeps them apart.
    trail: tuple[ConsentTrailEntry, ...] | None
    # True when the number has more events than the trail carries. Saying so matters more than it
    # looks: the cap keeps the newest, so what falls off the end is the *original* opt-in grant —
    # the event a contestation cares about most. A truncated trail that looked complete would be
    # evidence quietly missing its first page.
    truncated: bool


class GetConsent:
    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def execute(self, *, phone: str, actor: str, include_trail: bool) -> ConsentView:
        number = PhoneNumber.parse(phone)
        # One past the cap, so "there is more" is measured rather than guessed.
        limit = TRAIL_LIMIT + 1 if include_trail else 1
        with self._uow as uow:
            events = uow.consents.trail(number, limit=limit)

        truncated = include_trail and len(events) > TRAIL_LIMIT
        head = events[0] if events else None
        view = ConsentView(
            phone_number=number,
            status=ConsentStatus(head.kind.value) if head is not None else ConsentStatus.NONE,
            occurred_at=head.occurred_at if head is not None else None,
            trail=tuple(events[:TRAIL_LIMIT]) if include_trail else None,
            truncated=truncated,
        )
        # Both write paths record who acted; without this the read path is the one way to learn
        # a number's consent state that leaves no trace, and a stolen key could enumerate the
        # base silently. The number is masked by the logging processor, as everywhere else.
        _logger.info(
            "consent_read",
            phone=number.value,
            actor=actor,
            status=view.status.value,
            include_trail=include_trail,
            truncated=truncated,
        )
        return view
