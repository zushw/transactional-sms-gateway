# Design — transactional SMS gateway

Living document: it describes the system as it stands today and is updated whenever a change
alters it. The *why* behind each choice is in [decisions.md](decisions.md), and the main flows are drawn in
[diagrams/](diagrams/README.md).

## Overview

An internal HTTP API (FastAPI) that accepts transactional SMS requests from authenticated
services (D-001), validates and persists them in < 200ms (p95), and delivers asynchronously via
Celery/Redis. The provider sits behind a single port and is chosen by configuration: Twilio,
AWS End User Messaging, or a fake for development and tests. A per-message state machine is fed
by provider delivery reports; inbound is processed only for keywords (STOP/HELP/START); consent
is a precondition for sending (D-003) with an append-only trail; a quiet-hours window applies in
the recipient's timezone with holding rather than rejection (D-002); GSM-7/UCS-2 segmentation
yields an estimated cost.

Destination scope is configuration, not code: the gateway ships US-only and Brazil can be enabled
with an environment change (D-026). Quiet hours and per-segment price are resolved per destination
country.

## Architecture: ports & adapters

```
src/sms/
  domain/           pure rules (model/, ports/, errors.py) — no I/O, no framework (D-005)
  application/      use cases — orchestrate domain + ports, framework-free
  adapters/
    inbound/http        FastAPI (routers, schemas, auth, errors, request_id)
    inbound/worker      Celery tasks + beat
    inbound/aws_events  SQS long-polling consumer for AWS events (D-021)
    outbound/twilio     TwilioSmsProvider, event parsing, FakeSmsProvider
    outbound/aws        AwsSmsProvider and event parsing
    outbound/persistence SQLAlchemy (models, mappers, repositories, UoW)
    outbound/queue      Celery send/event queues
    outbound/redis_     token-bucket rate limiter
  config/           settings (pydantic-settings) + composition root + logging + metrics
```

Import contracts are enforced by import-linter (in CI and as a `tests/unit` test): the domain
imports no infrastructure; the application imports neither frameworks nor adapters. Provider SDKs
(`twilio`, `boto3`, `botocore`) are confined to their adapters.

Wiring is manual, in a single composition root (`config/`).

## Processes

Four processes run in production; only the first three are needed with Twilio. The API, worker and
beat are provider-agnostic — every send goes through the worker regardless of provider. Only the
*event* path differs, and the fourth process is where AWS's half of it lives.

| Process | Command | Role | Provider |
|---|---|---|---|
| API | `uvicorn --factory sms.adapters.inbound.http.app:create_app` | accept sends and consents | any |
| | | receive Twilio webhooks | Twilio |
| Worker | `celery -A sms.adapters.inbound.worker.main worker -Q send,events` | dispatch (queue `send`) | any |
| | | process events (queue `events`) | Twilio |
| Beat | `celery -A sms.adapters.inbound.worker.main beat` | release held, sweeper, retention purge — **exactly one** | any |
| Events consumer | `python -m sms.adapters.inbound.aws_events` | process delivery reports and inbound from SQS (D-021) | AWS |

With `SMS_PROVIDER=aws` the Celery `events` queue simply stays empty; the worker is still required
for dispatch.

### The two event paths

```
send (identical either way)
  API → Redis (queue 'send') → worker → SmsProvider.send() → Twilio | AWS

events
  Twilio: provider → POST /webhooks/twilio/* → validate signature
                   → Redis (queue 'events') → worker → use case
  AWS:    config set → SNS topic → SQS queue → events consumer → use case
```

The asymmetry is not that AWS needs less work done, but that the durable buffer moves outside the
process. Three roles exist on both sides and it helps to keep them apart:

| Role | Twilio | AWS |
|---|---|---|
| Transport from provider to buffer | HTTP POST to our endpoint | config set → SNS topic |
| Durable buffer | Redis (Celery `events` queue) | SQS queue |
| Process running the logic | Celery worker | events consumer |

SNS is a pub/sub router, not a buffer: it publishes and forgets, which is why its HTTPS delivery
has a one-hour total retry window (the reason D-021 chose SQS over it). It is in the path because
a configuration set cannot publish to SQS directly — its destinations are SNS, Data Firehose or
CloudWatch Logs. SQS is what holds the message, so Celery would add a second durable buffer in
series for no gain; the consumer therefore calls the use cases inline and deletes from SQS only
after the commit.

Either way, events are translated into neutral types before reaching a use case, which knows no
provider field names. Both paths converge on the same `ProcessStatusEvent` and
`ProcessInboundMessage`.

## State machine

```
held ──────────┐
  │            ▼
  │→ canceled  queued → sending → sent → delivered
       ▲         │        │         ├──→ undelivered
       └─────────┘        └→ failed ┘
```

| From | To | Trigger |
|---|---|---|
| held | queued | the quiet-hours window opened (beat) |
| held, queued | canceled | consent revoked before sending |
| queued | sending | worker started the dispatch (committed **before** the provider call) |
| sending | queued | transient provider error: re-queued for retry (D-012) |
| sending | sent | provider accepted; SID persisted in the same commit |
| sending | failed | permanent error, or transient with retries exhausted |
| sent | delivered / undelivered / failed | delivery report |

Terminal: delivered, undelivered, failed, canceled. Ranks: held/queued=0, sending=1, sent=2,
terminal=3. A duplicate or retroactive delivery report is ignored and recorded
(`provider_status_events` stores every event with an `applied` flag). A report arriving before the
SID is persisted: the lookup fails and the event is retried shortly (a Celery countdown on Twilio,
a short visibility timeout on SQS). A `sending` message with no SID is never resent (D-006).

## Flows

**Acceptance (synchronous):** auth → value objects → idempotent replay (D-007/D-013) → destination
country allowed (D-026) → quiet hours (urgent skips; outside → `held` + `scheduled_at`) → consent
gate → commit → enqueue. That order matters: a replay reads a decision already taken, so it must
not be turned into an error by a policy that changed afterwards.

**Dispatch (worker):** re-check consent → rate limiter (D-008/D-015) → `sending` + commit →
provider → `sent`+SID, or transient (exponential backoff + jitter) / permanent (`failed`). A
permanent opt-out error also appends a revocation to the consent trail, in its own transaction
(D-025).

**Beat:** release due `held` messages (every minute); sweep stalled `sending` → `failed`
`reconciliation_required` and orphaned `queued` → re-enqueue (every 5 minutes, D-014); purge
message bodies past retention (daily, 4am UTC).

**Verification (D-032):** the one path that crosses the consent gate without consent. Both checks
read one rule — a `verification` purpose is exempt from *no consent*, never from a revocation —
and the purpose is set by the use case that composed the body, never by a caller field. The
per-destination ceiling is counted in Redis with no fallback: unable to count, the route refuses,
and `VerificationsUnavailable` is what makes that refusal visible rather than a quiet drop in
signups.

**Consent (D-003/D-013/D-025):** gated at acceptance (`consent_required`/`consent_revoked` → 422);
re-checked at dispatch, cancelling anything revoked while it waited; revocation via API, via STOP,
or inferred from a provider opt-out block cancels `held`/`queued` in the same transaction. Channels
are `api`, `sms_keyword` and `provider_block`, which keeps the origin of each revocation legible in
an audit.

## API contract

Single error format: `{code, message, details, request_id}`.

Every `/v1` route authenticates with `X-API-Key`, compared in constant time against every entry of
`SMS_API_KEYS` with no early exit. What the header resolves to is a **service name**, persisted as
`messages.requester` and `consent_events.actor`; no route consults it before answering, because
keys carry no scope (D-033 — API keys carry no scope, and that is an accepted risk while every
caller is trusted). The dispatcher does read it, to exempt this gateway's own keyword auto-replies from
the consent re-check and from the opt-out revocation, so the settings refuse to boot on three key
maps: an empty value (which would authenticate a request sending no header at all), a service name
under the reserved `system:` prefix (which would buy a caller those exemptions), and one key value
shared by two services (which would make `requester` follow dict order).

- `POST /v1/messages` — headers `X-API-Key`, `Idempotency-Key`; body `{to, body, urgent?,
  recipient_timezone?, from_number?}`. 202 (or 200 on replay) with
  `{id, status, scheduled_at?, segments{encoding, count}, estimated_cost_usd}`.
  Errors: 400 validation_error | invalid_phone_number | invalid_message_body | invalid_timezone |
  recipient_timezone_required | unknown_from_number | unsupported_destination_country,
  401 invalid_api_key, 409 idempotency_key_reuse, 422 consent_required | consent_revoked.
- `GET /v1/messages/{id}` — full state, including `provider_error_code`.
- `POST /v1/consents` (201) / `DELETE /v1/consents/{phone}` (204, cancels pending) — append-only
  trail.
- `POST /v1/verifications` (202, or 200 on replay) — headers `X-API-Key`, `Idempotency-Key`;
  body `{to, code, expires_in_minutes, from_number?}`. The **body is composed here** from
  `SMS_VERIFICATION_TEMPLATE`, which is what makes the consent exemption safe: a field on
  `/v1/messages` would have let any key mail any text past the gate (D-032). Exempt from
  `consent_required` and never from `consent_revoked`, at both consent checks. Always urgent, so
  quiet hours never hold it. Errors: 429 `verification_rate_limited` (destination ceiling, with
  `details.retry_after_seconds`), 503 `verification_unavailable` (the ceiling could not be
  counted, so the send was refused rather than allowed unmetered). No `check` counterpart: the
  code is generated by the caller and never stored here.
- `GET /v1/consents/{phone}` (200) — `{phone_number, status, occurred_at, trail}`. `status` is
  `granted` / `revoked` / `none`; a number never seen is `none`, **not** 404, which stays reserved
  for a route or resource that does not exist (D-031). `trail` is present only with
  `?include_trail=true`, holds at most 50 events newest first, and carries metadata alone — `kind`,
  `channel`, `actor`, `occurred_at`, never the consent text or the subject columns. Status and
  trail come from one ordered read, so they cannot contradict each other, and `truncated` says
  when the cap hid older events — the oldest being the original opt-in grant. The read loads four
  columns into a read model rather than rebuilding the write entity, so write invariants are not
  re-checked while reading and the withheld fields are never in the process at all. Every read is
  logged as `consent_read` with the calling service. Reading this does not replace handling 422 at
  send time: a `STOP` needs no warning.
- `POST /webhooks/twilio/status` and `/webhooks/twilio/inbound` — signature validated
  synchronously (403 if invalid), then enqueued with a 204 response. Inbound: deduped by SID; STOP
  revokes consent and cancels pending in the same transaction; START re-grants; HELP/START may
  produce an auto-reply through our own pipeline (behind a flag, D-018); non-keyword bodies are
  only persisted.
- `GET /health`, `GET /ready` (Postgres + Redis).

AWS delivery reports and inbound arrive through the events consumer, not through an HTTP
endpoint — there is no public AWS-facing endpoint to expose (D-021).

## Schema (essentials)

- `messages` — unique `idempotency_key`; indexes on `status`, `to_number`, `created_at`,
  `provider_message_sid`; `request_fingerprint` (sha256) to detect key reuse with a different
  payload; nullable `body` (30-day retention).
- `consent_events` — append-only; current status = latest event per number, resolved by an index
  on `(phone_number, occurred_at, created_at)` — `created_at` breaks ties when two events share an
  `occurred_at`. No materialized current-status table. `actor` says which **service** reported the
  event; `subject_ref`, `subject_ip` and `subject_user_agent` say **who** consented, are nullable
  (keyword consent has no subject). `subject_ref` and `subject_user_agent` are opaque — stored,
  never parsed; `subject_ip` is validated at the HTTP edge as a single IP address and stored
  canonicalised — IPv4-mapped unmapped — because an address has a universal format and a value
  that is not one would never be caught downstream (D-030). An explicit `null` on any of the
  three is accepted like an absent key. None
  of the three is ever logged: the masking processor covers E.164 numbers and nothing else. This
  table is never purged, unlike message bodies.
- `provider_status_events` — every delivery report received, with an `applied` flag, a `provider`
  column and the raw `<Code>/<Reason>` diagnostic (D-023).
- `inbound_messages` — unique `provider_sid` (webhook/queue dedupe), `provider` column, body under
  the same retention.

## Segmentation

GSM-7 (basic + extended table; an extended char costs 2 septets): 160 chars in a single segment,
153 per segment when concatenated. Any character outside the table → UCS-2 (UTF-16 units): 70 / 67.
Estimated cost = segments × the per-segment price for the destination country (Decimal).

## Observability

Logs are JSON on stdout, with `request_id` bound to every line of a request and phone numbers
masked by two mechanisms (see [README](../README.md#privacy)). Metrics ride on those same log
events as CloudWatch EMF (D-028): a structlog processor matches the event name against a table in
`config/metrics.py` and attaches the `_aws` envelope to the line that produced it. No use case
knows metrics exist, and there is no `/metrics` endpoint — three of the four processes serve no
HTTP.

| Metric | Dimensions | Source event |
|---|---|---|
| `DispatchOutcomes` | provider, outcome | the nine `dispatch_*` events, one per `DispatchOutcome` |
| `MessagesRequiringReconciliation` | provider | `message_requires_reconciliation` |
| `StatusEventsUnmatched` | provider | `status_event_unmatched` |
| `StatusEventsNotTerminal` | provider | `status_event_not_terminal` (the R1 diagnostic) |
| `AwsQuotaExhausted` | provider | `aws_quota_exhausted` |
| `AwsStatusUnmapped` | provider | `aws_status_unmapped` |
| `SweepRuns`, `SweepRequeued` | provider | `sweep_completed` |
| `HeldMessagesReleased` | provider | `held_messages_released` |
| `HttpRequests`, `HttpRequestDuration` | route, status / route | `http_request_completed` |

Three properties are load-bearing:

- **`sweep_completed` is emitted on every sweep, including one that found nothing.** `SweepRuns` is
  the beat's heartbeat, and the dead-beat alarm is defined as its absence with CloudWatch's
  `treatMissingData: breaching`. `HeldMessagesReleased` is *not* a heartbeat — it only fires when
  something was due, so it reports traffic.
- **The metrics processor runs before the PII mask**, because it lifts event values into dimensions
  and a dimension is written to the line in clear.
- **HTTP metrics are dimensioned by route template**, never the request path: the opt-out route
  carries the recipient's number in its path. An unmatched request reports `unmatched`, so a caller
  cannot mint series. Probes are not measured.

Because the level filter runs before every processor, a `SMS_LOG_LEVEL` above INFO would disable
the metrics silently; the settings refuse to boot on that combination instead. The alarm
definitions built on all of this are in [deploy-checklist.md](deploy-checklist.md) §6.

## Test strategy

- **Unit (domain, no mocks):** segmentation and encoding at the boundaries, E.164, the state
  machine, keywords, quiet hours across timezones and DST, cost, error classification per provider.
- **Integration (testcontainers + TestClient + FakeSmsProvider):** repositories, idempotency under
  concurrency, webhooks that are duplicated / out of order / badly signed, consent, transient vs.
  permanent errors, retention, held release, Brazilian destinations.
- **Architecture:** import-linter, in CI and as a pytest test.

No test touches the network; a real provider only ever exists behind the `SmsProvider` port.
