"""Application settings. Secrets and environment-specific values come exclusively from
environment variables (prefix ``SMS_``), optionally via a local ``.env`` file."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from sms.config.logging import resolve_log_level
from sms.domain.errors import InvalidMessageBodyError
from sms.domain.model.body import Encoding, MessageBody
from sms.domain.model.phone import US_COUNTRY_CODE, PhoneNumber
from sms.domain.model.quiet_hours import QuietHoursPolicy

# Bounds the request schema enforces, repeated here because the boot-time template check has to
# render the worst case the route can actually produce.
MAX_CODE_LENGTH = 10
MAX_EXPIRY_MINUTES = 1440


class QuietHoursSetting(BaseModel):
    """Override for one country's sending window. ``blocked_weekdays`` uses
    ``datetime.weekday()`` numbering (Monday 0 … Sunday 6)."""

    start_hour: int
    end_hour: int
    blocked_weekdays: list[int] = []

    @model_validator(mode="after")
    def _validate_against_the_domain_rules(self) -> Self:
        # Build the policy eagerly so a bad override fails at settings load, naming the env
        # var, instead of at composition time with a bare ValueError from the domain.
        self.to_policy()
        return self

    def to_policy(self) -> QuietHoursPolicy:
        return QuietHoursPolicy(
            start_hour=self.start_hour,
            end_hour=self.end_hour,
            blocked_weekdays=frozenset(self.blocked_weekdays),
        )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SMS_", env_file=".env", extra="ignore")

    database_url: str
    redis_url: str
    log_level: str = "INFO"

    # Auth: map of calling-service name -> API key (env: SMS_API_KEYS='{"billing":"secret"}').
    api_keys: dict[str, str]

    # Configured sender numbers (E.164). No rotation or pooling: a request either names one of
    # these or gets the default below.
    from_numbers: list[str]
    default_from_number: str

    # Price charged per segment, used for the estimated cost persisted with each message.
    price_per_segment_usd: Decimal
    # Per-country price overrides, keyed by E.164 calling code (env:
    # SMS_PRICE_PER_SEGMENT_USD_BY_COUNTRY='{"55":"0.03"}'). Falls back to the value above.
    price_per_segment_usd_by_country: dict[int, Decimal] = {}

    # Destination countries this gateway may send to, by E.164 calling code (1 = US/NANP,
    # 55 = Brazil). Default keeps the gateway US-only; adding Brazil is an env change
    # (SMS_ALLOWED_COUNTRY_CODES='[1,55]'), not a deploy.
    allowed_country_codes: list[int] = [US_COUNTRY_CODE]
    # Quiet-hours overrides by calling code. The defaults (US 8-21; Brazil 9-22 with Sundays
    # closed) live in the domain with their rationale; this only overrides them, e.g.
    # SMS_QUIET_HOURS_OVERRIDES='{"55":{"start_hour":9,"end_hour":22,"blocked_weekdays":[]}}'
    # to allow Brazilian Sundays.
    quiet_hours_overrides: dict[int, QuietHoursSetting] = {}

    # Body of the one-time-code message, composed by this gateway rather than sent by the
    # caller — which is the property that makes the consent exemption safe (D-032). Two
    # placeholders, both required: {code} and {minutes}.
    #
    # No default, on purpose. A default here would be some other company's brand name going out
    # over a channel the carrier inspects, and it would go out silently. Since the route needs
    # no flag to be reachable, any deployment can receive a verification request, so any
    # deployment has to have said what its message reads.
    verification_template: str | None = None
    # Per-destination ceiling for verifications. A ceiling tighter than a typical login limiter
    # would fire on legitimate traffic instead of abuse.
    verification_max_per_10_min: int = 5
    verification_max_per_hour: int = 15

    # Which SmsProvider implementation to wire: "fake" (dev/tests), "twilio" or "aws".
    provider: Literal["fake", "twilio", "aws"] = "fake"
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_timeout_seconds: float = 10.0
    # Public URL of POST /webhooks/twilio/status; when set, sent as status_callback so Twilio
    # delivers its delivery reports there.
    twilio_status_callback_url: str | None = None
    # Public scheme+host of this API as Twilio sees it (e.g. https://sms.example.com). Used to
    # rebuild the signed URL for X-Twilio-Signature validation behind a proxy (D-017); when
    # unset, the request URL is used as-is.
    public_base_url: str | None = None

    # AWS End User Messaging (provider="aws"). Credentials are never configured here: boto3
    # resolves them from the environment/role, which is the whole point of running on AWS.
    aws_region: str | None = None
    # Delivery events are only emitted for sends that name a configuration set.
    aws_configuration_set: str | None = None
    aws_timeout_seconds: float = 10.0
    # Optional E.164 -> PhoneNumberId/ARN overrides. Empty means "send the E.164 itself as the
    # OriginationIdentity", which the API accepts.
    aws_origination_identities: dict[str, str] = {}
    # Queues fed by the SNS topics (delivery events / inbound). Only the events consumer
    # process needs these.
    aws_dlr_queue_url: str | None = None
    aws_inbound_queue_url: str | None = None
    aws_sqs_wait_time_seconds: int = 20

    # Throughput budget (message parts per second) per sender number. The default applies to
    # any number without an explicit override, and the real value comes from the provider:
    # a Twilio 10DLC campaign, or the AWS number type (a toll-free number averages 3 MPS).
    default_mps: int = 4
    mps_overrides: dict[str, int] = {}

    # Max Celery retries for transient provider errors before a message is failed.
    dispatch_max_retries: int = 5

    # Retention: message bodies (outbound and inbound) are nulled after this many days.
    body_retention_days: int = 30

    # Keyword auto-replies (HELP/START), sent through our own pipeline. Disabled by default:
    # Twilio's default opt-out handling already answers these keywords itself (D-018). Enable
    # only if the Twilio side was customized (Advanced Opt-Out) to not reply.
    keyword_auto_replies_enabled: bool = False
    help_reply_text: str = (
        "Msgs from your account provider. For support contact your account manager. "
        "Reply STOP to unsubscribe."
    )
    start_reply_text: str = (
        "You are re-subscribed to account messages. Reply HELP for help, STOP to unsubscribe."
    )

    # Maintenance sweep thresholds (seconds).
    sweep_stuck_sending_after_seconds: int = 600
    sweep_requeue_queued_after_seconds: int = 300

    # Observability (D-028): metrics ride on the existing log events as CloudWatch EMF lines on
    # stdout. Enabled by default — a detector that has to be switched on reintroduces exactly
    # the silence it exists to remove, and outside CloudWatch the whole cost is a few extra
    # fields on lines that were already being written.
    metrics_enabled: bool = True
    metrics_namespace: str = "SmsGateway"

    @model_validator(mode="after")
    def _validate_from_numbers(self) -> Self:
        if not self.from_numbers:
            raise ValueError("SMS_FROM_NUMBERS must list at least one sender number")
        for raw in self.from_numbers:
            normalized = PhoneNumber.parse(raw)  # raises with a clear message when invalid
            if normalized.value != raw:
                raise ValueError(f"SMS_FROM_NUMBERS entries must be E.164, got {raw!r}")
        if self.default_from_number not in self.from_numbers:
            raise ValueError("SMS_DEFAULT_FROM_NUMBER must be one of SMS_FROM_NUMBERS")
        return self

    @model_validator(mode="after")
    def _validate_allowed_country_codes(self) -> Self:
        if not self.allowed_country_codes:
            raise ValueError("SMS_ALLOWED_COUNTRY_CODES must list at least one calling code")
        # SMS_PRICE_PER_SEGMENT_USD is the US price, so every other country needs its own or
        # its messages are silently persisted at the US rate — Brazil costs ~4x, and the error
        # would only ever surface as an understated ledger.
        missing = sorted(
            code
            for code in self.allowed_country_codes
            if code != US_COUNTRY_CODE and code not in self.price_per_segment_usd_by_country
        )
        if missing:
            raise ValueError(
                "SMS_PRICE_PER_SEGMENT_USD_BY_COUNTRY is missing an entry for every non-US "
                f"country in SMS_ALLOWED_COUNTRY_CODES: {missing}"
            )
        return self

    @model_validator(mode="after")
    def _validate_twilio_credentials(self) -> Self:
        if self.provider == "twilio" and not (self.twilio_account_sid and self.twilio_auth_token):
            raise ValueError(
                "SMS_PROVIDER=twilio requires SMS_TWILIO_ACCOUNT_SID and SMS_TWILIO_AUTH_TOKEN"
            )
        return self

    @model_validator(mode="after")
    def _validate_verification_template(self) -> Self:
        """Refuse to boot on a template that would cost money or fail at send time.

        Three failures this catches, all of them silent otherwise. A missing placeholder sends a
        message with no code in it. An accented character switches the encoding to UCS-2 and
        halves the segment, doubling the bill of *every* one-time code — the trap D-026 already
        flagged for Portuguese templates. And a template that renders past one segment does the
        same by length rather than by encoding.

        The check renders the worst case the route can produce — the longest code and the
        longest expiry the request schema admits — because a template that fits "10 minutes" and
        not "1440 minutes" fails on a Tuesday, in production, for one flow.
        """
        template = self.verification_template
        if template is None:
            raise ValueError(
                "SMS_VERIFICATION_TEMPLATE is required: this gateway composes the one-time-code "
                "message itself, and there is no safe default for the brand it names"
            )
        for placeholder in ("{code}", "{minutes}"):
            if placeholder not in template:
                raise ValueError(f"SMS_VERIFICATION_TEMPLATE must contain {placeholder}")

        # Everything below has to come back as ValueError: pydantic converts that into a
        # ValidationError naming the setting, and converts nothing else. A KeyError from an
        # unknown placeholder, or the domain's own rejection of an over-long body, would
        # otherwise kill every process at boot with a bare traceback — the opposite of the
        # legible refusal this validator exists to give.
        try:
            rendered = template.format(code="0" * MAX_CODE_LENGTH, minutes=MAX_EXPIRY_MINUTES)
        except (KeyError, IndexError) as exc:
            raise ValueError(
                f"SMS_VERIFICATION_TEMPLATE has a placeholder this gateway does not fill: {exc}. "
                "Only {code} and {minutes} are substituted"
            ) from exc
        try:
            segments = MessageBody(rendered).segments
        except InvalidMessageBodyError as exc:
            raise ValueError(
                f"SMS_VERIFICATION_TEMPLATE does not render a valid body: {exc}"
            ) from exc
        if segments.encoding is not Encoding.GSM7:
            raise ValueError(
                "SMS_VERIFICATION_TEMPLATE must stay in the GSM-7 alphabet: one accented or "
                "otherwise non-GSM character halves the segment size and doubles the cost of "
                f"every code sent (got {segments.encoding.value})"
            )
        if segments.segment_count > 1:
            raise ValueError(
                "SMS_VERIFICATION_TEMPLATE must render into a single segment at its longest "
                f"substitution ({len(rendered)} characters, {segments.segment_count} segments)"
            )
        return self

    @model_validator(mode="after")
    def _validate_verification_limits(self) -> Self:
        if self.verification_max_per_10_min < 1 or self.verification_max_per_hour < 1:
            raise ValueError("SMS_VERIFICATION_MAX_* must be at least 1")
        if self.verification_max_per_hour < self.verification_max_per_10_min:
            raise ValueError(
                "SMS_VERIFICATION_MAX_PER_HOUR below SMS_VERIFICATION_MAX_PER_10_MIN makes the "
                "short window unreachable, which is not a configuration anyone means"
            )
        return self

    @model_validator(mode="after")
    def _validate_metrics_log_level(self) -> Self:
        # structlog's filtering bound logger drops an event *before* any processor runs, so a
        # level above INFO does not merely quieten the logs — it silently stops every metric
        # derived from an INFO event, SweepRuns among them. And the absence of SweepRuns *is*
        # the dead-beat alarm, so raising the log level would fire that alarm on a perfectly
        # healthy system and teach whoever is on call to ignore it. Refuse to boot instead,
        # naming both variables (the D-026(e) precedent).
        if self.metrics_enabled and resolve_log_level(self.log_level) > logging.INFO:
            raise ValueError(
                f"SMS_LOG_LEVEL={self.log_level!r} silences the INFO events the metrics are "
                "derived from, including the SweepRuns beat heartbeat whose absence is the "
                "dead-beat alarm. Use INFO or DEBUG, or set SMS_METRICS_ENABLED=false to "
                "accept losing the alarms."
            )
        return self

    @model_validator(mode="after")
    def _validate_aws_settings(self) -> Self:
        if self.provider == "aws" and not (self.aws_region and self.aws_configuration_set):
            raise ValueError(
                "SMS_PROVIDER=aws requires SMS_AWS_REGION and SMS_AWS_CONFIGURATION_SET"
            )
        return self


def load_settings() -> Settings:
    """Build Settings from the environment. Single entrypoint for the no-args construction:
    pydantic's dataclass_transform makes mypy demand every field as kwargs, but required
    fields legitimately come from env vars here — hence the one justified ignore."""
    return Settings()  # type: ignore[call-arg]
