import logging
from collections.abc import Mapping

import pytest

from sms.config.logging import MaskPiiFilter, mask_pii


def test_masks_phone_numbers_in_string_values() -> None:
    event = mask_pii(None, "info", {"event": "sending to +14155552671 now"})
    assert event == {"event": "sending to +1******2671 now"}


def test_masks_nested_structures() -> None:
    event = mask_pii(
        None,
        "info",
        {"payload": {"to": "+14155552671", "cc": ["+14155552672"]}, "count": 2},
    )
    assert event == {"payload": {"to": "+1******2671", "cc": ["+1******2672"]}, "count": 2}


def test_non_phone_content_is_untouched() -> None:
    event = mask_pii(None, "info", {"event": "queued", "attempts": 3, "ok": True})
    assert event == {"event": "queued", "attempts": 3, "ok": True}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+5511912345678", "+55******5678"),
        ("+447911123456", "+44******3456"),
    ],
)
def test_masks_foreign_numbers_too(raw: str, expected: str) -> None:
    """A +1-only pattern would write every Brazilian number to the logs in full — the exact
    leak D-026 would otherwise have introduced by putting foreign numbers in reach."""
    assert mask_pii(None, "info", {"to": raw}) == {"to": expected}


def test_masks_mixed_countries_in_one_string() -> None:
    event = mask_pii(None, "info", {"event": "from +14155552671 to +5511912345678"})
    assert event == {"event": "from +1******2671 to +55******5678"}


@pytest.mark.parametrize("encoded", ["%2B14155552671", "%2b14155552671"])
def test_masks_percent_encoded_numbers(encoded: str) -> None:
    """A number in a URL path arrives percent-encoded. DELETE /v1/consents/{phone} is the
    opt-out route, so a pattern that only knew a literal '+' would leak the number on the most
    compliance-sensitive request the API serves."""
    assert mask_pii(None, "info", {"path": encoded}) == {"path": "+1******2671"}


def _record(msg: str, args: tuple[object, ...] | Mapping[str, object] | None) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, msg, args, None)


class TestStdlibFilter:
    """structlog processors never see stdlib records, and uvicorn's access logger is stdlib —
    without this filter the access line writes the request path, and its phone number, verbatim.
    """

    def test_masks_the_number_in_uvicorn_access_args(self) -> None:
        # Exactly how uvicorn logs: lazy %-formatting with the path in record.args.
        record = _record(
            '%s - "%s %s HTTP/%s" %d %s',
            ("172.22.0.1:53044", "DELETE", "/v1/consents/%2B14155552671", "1.1", 204, "No Content"),
        )
        assert MaskPiiFilter().filter(record) is True
        rendered = record.getMessage()
        assert "14155552671" not in rendered
        assert "/v1/consents/+1******2671" in rendered

    def test_masks_a_number_in_the_message_itself(self) -> None:
        record = _record("failed for +14155552671", None)
        assert MaskPiiFilter().filter(record) is True
        assert record.getMessage() == "failed for +1******2671"

    def test_masks_dict_style_args(self) -> None:
        # Mapping args reach LogRecord wrapped in a 1-tuple, which it unwraps into record.args.
        record = _record("%(to)s", ({"to": "+14155552671"},))
        assert isinstance(record.args, Mapping)
        MaskPiiFilter().filter(record)
        assert record.getMessage() == "+1******2671"

    def test_leaves_non_phone_records_intact(self) -> None:
        record = _record("%s took %d ms", ("dispatch", 12))
        MaskPiiFilter().filter(record)
        assert record.getMessage() == "dispatch took 12 ms"


class TestConsentLookupPath:
    """GET /v1/consents/{phone} puts the number in the path like the DELETE does, and adds a
    query string the DELETE never had. A pattern anchored to the end of the value would stop
    matching the moment `?include_trail=true` follows the number."""

    def test_masks_the_number_when_a_query_string_follows_it(self) -> None:
        record = _record(
            '%s - "%s %s HTTP/%s" %d %s',
            (
                "172.22.0.1:53044",
                "GET",
                "/v1/consents/%2B14155552671?include_trail=true",
                "1.1",
                200,
                "OK",
            ),
        )
        assert MaskPiiFilter().filter(record) is True
        rendered = record.getMessage()
        assert "14155552671" not in rendered
        assert "+1******2671" in rendered
        # The query string itself has to survive: masking must not eat the rest of the line.
        assert "include_trail=true" in rendered

    def test_masks_the_number_in_a_structlog_event_carrying_the_query(self) -> None:
        masked = mask_pii(None, "info", {"path": "/v1/consents/%2B14155552671?include_trail=true"})
        assert masked == {"path": "/v1/consents/+1******2671?include_trail=true"}

    def test_the_route_template_carries_no_number_to_mask(self) -> None:
        # The metrics middleware dimensions by route *template*, which is what keeps the number
        # out of a metric dimension entirely rather than relying on the mask to remove it.
        assert mask_pii(None, "info", {"route": "/v1/consents/{phone_number}"}) == {
            "route": "/v1/consents/{phone_number}"
        }
