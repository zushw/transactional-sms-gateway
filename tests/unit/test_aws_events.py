"""AWS event parsing: the mapping from AWS vocabulary onto our state machine.

This is the file that catches the failure mode the Twilio-shaped suite cannot see: an AWS
status translated wrongly (or not at all) leaves the message stuck in 'sent' forever, and every
pre-existing test still passes. The payloads below are the shapes AWS documents.
"""

import pytest

from sms.adapters.outbound.aws.events import (
    _NON_TERMINAL,
    _TARGET_BY_STATUS,
    parse_inbound_report,
    parse_status_report,
)
from sms.domain.model.message import MessageStatus

# Delivery event as documented by AWS (raw message delivery, i.e. no SNS envelope).
DLR_EVENT = {
    "eventType": "TEXT_SUCCESSFUL",
    "eventVersion": "1.0",
    "eventTimestamp": 1686975103470,
    "isFinal": True,
    "originationPhoneNumber": "+18885551234",
    "destinationPhoneNumber": "+14155552671",
    "isInternationalSend": False,
    "messageId": "862a8790-60c0-4430-9b2b-658bdexample",
    "messageStatus": "SUCCESSFUL",
    "messageStatusDescription": "Message has been accepted by phone carrier",
    "context": {"message_id": "internal-id"},
    "totalMessageParts": 1,
    "totalMessagePrice": 0.00774,
    "totalCarrierFee": 0.00421,
}

INBOUND_EVENT = {
    "originationNumber": "+14155552671",
    "destinationNumber": "+18885551234",
    "messageKeyword": "STOP",
    "messageBody": "STOP",
    "inboundMessageId": "cae173d2-66b9-564c-8309-21f858e9fb84",
    "previousPublishedMessageId": "862a8790-60c0-4430-9b2b-658bdexample",
}


def _status(message_status: str) -> MessageStatus | None:
    report = parse_status_report({**DLR_EVENT, "messageStatus": message_status})
    assert report is not None
    return report.target_status


@pytest.mark.parametrize(
    "message_status",
    ["QUEUED", "PENDING", "ACCEPTED", "SENT"],
)
def test_intermediate_statuses_do_not_move_the_message(message_status: str) -> None:
    assert _status(message_status) is None


def test_successful_is_not_promoted_to_delivered() -> None:
    # SUCCESSFUL means the carrier accepted it, DELIVERED means the device did. AWS documents
    # that routes may emit either, so promoting SUCCESSFUL would silently claim a delivery we
    # never got confirmation of. Revisit once real toll-free traffic shows which one arrives.
    assert _status("SUCCESSFUL") is None


def test_delivered_is_the_only_delivery_confirmation() -> None:
    assert _status("DELIVERED") is MessageStatus.DELIVERED


@pytest.mark.parametrize(
    "message_status",
    [
        "UNREACHABLE",
        "CARRIER_UNREACHABLE",
        "TTL_EXPIRED",
        "UNKNOWN",
        "BLOCKED",
        "CARRIER_BLOCKED",
        "SPAM",
    ],
)
def test_undeliverable_statuses_map_to_undelivered(message_status: str) -> None:
    assert _status(message_status) is MessageStatus.UNDELIVERED


@pytest.mark.parametrize(
    "message_status",
    ["INVALID", "INVALID_MESSAGE", "UNROUTABLE", "PROTECT_BLOCKED", "FAILED"],
)
def test_defective_statuses_map_to_failed(message_status: str) -> None:
    assert _status(message_status) is MessageStatus.FAILED


def test_unknown_vocabulary_is_not_applied() -> None:
    # A status AWS adds later must never be guessed at. It stays non-terminal (and the parser
    # logs it at error level so the gap is visible instead of silent).
    assert _status("SOMETHING_NEW") is None


def test_report_carries_provider_and_message_id() -> None:
    report = parse_status_report(DLR_EVENT)
    assert report is not None
    assert report.provider == "aws"
    assert report.provider_sid == "862a8790-60c0-4430-9b2b-658bdexample"
    assert report.raw_status == "SUCCESSFUL"


def test_failure_status_is_persisted_as_the_error_code() -> None:
    report = parse_status_report({**DLR_EVENT, "messageStatus": "CARRIER_BLOCKED"})
    assert report is not None
    assert report.error_code == "CARRIER_BLOCKED"


def test_successful_delivery_records_no_error_code() -> None:
    report = parse_status_report({**DLR_EVENT, "messageStatus": "DELIVERED"})
    assert report is not None
    assert report.error_code is None


def test_status_fits_the_persisted_column() -> None:
    # provider_status_events.status is varchar(32); CARRIER_UNREACHABLE (19) is the longest.
    report = parse_status_report({**DLR_EVENT, "messageStatus": "CARRIER_UNREACHABLE"})
    assert report is not None
    assert len(report.raw_status) <= 32


def test_event_without_message_id_is_rejected() -> None:
    assert parse_status_report({"messageStatus": "DELIVERED"}) is None


def test_inbound_is_parsed_into_a_report() -> None:
    report = parse_inbound_report(INBOUND_EVENT)
    assert report is not None
    assert report.provider == "aws"
    assert report.provider_sid == "cae173d2-66b9-564c-8309-21f858e9fb84"
    assert report.from_number.value == "+14155552671"
    assert report.to_number.value == "+18885551234"
    assert report.body == "STOP"


def test_inbound_without_id_is_rejected() -> None:
    assert (
        parse_inbound_report({k: v for k, v in INBOUND_EVENT.items() if k != "inboundMessageId"})
        is None
    )


def test_inbound_from_a_foreign_number_is_parsed() -> None:
    """Behaviour change from D-019, where a foreign sender was dropped as a side effect of the
    +1-only value object. Parsing it is both required (a Brazilian destination has to survive
    a delivery report) and safer: a STOP from an unexpected country is now honoured instead of
    silently discarded."""
    report = parse_inbound_report({**INBOUND_EVENT, "originationNumber": "+447911123456"})
    assert report is not None
    assert report.from_number.country_code == 44


def test_inbound_with_an_unparseable_number_is_rejected() -> None:
    assert parse_inbound_report({**INBOUND_EVENT, "originationNumber": "not-a-number"}) is None


# The 18 messageStatus values documented for SMS events, transcribed verbatim from
# https://docs.aws.amazon.com/sms-voice/latest/userguide/configuration-sets-event-format.html
DOCUMENTED_MESSAGE_STATUSES = frozenset(
    {
        "SUCCESSFUL",
        "DELIVERED",
        "PENDING",
        "INVALID",
        "UNREACHABLE",
        "UNKNOWN",
        "BLOCKED",
        "CARRIER_UNREACHABLE",
        "SPAM",
        "INVALID_MESSAGE",
        "CARRIER_BLOCKED",
        "TTL_EXPIRED",
        "ACCEPTED",
        "FAILED",
        "SENT",
        "UNROUTABLE",
        "QUEUED",
        "PROTECT_BLOCKED",
    }
)


def test_every_documented_status_is_classified() -> None:
    """Conformance pin: each documented status is either mapped to a terminal target or
    explicitly listed as non-terminal. An unclassified value would be logged and treated as
    non-terminal, leaving the message stuck in 'sent' — so silence here is expensive."""
    classified = frozenset(_TARGET_BY_STATUS) | _NON_TERMINAL
    assert DOCUMENTED_MESSAGE_STATUSES - classified == frozenset()


def test_no_invented_statuses() -> None:
    """The mirror of the test above: we must not classify vocabulary AWS does not document,
    which would mean someone guessed a value instead of reading the reference."""
    classified = frozenset(_TARGET_BY_STATUS) | _NON_TERMINAL
    assert classified - DOCUMENTED_MESSAGE_STATUSES == frozenset()


def test_documented_inbound_field_names_are_the_ones_read() -> None:
    """The inbound payload uses originationNumber/destinationNumber, while the outbound status
    event uses originationPhoneNumber/destinationPhoneNumber. Mixing them up is silent: the
    parser returns None and a STOP is discarded. Field names per
    https://docs.aws.amazon.com/sms-voice/latest/userguide/two-way-sms-payload.html
    """
    documented = {
        "originationNumber": "+14155552671",
        "destinationNumber": "+18885551234",
        "messageKeyword": "STOP",
        "messageBody": "STOP",
        "inboundMessageId": "abc-123",
        "previousPublishedMessageId": "def-456",
    }
    report = parse_inbound_report(documented)
    assert report is not None
    assert report.provider_sid == "abc-123"
    assert report.from_number.value == "+14155552671"
    assert report.to_number.value == "+18885551234"
    assert report.body == "STOP"
