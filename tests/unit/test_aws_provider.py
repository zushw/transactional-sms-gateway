"""AwsSmsProvider send path: request shape and the no-SDK-retry guarantee."""

from typing import Any

import pytest
from botocore.exceptions import ConnectTimeoutError, ParamValidationError, ReadTimeoutError

from sms.adapters.outbound.aws.provider import AwsSmsProvider
from sms.domain.errors import PermanentProviderError, TransientProviderError
from sms.domain.model.body import MessageBody
from sms.domain.model.phone import PhoneNumber

TO = PhoneNumber("+14155552671")
FROM = PhoneNumber("+18885551234")
BODY = MessageBody("hello")


class FakeClient:
    def __init__(self, *, response: dict[str, Any] | None = None, error: Exception | None = None):
        self.calls: list[dict[str, Any]] = []
        self._response = response if response is not None else {"MessageId": "aws-message-id"}
        self._error = error

    def send_text_message(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


def _provider(client: FakeClient) -> AwsSmsProvider:
    return AwsSmsProvider(
        region_name="us-east-1",
        configuration_set_name="sms-gateway",
        timeout_seconds=10.0,
        client=client,
    )


def test_send_returns_the_message_id() -> None:
    client = FakeClient()
    result = _provider(client).send(to=TO, from_number=FROM, body=BODY)
    assert result.provider_sid == "aws-message-id"


def test_send_always_names_the_configuration_set() -> None:
    # Without it AWS emits no delivery event at all and the message stays 'sent' forever.
    client = FakeClient()
    _provider(client).send(to=TO, from_number=FROM, body=BODY)
    assert client.calls[0]["ConfigurationSetName"] == "sms-gateway"


def test_send_uses_the_e164_number_as_origination_identity_by_default() -> None:
    client = FakeClient()
    _provider(client).send(to=TO, from_number=FROM, body=BODY)
    call = client.calls[0]
    assert call["OriginationIdentity"] == FROM.value
    assert call["DestinationPhoneNumber"] == TO.value
    assert call["MessageType"] == "TRANSACTIONAL"


def test_send_prefers_a_configured_origination_identity() -> None:
    client = FakeClient()
    provider = AwsSmsProvider(
        region_name="us-east-1",
        configuration_set_name="sms-gateway",
        timeout_seconds=10.0,
        origination_identities={FROM.value: "phone-number-id-abc"},
        client=client,
    )
    provider.send(to=TO, from_number=FROM, body=BODY)
    assert client.calls[0]["OriginationIdentity"] == "phone-number-id-abc"


def test_response_without_message_id_is_transient() -> None:
    client = FakeClient(response={})
    with pytest.raises(TransientProviderError):
        _provider(client).send(to=TO, from_number=FROM, body=BODY)


@pytest.mark.parametrize(
    "error",
    [
        ConnectTimeoutError(endpoint_url="https://sms-voice.us-east-1.amazonaws.com"),
        ReadTimeoutError(endpoint_url="https://sms-voice.us-east-1.amazonaws.com"),
    ],
)
def test_network_errors_are_transient(error: Exception) -> None:
    # A read timeout is ambiguous (the send may have been accepted) but is still retried,
    # accepting the duplicate risk exactly as D-012 does on the Twilio side.
    client = FakeClient(error=error)
    with pytest.raises(TransientProviderError):
        _provider(client).send(to=TO, from_number=FROM, body=BODY)


def test_malformed_request_is_permanent() -> None:
    client = FakeClient(error=ParamValidationError(report="bad parameter"))
    with pytest.raises(PermanentProviderError):
        _provider(client).send(to=TO, from_number=FROM, body=BODY)


def test_sdk_retry_is_disabled() -> None:
    """The single most dangerous default: botocore's standard mode retries read timeouts and
    HTTP 500 *inside* one send() call, duplicating an SMS invisibly to the crash guard (D-006)
    and multiplying with the worker's own retry budget."""
    provider = AwsSmsProvider(
        region_name="us-east-1",
        configuration_set_name="sms-gateway",
        timeout_seconds=10.0,
    )
    config = provider.client_config
    assert config.retries["total_max_attempts"] == 1
    assert config.read_timeout == 10.0
    assert config.connect_timeout == 10.0
