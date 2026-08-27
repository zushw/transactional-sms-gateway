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

from sms.domain.model.consent import ConsentEvent, ConsentStatus
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.uow import UnitOfWork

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
    trail: tuple[ConsentEvent, ...] | None


class GetConsent:
    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def execute(self, *, phone: str, include_trail: bool) -> ConsentView:
        number = PhoneNumber.parse(phone)
        with self._uow as uow:
            events = uow.consents.trail(number, limit=TRAIL_LIMIT if include_trail else 1)

        head = events[0] if events else None
        return ConsentView(
            phone_number=number,
            status=ConsentStatus(head.kind.value) if head is not None else ConsentStatus.NONE,
            occurred_at=head.occurred_at if head is not None else None,
            trail=tuple(events) if include_trail else None,
        )
