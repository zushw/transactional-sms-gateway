import pytest

from sms.adapters.outbound.twilio.fake import FakeSmsProvider
from sms.domain.errors import TransientProviderError
from sms.domain.model.body import MessageBody
from sms.domain.model.phone import PhoneNumber

TO = PhoneNumber("+14155552671")
FROM = PhoneNumber("+14155552672")


def test_send_returns_unique_sids_and_records_messages() -> None:
    provider = FakeSmsProvider()
    first = provider.send(to=TO, from_number=FROM, body=MessageBody("one"))
    second = provider.send(to=TO, from_number=FROM, body=MessageBody("two"))
    assert first.provider_sid != second.provider_sid
    assert [m.body.value for m in provider.sent] == ["one", "two"]


def test_queued_error_is_raised_once_then_sending_resumes() -> None:
    provider = FakeSmsProvider()
    provider.queue_error(TransientProviderError("timeout"))
    with pytest.raises(TransientProviderError):
        provider.send(to=TO, from_number=FROM, body=MessageBody("hi"))
    result = provider.send(to=TO, from_number=FROM, body=MessageBody("hi"))
    assert result.provider_sid
    assert len(provider.sent) == 1
