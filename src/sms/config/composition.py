"""Composition root: the single place where concrete adapters are built and wired.

No magic container, no global singletons: ``build_components`` is called once per process
(FastAPI lifespan / Celery worker init) and the resulting object is passed around explicitly.
Use cases are built per call — each gets a fresh UnitOfWork (one transaction scope per request
or task).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from redis import Redis
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from twilio.request_validator import RequestValidator

from sms.adapters.inbound.worker.celery_app import create_celery_app
from sms.adapters.outbound.aws.provider import AwsSmsProvider
from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.adapters.outbound.queue.celery_event_queue import CeleryEventQueue
from sms.adapters.outbound.queue.celery_send_queue import CelerySendQueue
from sms.adapters.outbound.redis_.rate_limiter import (
    RateLimitConfig,
    RedisTokenBucketRateLimiter,
)
from sms.adapters.outbound.redis_.verification_throttle import RedisVerificationThrottle
from sms.adapters.outbound.twilio.fake import FakeSmsProvider
from sms.adapters.outbound.twilio.provider import TwilioSmsProvider
from sms.application.dispatch_message import DispatchMessage
from sms.application.get_consent import GetConsent
from sms.application.get_message import GetMessage
from sms.application.process_inbound_message import (
    InboundConfig,
    ProcessInboundMessage,
)
from sms.application.process_status_event import ProcessStatusEvent
from sms.application.purge_message_bodies import PurgeMessageBodies
from sms.application.register_consent import RegisterConsent
from sms.application.release_held_messages import ReleaseHeldMessages
from sms.application.revoke_consent import RevokeConsent
from sms.application.send_message import SendConfig, SendMessage
from sms.application.send_verification import SendVerification
from sms.application.sweep_stuck_messages import SweepConfig, SweepStuckMessages
from sms.config.settings import Settings
from sms.domain.model.phone import BRAZIL_COUNTRY_CODE, US_COUNTRY_CODE
from sms.domain.model.quiet_hours import (
    BRAZIL_QUIET_HOURS,
    US_QUIET_HOURS,
    QuietHoursPolicy,
)
from sms.domain.ports.provider import SmsProvider


class SystemClock:
    """Production Clock implementation."""

    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True)
class AppComponents:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    redis: Redis
    clock: SystemClock
    sms_provider: SmsProvider
    send_queue: CelerySendQueue
    event_queue: CeleryEventQueue
    send_config: SendConfig
    rate_limiter: RedisTokenBucketRateLimiter
    verification_throttle: RedisVerificationThrottle
    webhook_validator: RequestValidator

    def unit_of_work(self) -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork(self.session_factory)

    def send_message_use_case(self) -> SendMessage:
        return SendMessage(
            uow=self.unit_of_work(),
            clock=self.clock,
            queue=self.send_queue,
            config=self.send_config,
        )

    def dispatch_message_use_case(self) -> DispatchMessage:
        return DispatchMessage(
            uow=self.unit_of_work(),
            clock=self.clock,
            provider=self.sms_provider,
            rate_limiter=self.rate_limiter,
            revoke_consent=self.revoke_consent_use_case(),
            provider_name=self.settings.provider,
        )

    def release_held_messages_use_case(self) -> ReleaseHeldMessages:
        return ReleaseHeldMessages(uow=self.unit_of_work(), clock=self.clock, queue=self.send_queue)

    def get_message_use_case(self) -> GetMessage:
        return GetMessage(uow=self.unit_of_work())

    def process_status_event_use_case(self) -> ProcessStatusEvent:
        return ProcessStatusEvent(uow=self.unit_of_work(), clock=self.clock)

    def process_inbound_message_use_case(self) -> ProcessInboundMessage:
        return ProcessInboundMessage(
            uow=self.unit_of_work(),
            clock=self.clock,
            queue=self.send_queue,
            config=InboundConfig(
                auto_replies_enabled=self.settings.keyword_auto_replies_enabled,
                help_reply_text=self.settings.help_reply_text,
                start_reply_text=self.settings.start_reply_text,
                price_per_segment_usd=self.settings.price_per_segment_usd,
                allowed_country_codes=frozenset(self.settings.allowed_country_codes),
                price_per_segment_usd_by_country=dict(
                    self.settings.price_per_segment_usd_by_country
                ),
            ),
        )

    def send_verification_use_case(self) -> SendVerification:
        # The template is validated at boot, so it cannot be None here; the assertion states
        # that dependency rather than leaving mypy to widen the type into the use case.
        template = self.settings.verification_template
        assert template is not None
        return SendVerification(
            uow=self.unit_of_work(),
            send_message=self.send_message_use_case(),
            throttle=self.verification_throttle,
            template=template,
        )

    def get_consent_use_case(self) -> GetConsent:
        return GetConsent(uow=self.unit_of_work())

    def register_consent_use_case(self) -> RegisterConsent:
        return RegisterConsent(uow=self.unit_of_work(), clock=self.clock)

    def revoke_consent_use_case(self) -> RevokeConsent:
        return RevokeConsent(uow=self.unit_of_work(), clock=self.clock)

    def purge_message_bodies_use_case(self) -> PurgeMessageBodies:
        return PurgeMessageBodies(
            uow=self.unit_of_work(),
            clock=self.clock,
            retention_days=self.settings.body_retention_days,
        )

    def sweep_stuck_messages_use_case(self) -> SweepStuckMessages:
        return SweepStuckMessages(
            uow=self.unit_of_work(),
            clock=self.clock,
            queue=self.send_queue,
            config=SweepConfig(
                stuck_sending_after_seconds=self.settings.sweep_stuck_sending_after_seconds,
                requeue_queued_after_seconds=self.settings.sweep_requeue_queued_after_seconds,
            ),
        )

    def close(self) -> None:
        self.engine.dispose()
        self.redis.close()


def _build_provider(settings: Settings) -> SmsProvider:
    if settings.provider == "twilio":
        if not settings.twilio_account_sid or not settings.twilio_auth_token:
            # Also enforced by the Settings validator; narrows Optional for mypy.
            raise RuntimeError("Twilio credentials missing")
        return TwilioSmsProvider(
            account_sid=settings.twilio_account_sid,
            auth_token=settings.twilio_auth_token,
            timeout_seconds=settings.twilio_timeout_seconds,
            status_callback_url=settings.twilio_status_callback_url,
        )
    if settings.provider == "aws":
        if not settings.aws_region or not settings.aws_configuration_set:
            # Also enforced by the Settings validator; narrows Optional for mypy.
            raise RuntimeError("AWS region/configuration set missing")
        return AwsSmsProvider(
            region_name=settings.aws_region,
            configuration_set_name=settings.aws_configuration_set,
            timeout_seconds=settings.aws_timeout_seconds,
            origination_identities=settings.aws_origination_identities,
        )
    return FakeSmsProvider()


def _quiet_hours_by_country(settings: Settings) -> dict[int, QuietHoursPolicy]:
    """Domain defaults first, environment overrides on top."""
    policies = {
        US_COUNTRY_CODE: US_QUIET_HOURS,
        BRAZIL_COUNTRY_CODE: BRAZIL_QUIET_HOURS,
    }
    policies.update(
        {code: setting.to_policy() for code, setting in settings.quiet_hours_overrides.items()}
    )
    return policies


def build_components(settings: Settings) -> AppComponents:
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    redis = Redis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2)
    clock = SystemClock()
    celery = create_celery_app(settings)
    return AppComponents(
        settings=settings,
        engine=engine,
        session_factory=sessionmaker(bind=engine, expire_on_commit=False),
        redis=redis,
        clock=clock,
        sms_provider=_build_provider(settings),
        send_queue=CelerySendQueue(celery),
        event_queue=CeleryEventQueue(celery),
        send_config=SendConfig(
            from_numbers=tuple(settings.from_numbers),
            default_from_number=settings.default_from_number,
            price_per_segment_usd=settings.price_per_segment_usd,
            allowed_country_codes=frozenset(settings.allowed_country_codes),
            quiet_hours_by_country=_quiet_hours_by_country(settings),
            price_per_segment_usd_by_country=dict(settings.price_per_segment_usd_by_country),
        ),
        rate_limiter=RedisTokenBucketRateLimiter(
            redis,
            RateLimitConfig(
                default_mps=settings.default_mps, per_number_mps=settings.mps_overrides
            ),
            clock,
        ),
        verification_throttle=RedisVerificationThrottle(
            redis,
            max_per_short_window=settings.verification_max_per_10_min,
            max_per_hour=settings.verification_max_per_hour,
        ),
        # Without a Twilio auth token (fake provider in dev) every webhook signature fails
        # closed with 403 — webhooks are only meaningful against the real provider.
        webhook_validator=RequestValidator(settings.twilio_auth_token or ""),
    )
