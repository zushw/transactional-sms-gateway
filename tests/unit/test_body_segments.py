import pytest

from sms.domain.errors import InvalidMessageBodyError
from sms.domain.model.body import Encoding, MessageBody


def segments_of(text: str) -> tuple[Encoding, int, int]:
    info = MessageBody(text).segments
    return (info.encoding, info.segment_count, info.units)


class TestGsm7:
    def test_160_ascii_chars_fit_one_segment(self) -> None:
        assert segments_of("a" * 160) == (Encoding.GSM7, 1, 160)

    def test_161_ascii_chars_need_two_segments(self) -> None:
        assert segments_of("a" * 161) == (Encoding.GSM7, 2, 161)

    def test_concatenated_boundary_at_153_per_segment(self) -> None:
        assert segments_of("a" * 306) == (Encoding.GSM7, 2, 306)
        assert segments_of("a" * 307) == (Encoding.GSM7, 3, 307)

    def test_gsm7_accented_chars_stay_gsm7(self) -> None:
        # é is in the GSM 03.38 basic table: 160 of them still fit one segment.
        assert segments_of("é" * 160) == (Encoding.GSM7, 1, 160)

    def test_extension_table_chars_cost_two_septets(self) -> None:
        assert segments_of("€" * 80) == (Encoding.GSM7, 1, 160)
        assert segments_of("€" * 81) == (Encoding.GSM7, 2, 162)


class TestUcs2:
    def test_cedilla_is_outside_gsm7_and_forces_ucs2(self) -> None:
        # Lowercase ç is NOT in the GSM-7 table (uppercase Ç is) — classic silent cost trap.
        assert segments_of("ç")[0] == Encoding.UCS2

    def test_curly_quote_forces_ucs2(self) -> None:
        # The curly apostrophe (U+2019) is the entire point of this test; the literal below
        # has 10 characters, so the total is exactly 70.
        encoding, count, units = segments_of("It’s ready" + "a" * 60)  # noqa: RUF001
        assert (encoding, count, units) == (Encoding.UCS2, 1, 70)

    def test_70_ucs2_chars_fit_one_segment_and_71_need_two(self) -> None:
        assert segments_of("ç" * 70) == (Encoding.UCS2, 1, 70)
        assert segments_of("ç" * 71) == (Encoding.UCS2, 2, 71)

    def test_concatenated_boundary_at_67_per_segment(self) -> None:
        assert segments_of("ç" * 134) == (Encoding.UCS2, 2, 134)
        assert segments_of("ç" * 135) == (Encoding.UCS2, 3, 135)

    def test_emoji_takes_two_utf16_code_units(self) -> None:
        assert segments_of("🚀" * 35) == (Encoding.UCS2, 1, 70)
        assert segments_of("🚀" * 35 + "a") == (Encoding.UCS2, 2, 71)


class TestValidation:
    @pytest.mark.parametrize("text", ["", "   ", "\n\t"])
    def test_empty_or_whitespace_body_is_rejected(self, text: str) -> None:
        with pytest.raises(InvalidMessageBodyError):
            MessageBody(text)

    def test_body_over_1600_chars_is_rejected(self) -> None:
        with pytest.raises(InvalidMessageBodyError):
            MessageBody("a" * 1601)

    def test_body_of_exactly_1600_chars_is_accepted(self) -> None:
        assert MessageBody("a" * 1600).segments.segment_count == 11
