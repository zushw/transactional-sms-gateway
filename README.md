# SMS Gateway

An HTTP API that sends transactional SMS (one-time codes, confirmations, alerts) on behalf of other
backend services. Delivery is asynchronous, through a provider chosen by configuration: AWS End User
Messaging, Twilio, or a fake one for development and tests.

**Stack:** Python 3.12, FastAPI, Celery, PostgreSQL, Redis, SQLAlchemy, Alembic, boto3, Twilio,
CloudFormation, Docker.

## Why it exists

Sending one SMS is a single provider call. Sending them responsibly is not: consent has to be
recorded before the send and honoured after a STOP, messages have to wait out quiet hours, a retried
request must not bill twice, and a crash in the middle of a send must not repeat it. This service
keeps those rules in one place, so the applications that need SMS only call an endpoint.

What is worth reading in the code:

- **Idempotent sends** — unique key plus payload fingerprint; concurrent duplicates are settled by
  the database constraint.
- **No blind resend** — `sending` is committed before the provider call, and a message without a
  provider id is left for reconciliation instead of being sent again.
- **Swappable providers** — the domain depends on a port; import contracts keep SDKs in their adapters.
- **One-time codes without prior consent**, safely: the gateway composes the body, and a revoked
  number stays blocked.

## Architecture

Ports & adapters. The domain (`src/sms/domain/`) holds the pure rules — E.164 numbers, GSM-7/UCS-2
segmentation, the delivery state machine, consent, quiet hours — and declares ports
(`typing.Protocol`) for the provider, persistence, queue, rate limiter and clock. Use cases
(`application/`) orchestrate domain + ports. Adapters (`adapters/`) implement the ports: FastAPI at
the HTTP edge, Celery in the worker, SQLAlchemy/Postgres for persistence, and Twilio, AWS End User
Messaging or a fake as the provider.

Delivery reports and inbound messages arrive by webhook (Twilio) or through a dedicated SQS
consumer (AWS); either way they are translated into neutral types before reaching a use case.
Wiring is manual, in a single composition root (`config/`).

![How a message goes out and how its status comes back](docs/diagrams/overview.svg)

Flow by flow: [accepting a send](docs/diagrams/README.md#accepting-a-send) ·
[delivering it](docs/diagrams/README.md#delivering) ·
[delivery reports](docs/diagrams/README.md#delivery-reports) ·
[life of a message](docs/diagrams/README.md#life-of-a-message) ·
[consent](docs/diagrams/README.md#consent) ·
[one-time codes](docs/diagrams/README.md#one-time-codes).

Detailed design in [docs/design.md](docs/design.md); the reasoning behind every choice, including
the AWS provider and the country scope, in [docs/decisions.md](docs/decisions.md); what is built,
what is validated against real provider traffic and what is planned, in
[docs/roadmap.md](docs/roadmap.md).

## Run it in 5 minutes

Prerequisites: Docker. For local development: [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env
docker compose up --build     # API on http://localhost:8000, worker, beat, Postgres and Redis
curl http://localhost:8000/health
curl http://localhost:8000/ready
```

Interactive OpenAPI at http://localhost:8000/docs.

With `SMS_PROVIDER=aws`, add the events consumer: `docker compose --profile aws up`.

## Endpoints

| Endpoint | Auth | Description |
|---|---|---|
| `POST /v1/messages` | API key | accepts a send (202; 200 on idempotent replay; 400/401/409/422) |
| `GET /v1/messages/{id}` | API key | full status, including provider SID and carrier error code |
| `POST /v1/verifications` | API key | sends a one-time code without prior consent; body composed here (202/200; 400/401/409/422/429/503) |
| `POST /v1/consents` | API key | records consent (append-only auditable trail) |
| `DELETE /v1/consents/{phone}` | API key | revokes immediately and cancels pending messages |
| `GET /v1/consents/{phone}` | API key | current status (`granted`/`revoked`/`none`) and, with `?include_trail=true`, the trail |
| `POST /webhooks/twilio/status` | Twilio signature | delivery report — drives the state machine |
| `POST /webhooks/twilio/inbound` | Twilio signature | STOP/HELP/START keywords (D-018) |
| `GET /health` / `GET /ready` | — | probes (ready checks Postgres and Redis) |

Keywords (case-insensitive, exact match after trimming): STOP/STOPALL/UNSUBSCRIBE/CANCEL/END/QUIT
revoke consent immediately and cancel pending messages; START/UNSTOP/YES re-grant; HELP/INFO can
produce an auto-reply (off by default — the provider answers on its own; see
[docs/decisions.md](docs/decisions.md) D-018/D-020). Portuguese equivalents are recognized too, as
defensive preparation (D-026). Anything that is not a keyword is archived for auditing only.

## Development

```bash
make setup        # uv sync
make test-unit    # domain + architecture tests (no Docker)
make test         # full suite with coverage (requires a running Docker)
make lint typecheck
make lint-infra   # cfn-lint over the CloudFormation templates in deploy/ (offline)
make audit        # CVE audit of the dependencies that ship
```

`make test` enforces a coverage floor (90%, currently at ~92%) over the full suite. `make
test-unit` deliberately skips coverage: the threshold is calibrated for the full suite and the
unit subset would fail it for the wrong reason. CI runs both, plus the audit on a weekly schedule.

On Windows, run the API and worker through Docker (Celery has no native Windows support); the
tests run on the host with Docker Desktop active.

## Environment variables

Prefix `SMS_`. Copy `.env.example` to `.env` (never committed).

| Variable | Required | Description |
|---|---|---|
| `SMS_DATABASE_URL` | yes | `postgresql+psycopg://user:pass@host:5432/db` |
| `SMS_REDIS_URL` | yes | `redis://host:6379/0` |
| `SMS_API_KEYS` | yes | JSON `{"service": "key"}` — internal service auth (`X-API-Key`). One key per consuming service: the name is what `messages.requester` and `consent_events.actor` record. Keys carry **no scope** — see D-033 (API keys carry no scope, and that is an accepted risk while every caller is trusted). The boot refuses an empty value, a value shared by two services, and a name under the reserved `system:` prefix |
| `SMS_FROM_NUMBERS` | yes | JSON list of sender numbers in E.164 |
| `SMS_DEFAULT_FROM_NUMBER` | yes | sender used when the request does not pick one |
| `SMS_PRICE_PER_SEGMENT_USD` | yes | per-segment price used for the estimated cost |
| `SMS_PROVIDER` | no (fake) | `fake` (dev/tests), `twilio` or `aws` |
| `SMS_ALLOWED_COUNTRY_CODES` | no (`[1]`) | destination calling codes served; `[1,55]` adds Brazil (D-026) |
| `SMS_VERIFICATION_TEMPLATE` | **yes** | body of the one-time code, composed here and not by the caller. Needs `{code}` and `{minutes}`, must stay GSM-7 and render into one segment at its longest substitution — the boot refuses otherwise, in **every** process (D-032) |
| `SMS_VERIFICATION_MAX_PER_10_MIN` | no (5) | per-destination ceiling for verifications, short window |
| `SMS_VERIFICATION_MAX_PER_HOUR` | no (15) | per-destination ceiling for verifications, long window |
| `SMS_PRICE_PER_SEGMENT_USD_BY_COUNTRY` | yes for non-US | JSON `{"55":"0.03"}` — required for every allowed non-US country |
| `SMS_QUIET_HOURS_OVERRIDES` | no | per-country window override; defaults are US 8–21, BR 9–22 with Sundays closed |
| `SMS_DISPATCH_MAX_RETRIES` | no (5) | retries on transient provider errors |
| `SMS_AWS_REGION`, `SMS_AWS_CONFIGURATION_SET` | yes, if `aws` | region and configuration set (without it no delivery report ever arrives) |
| `SMS_AWS_DLR_QUEUE_URL`, `SMS_AWS_INBOUND_QUEUE_URL` | events consumer only | SQS queues fed by the SNS topics |
| `SMS_AWS_ORIGINATION_IDENTITIES` | no | JSON E.164 → `PhoneNumberId`/ARN; empty sends the E.164 itself |
| `SMS_AWS_TIMEOUT_SECONDS` | no (10) | connect/read timeout for AWS calls |
| `SMS_AWS_SQS_WAIT_TIME_SECONDS` | no (20) | SQS long-polling wait |
| `SMS_TWILIO_ACCOUNT_SID` / `SMS_TWILIO_AUTH_TOKEN` | yes, if `twilio` | account credentials |
| `SMS_TWILIO_TIMEOUT_SECONDS` | no (10) | explicit timeout on every Twilio call |
| `SMS_TWILIO_STATUS_CALLBACK_URL` | no | public URL of the delivery-report webhook |
| `SMS_PUBLIC_BASE_URL` | no | public base for validating `X-Twilio-Signature` behind a proxy |
| `SMS_KEYWORD_AUTO_REPLIES_ENABLED` | no (false) | our own replies to HELP/START (see D-018) |
| `SMS_HELP_REPLY_TEXT` / `SMS_START_REPLY_TEXT` | no | auto-reply texts |
| `SMS_DEFAULT_MPS` | no (4) | message parts per second per sender number (the real value comes from the provider) |
| `SMS_MPS_OVERRIDES` | no | JSON `{number: mps}` for specific numbers |
| `SMS_BODY_RETENTION_DAYS` | no (30) | message body retention |
| `SMS_SWEEP_STUCK_SENDING_AFTER_SECONDS` | no (600) | age at which a stalled `sending` message is failed |
| `SMS_SWEEP_REQUEUE_QUEUED_AFTER_SECONDS` | no (300) | age at which an orphaned `queued` message is re-enqueued |
| `SMS_LOG_LEVEL` | no (INFO) | log level (structured JSON via structlog); above INFO the settings refuse to boot while metrics are enabled — it would silence them |
| `SMS_METRICS_ENABLED` | no (true) | emit CloudWatch EMF metrics on stdout (D-028) |
| `SMS_METRICS_NAMESPACE` | no (`SmsGateway`) | CloudWatch namespace for those metrics |

Sending requires registered consent for the destination number — `make seed` registers the demo
number, or register through the API:

```bash
make seed   # or:
curl -s -X POST http://localhost:8000/v1/consents \
  -H "X-API-Key: dev-key" -H "Content-Type: application/json" \
  -d '{"phone_number": "+14155552671", "consent_text": "I agree to receive OTP codes"}'

curl -s -X POST http://localhost:8000/v1/messages \
  -H "X-API-Key: dev-key" -H "Idempotency-Key: demo-1" -H "Content-Type: application/json" \
  -d '{"to": "+14155552671", "body": "Your code is 123456", "urgent": true}'
```

Repeating the POST with the same `Idempotency-Key` and the same payload returns `200` with the
original result (no new send); a different payload returns `409`. Opt-out:
`DELETE /v1/consents/{phone}` — revokes immediately and cancels pending messages. To read the
state instead of changing it:

```bash
curl -s "http://localhost:8000/v1/consents/%2B14155552671?include_trail=true"   -H "X-API-Key: dev-key"
```

A number with no trail answers `200` with `status: "none"` — never `404`. The trail is metadata
only, capped at 50 newest-first with `truncated: true` when older events were hidden, and the
lookup does **not** replace handling `422` on send: consent can be revoked in between.

`POST /v1/consents` also takes three optional fields recording **who** consented, as opposed to
which service reported it — `subject_ref` (an identifier in the caller's own namespace, opaque
here), `subject_ip` and `subject_user_agent` (D-030 — the consent trail records who consented,
alongside which service reported it). Omit them when there is no subject to name; consent granted
by an SMS keyword has none — and an explicit `null` is accepted exactly like an absent key, so a
caller that always sends all three keys may keep doing so. Two things worth knowing before
integrating: `subject_ip` is **validated** as a single IPv4/IPv6 address — an `X-Forwarded-For`
chain is rejected at any length, and an IPv4-mapped address is stored unmapped — and every
rejection is `400` `validation_error`, never a truncated value.

```bash
curl -s -X POST http://localhost:8000/v1/consents \
  -H "X-API-Key: dev-key" -H "Content-Type: application/json" \
  -d '{"phone_number": "+14155552671", "consent_text": "I agree to receive OTP codes",
       "subject_ref": "user:12345", "subject_ip": "203.0.113.7",
       "subject_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}'
```

## Migrations

```bash
make migrate                                    # apply (alembic upgrade head)
uv run alembic revision -m "describe_the_change" # create an EMPTY revision
```

Migrations are hand-written (autogenerate is a draft at best) and need a working `downgrade`.
Review indexes and constraints explicitly.

## Privacy

Phone numbers are PII and are masked to `+1******1234` everywhere they are logged. Two mechanisms
are needed, because they cover different loggers:

- a **structlog processor** masks every field of the application's own JSON events, at any depth;
- a **stdlib `logging` filter** masks records structlog never sees — notably uvicorn's access log,
  which writes the request path. `DELETE /v1/consents/{phone}` carries the number in that path,
  percent-encoded, so this is the opt-out route and the one that matters most.
  `GET /v1/consents/{phone}` carries it the same way and adds a query string after it, which is
  its own test — a pattern anchored to the end of the value would stop matching there.

A message body never appears in an INFO-level log. Bodies are deleted from the database after 30
days (the retention job); metadata and status remain. Error payloads returned to callers are
masked too.

## Observability

Metrics ride on the JSON log lines as CloudWatch EMF, emitted by every process (D-028) — there is
no `/metrics` endpoint, because three of the four processes serve no HTTP. Dispatch outcomes,
delivery-report handling, the beat's heartbeat and HTTP latency are covered; the full list is in
[docs/design.md](docs/design.md#observability) and the alarm definitions built on them in
[docs/deploy-checklist.md](docs/deploy-checklist.md) §6.

Two things to know before changing logging:

- A log event named in `src/sms/config/metrics.py` is part of the monitoring contract. Renaming it
  silently removes a metric — the tests that drive those code paths are what catch it.
- `SMS_LOG_LEVEL` above INFO would drop the events the metrics derive from before the processor
  runs, disabling the alarms quietly. The settings refuse to boot on that combination.

## Limits

- API keys carry no scope: whoever holds one can call every route (D-033).
- US numbers are served by default; Brazil is configurable and one-way (no inbound STOP).
- The application runtime (containers, network, secrets) is not codified; `deploy/` covers the
  messaging path, the alarms and the IAM policies.
- There is no message search endpoint and no admin interface.
- What has and has not been observed against real providers is listed in
  [docs/roadmap.md](docs/roadmap.md) §3.

## Deploy

The AWS surroundings the gateway needs — configuration set, SNS topics, SQS queues and their
policies, the alarms, the IAM policies — are CloudFormation templates in [deploy/](deploy/), with
the commands and the troubleshooting in [deploy/README.md](deploy/README.md). `make lint-infra`
validates them offline and runs in CI; applying them needs an admin identity (D-029).

The toll-free number is deliberately not one of those resources: releasing one is permanent and
its registration takes up to 15 business days, so no `delete-stack` can reach it.

Full checklist — provider provisioning, compliance, security, operations, rollback — in
[docs/deploy-checklist.md](docs/deploy-checklist.md).

## ⚠️ Compliance (read before production use)

This code implements the mechanics of consent, opt-out (STOP), quiet hours and help keywords, but
**that does not constitute legal compliance**. TCPA and CTIA Messaging Principles compliance, and
number registration (toll-free on AWS, or 10DLC brand + campaign in the TCR), require their own
legal review and operational process — the responsibility of the team operating the system, not of
this code.

## License

[MIT](LICENSE).
