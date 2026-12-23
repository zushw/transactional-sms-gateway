# Decision log

Append-only record. Each entry states context, decision and consequences. Do not edit past
entries — if a decision is reversed, add a new entry pointing back at the old one. Entries are
numbered in the order they were taken, which is the only chronology this log needs.

## D-001 — Internal services authenticate with a static API key

**Context:** the API is consumed only by internal services; the auth mechanism was out of scope.
**Decision:** an `X-API-Key` header, with a `service → key` map in an environment variable. The
caller's identity is persisted on the message (`requester`) for auditing.
**Consequences:** key rotation is manual (change the env var, redeploy). mTLS/JWT remain an
evolution path if the perimeter changes.

## D-002 — A message outside the 8am–9pm window is held, not rejected

**Context:** TCPA/CTIA restrict sending outside 8am–9pm in the recipient's timezone. Two options:
reject or hold.
**Decision:** hold (status `held` with `scheduled_at`); a periodic job releases it when the window
opens. Messages with `urgent=true` (OTP) bypass the window.
**Consequences:** reintroduces a form of scheduling (beat + sweeper) and creates the "consent
revoked while held" race — mitigated by re-checking consent at dispatch time.

## D-003 — Registered consent is a precondition for sending

**Context:** an opt-out list alone would not do: auditable consent is a requirement.
**Decision:** the send gate is "active consent exists" (the latest event in the trail is
`granted`), not merely "not opted out". The port is therefore a
`ConsentRepository`, not an opt-out list.
**Consequences:** calling services must register consent (`POST /v1/consents`) before the first
send to a number. STOP produces a `revoked` event; START/UNSTOP/YES produces a new `granted`
through the `sms_keyword` channel.

## D-004 — Synchronous SQLAlchemy in both the API and the worker

**Context:** Celery is synchronous; FastAPI accepts sync endpoints (threadpool). Design volume: a few
thousand messages a day.
**Decision:** a single synchronous stack (psycopg 3), with no duplicated async repositories.
**Consequences:** simplicity and one persistence codebase. Revisit if volume grows by orders of
magnitude. pytest-asyncio was dropped from the dependencies since there is no async code to test.

## D-005 — `phonenumbers` and `zoneinfo` are allowed inside the domain

**Context:** the domain must stay pure (no I/O, no framework), but E.164 and timezones are
business rules.
**Decision:** pure-computation libraries (phonenumbers, stdlib zoneinfo) may be imported by the
domain. The forbidden list (enforced by import-linter) is: fastapi, starlette, pydantic,
sqlalchemy, alembic, celery, kombu, redis, twilio, boto3, botocore, httpx, structlog, uvicorn.
**Consequences:** self-validating value objects without reimplementing national numbering plans.

## D-006 — Crash guard: a `sending` message with no SID is never resent

**Context:** Celery is at-least-once. If the worker dies after the provider accepted the message
and before the SID was persisted, a retry would send it twice.
**Decision:** the `sending` state is committed *before* the provider call. A task that finds
`sending` with no SID does not resend; a sweeper marks it `failed` with
`error_code=reconciliation_required`.
**Consequences:** we prefer not delivering over delivering an OTP twice. Rare cases need manual
reconciliation (querying the provider for the period).

## D-007 — Idempotency: replay returns 200, key reuse with a different payload returns 409

**Context:** `Idempotency-Key` is mandatory and backed by a unique constraint.
**Decision:** first acceptance → 202. Same key + same payload (sha256 fingerprint) → 200 with the
original result and no new send. Same key + different payload → 409.
**Consequences:** clients must treat both 200 and 202 as success; a 409 indicates a caller bug.

## D-008 — Rate limiting throttles in the worker instead of rejecting at the API

**Context:** 10DLC throughput (MPS) is limited; the design peak is around
100/min (~1.7 MPS).
**Decision:** a Redis token bucket consulted by the worker before calling the provider; with no
token available, the task reschedules itself. MPS is configurable per number, default 4.
**Consequences:** acceptance never fails because of rate limiting; under peak load, delivery is
delayed instead.

## D-009 — Design and decision documents are versioned in the repository

**Context:** the decisions existed only in the conversation history of the early design work.
**Decision:** this file (append-only decision log) plus `docs/design.md` (living design, updated
whenever a change alters it).
**Consequences:** the repository is self-sufficient for understanding why things are the way they
are.

## D-010 — All tables are created in the initial migration

**Context:** the full schema was designed up front, but the flows were implemented incrementally.
**Decision:** migration 0001 creates all four tables (`messages`, `consent_events`,
`provider_status_events`, `inbound_messages`) and the SQLAlchemy models mirror all of them, even
where the flow that writes to a table landed later.
**Consequences:** Alembic's metadata is complete from the start (a future autogenerate will not
try to drop a table); repositories are added as they gain real use.

## D-011 — Idempotency landed in two steps: 409 first, payload-aware replay second

**Context:** the `Idempotency-Key` header was mandatory from the very first endpoint, but full
replay semantics came later.
**Decision:** in the first step, key reuse was always `409 idempotency_key_reuse` (the unique
constraint translated into a domain error by the UnitOfWork). The second step added the complete
semantics: same key + same payload (`request_fingerprint`) → replay `200` with no new send;
different payload → `409`.
**Consequences:** no invalid state was possible in between; the behaviour only got more refined.
The fingerprint was computed and persisted from the first step onwards.

## D-012 — A transient error re-queues the message (sending → queued) before the retry

**Context:** the crash guard (D-006) forbids resending a `sending` message with no SID, but
retrying a transient error is legitimate and must go through dispatch again.
**Decision:** on a transient error with retries left, the use case returns the message to `queued`
(a new `sending → queued` transition) and the task's retry reprocesses it through the normal path.
Retries exhausted → `failed` with `error_code=retries_exhausted`. Exponential backoff with jitter
(base 2^n, capped at 60s), maximum configurable via `SMS_DISPATCH_MAX_RETRIES` (default 5).
**Consequences:** the guard still distinguishes a crash (stays `sending`) from a controlled retry
(returns to `queued`). By design, a timeout also counts as transient and is retried — leaving
a documented residual risk of a duplicate if the provider accepted the message exactly at the
timeout. The opposite trade-off (not retrying timeouts) would delay legitimate OTPs.

## D-013 — An idempotent replay wins over the consent gate

**Context:** with full replay (D-011) and the consent gate (D-003) in the same flow, ordering
matters: what if consent was revoked between the first request and the replay?
**Decision:** the idempotency lookup comes first. A replay is a re-read of a send decision already
taken — not a new send; a later revocation is honoured by the re-check at dispatch (which cancels
`held`/`queued`), not by the replay. A race between concurrent requests with the same key is
arbitrated by the unique constraint: the loser fetches the winner and applies the same semantics
(matching fingerprint → 200; different → 409).
**Consequences:** a replay never triggers a new send nor re-enqueues; behaviour under concurrency
is deterministic and covered by a threaded test.

## D-014 — Maintenance sweeper and retention purge run on the beat

**Context:** two known holes — a stalled `sending` message (crash during the provider call, D-006)
and an orphaned `queued` message (crash between commit and enqueue) — plus the 30-day retention
requirement needing a job.
**Decision:** a beat task every 5 minutes runs the sweeper: stalled `sending` (> 600s,
configurable) → `failed` with `error_code=reconciliation_required` (never resent); orphaned
`queued` (> 300s) → re-enqueued, touching `updated_at` so it is not re-enqueued on every sweep.
A daily purge (4am UTC) nulls bodies (outbound and inbound) older than `SMS_BODY_RETENTION_DAYS`
(30) days.
**Consequences:** no message stays stuck forever; duplicating a dispatch task is harmless
(dispatch skips anything that is not `queued`). Reconciling a stalled `sending` message is manual
by design — we prefer non-delivery over a duplicated OTP.

## D-015 — Redis token bucket for rate limiting; waiting does not consume retries

**Context:** 10DLC throughput is assigned per campaign by the provider, and the worker must
respect it before calling out (D-008).
**Decision:** a token bucket in Lua (atomic) per sender number; rate = configured MPS
(`SMS_DEFAULT_MPS`, per-number override via `SMS_MPS_OVERRIDES`); burst = one second of tokens;
injected clock (deterministic in tests). A denied dispatch does not change state (stays `queued`)
and the task re-enqueues itself with `apply_async(countdown=retry_after+jitter)` — deliberately
**not** `self.retry`, so that waiting for a token does not consume the retry budget reserved for
transient errors.
**Consequences:** under peak load delivery is delayed but MPS is never exceeded; concurrent
workers never spend the same token (atomic Lua).

## D-016 — Twilio errors are classified by HTTP status

**Context:** retries may only happen on transient errors; the taxonomy came from the SDK
documentation (TwilioRestException: status, code), not from memory.
**Decision:** a `TwilioRestException` with status ≥ 500 or 429 → transient (Twilio's server-side
timeout surfaces as 500/code 20500); any other status (4xx: invalid number 21211, block 21610,
auth) → permanent, with the Twilio code persisted in `provider_error_code` (falling back to
`http_<status>` when there is no code). A network failure from the underlying `requests`
(timeout, DNS, reset) → transient, on purpose (duplicate risk recorded in D-012). An explicit
timeout is applied to every call via `TwilioHttpClient(timeout=SMS_TWILIO_TIMEOUT_SECONDS)`.
**Consequences:** a carrier rejection is never retried; Twilio instability is.

Note: this heuristic is Twilio-specific and deliberately does **not** transfer to AWS — see D-022.

## D-017 — Webhook signature validation and the public URL behind a proxy

**Context:** Twilio signs the exact public URL it requested; behind a proxy or load balancer the
URL the application sees differs, and validation would fail.
**Decision:** `SMS_PUBLIC_BASE_URL` (public scheme+host) replaces the URL base during validation
when configured; without it, the request URL is used as received (dev). With no
`SMS_TWILIO_AUTH_TOKEN` (fake provider), the validator is built with an empty token and **every**
signature fails closed with 403 — a webhook only makes sense against the real provider.
Validation is synchronous in the endpoint (403 is logged); processing goes to the `events` queue
and the endpoint responds 204 immediately. A delivery report arriving before the SID is persisted
(racing the dispatch commit) is retried by the task up to five short attempts before being
recorded as `unmatched` with `applied=false`.
**Consequences:** no inline processing in the webhook; every event received is stored in
`provider_status_events` with an `applied` flag (duplicate/retroactive/non-terminal stay `false`),
and the message body — should it ever appear in the payload — is stripped before persisting.

## D-018 — Inbound keywords: who answers STOP/HELP/START

**Context:** our own system could send the keyword replies,
depending on verifying how Twilio's *default opt-out handling* behaves. Verified in the
documentation: on US/10DLC numbers Twilio (1) **forwards the STOP to the webhook** as normal,
(2) creates a block on its side — future sends fail with **21610**, which we already classify as
a permanent error — and (3) **replies itself** to the STOP/HELP/START keywords with default texts
(customizable via Advanced Opt-Out, an operational configuration).
**Decision:** our own STOP confirmation is both infeasible (it would be blocked by 21610) and
unnecessary — we never send it; our role on STOP is to record the revocation (channel
`sms_keyword`, actor `inbound:<sid>`, text = what the user sent) and cancel pending messages in
the same transaction. HELP/START replies exist in our pipeline behind
`SMS_KEYWORD_AUTO_REPLIES_ENABLED` (default **false**, since the provider already answers) with
configurable texts. Auto-replies are ordinary messages (persisted, rate-limited) with requester
`system:auto-reply` — **exempt from the consent gate** (HELP can come from a number with no
consent) and `urgent=true` (a compliance reply does not wait for the window) — with idempotency
key `auto-reply:<inbound sid>` so a duplicated webhook never produces two replies.
**Consequences:** against real Twilio with default settings, our system only records and cancels;
whoever operates with a customized Advanced Opt-Out turns the flag on. Inbound that is not a
keyword is persisted for auditing and nothing else (no human routing, out of scope).

**Empirical confirmation (real traffic on a trial account):** a STOP sent from a mobile phone to
the trial number made Twilio (1) reply with the unsubscribe confirmation itself and (2) **still
forward the STOP to our webhook** with a valid signature (204) — both documented behaviours
occurring together, exactly as this decision assumed.

## D-019 — Smoke-testing the Twilio adapter without Test Credentials

**Context:** the original plan for validating `TwilioSmsProvider` at no cost used Twilio's Test
Credentials + magic numbers. Discovered empirically and confirmed by a support ticket: **accounts
created in the new console (OneConsole) do not receive Test Credentials** — and live credentials
do not interpret magic numbers (everything becomes a real send, blocked on trial because it
requires a verified recipient). Research into competitors (Telnyx/Plivo/Vonage) showed the same
trial model: sending only to verified destinations; there is no free shortcut on the market.
**Decision:** the smoke script has two modes: `make smoke-twilio` (legacy — magic numbers, only
useful on older accounts) and `make smoke-twilio-live` (one real send between numbers on the
account, at cost, through the adapter). The live mode is the smoke test in the deploy checklist,
run once the production account with a number exists. What was validated at no cost against the
live API of the trial account: real authentication, the adapter's request/timeout handling, error
classification with a real code (572002 → permanent, preserved) and `X-Twilio-Signature`
validation with the account's real secret, end to end through to the worker.
**Consequences:** the adapter's happy path (an `SM…` SID) is deliberately left unvalidated until
deploy — a residual risk that is documented and scripted in the checklist; no spend is required
up front for development.

**Additional validation using the trial's free credits:** using the console's trial number
(sending restricted to predefined templates — error 572006 for free-form bodies — and to verified
recipients), the following were validated with 100% real traffic: sending through the Messages API
(the same endpoint the adapter uses) with a SID returned; physical delivery confirmed by a carrier
delivery report (`sent` → `delivered` in 2s) travelling through a tunnel + real signature + queue
+ worker into the `provider_status_events` trail (via the `unmatched`, `applied=false` path, since
the SID did not originate from our pipeline); and the real inbound described in D-018. As a bonus,
after the real STOP a further send attempt returned a **genuine 21610** ("recipient has replied
with STOP") and our classification converted it into a `PermanentProviderError` with the code
preserved — exactly the scenario dispatch handles, validated against the real API response.
Left for deploy: the adapter's `send()` with a free-form body, keywords from a +1 sender, and a
delivery report applying state to one of our own messages.

## D-020 — A toll-free number on AWS instead of 10DLC

**Context:** for a deployment that already runs on AWS (IAM roles instead of secrets, a single bill,
VPC endpoints, CloudTrail), AWS End User Messaging is the natural provider.
That left the choice of number type. Choosing 10DLC would mean self-managed opt-out, a STOP confirmation built by us, and the ten 10DLC opt-out
keywords.
**Decision:** use a **toll-free** number. For this profile (2FA and transactional notifications, low volume)
it is AWS's own recommendation — its number-selection guide says "1–3 message parts per second:
use a toll-free number", and the number-types page describes toll-free as "typically used for
transactional messaging, such as registration confirmation or for sending one-time passwords".

| | Toll-free | 10DLC |
|---|---|---|
| Registration | 1 form | brand → vetting → campaign → association |
| Lead time | up to 15 business days | 6–12 weeks worst case |
| One-off fees | none | ~US$ 110 |
| Monthly | US$ 2 (number) | US$ 11 (number + campaign) |
| Initial throughput | **3 MPS** | 1 MPS (raised only via Support) |
| STOP | carrier replies and blocks | we reply (self-managed) |

**Consequences:** toll-free starts with *higher* throughput than stock 10DLC — 3 MPS = 180 parts
per minute, above the 100/min peak recorded in D-008. On toll-free, opt-out and opt-in are
**carrier-managed**: the only keywords are `STOP` and `UNSTOP`/`START`, they are not customizable,
and the reply to the user is sent by the carrier. That is the same model D-018 already assumes for
Twilio, so **D-018 remains valid**: we do not build a STOP confirmation, we do not enable
self-managed opt-out, and we do not widen the keyword families. The self-managed opt-out design
from the earlier draft was therefore **never implemented and is not needed**.
**Registration caveat:** the use case is locked in at registration — AWS states that "if you
register a TFN to use for one-time passwords, it can only be used for sending one-time passwords.
If a TFN is used for anything other than the specified use case, it can be revoked". The
registration form must therefore describe *all* intended uses at once (one-time passwords / 2FA
**and** transactional notifications) and both destination countries (see D-026). Marketing would require
a separate number and registration.
**Not portable:** the Twilio number does not come along — AWS does not support porting from
another provider. The sender number the end user sees will change, and the calling services need
to be told.

## D-021 — Delivery and inbound events arrive via SNS → SQS → a dedicated consumer

**Context:** AWS has no webhooks. A configuration set publishes delivery events to SNS, and the
number's two-way channel publishes inbound to another SNS topic. From SNS, the real choice is
HTTPS delivery versus SQS.
**Decision:** SNS → SQS → a dedicated consumer process. SNS's HTTPS delivery has a **total retry
window of one hour and only retries 5XX/429**, so a long deploy would silently lose delivery
reports. With SQS, no new public endpoint has to exist at all: the events consumer
(`python -m sms.adapters.inbound.aws_events`, a fourth service in `docker-compose.yml` under the
`aws` profile) long-polls both queues and calls **the same use cases** the Twilio webhook calls.
**Consequences:** three properties are load-bearing and are enforced in the consumer:
- A message is deleted **only after** the use case commits. Deleting first, or handing the payload
  to Celery and deleting, would reintroduce the loss window the queue exists to eliminate.
- SQS is at-least-once and unordered, so processing must be idempotent. It already is: the state
  machine records duplicate/retroactive reports without applying them (`applied=false`), and the
  inbound table dedupes on `provider_sid`.
- A delivery report can arrive **before** the dispatch transaction that persists the SID commits.
  That race is not a poison pill: within a lookup budget the message is released early with a
  short visibility timeout; past the budget it is recorded as unmatched and deleted. A normal race
  therefore never reaches the dead-letter queue.

Both subscription shapes are handled, with and without the SNS envelope. Raw message delivery is
expected on the delivery-report subscription (the event carries its own timestamp) and *not* on
the inbound one (its payload has no timestamp, so the envelope's is the only ordering signal).

**Terminality comes from the status mapping, not from `isFinal`.** The event carries an `isFinal`
flag, and it is preserved in the persisted payload, but the state machine only ever moves a
message on a `messageStatus` that maps to a terminal target. Trusting `isFinal` would mean
promoting a status we have not classified, which is exactly the guess the unmapped-vocabulary
alarm exists to prevent.

**Open point — `SUCCESSFUL` versus `DELIVERED`.** `SUCCESSFUL` means the carrier accepted the
message; `DELIVERED` means the device did. AWS documents only that the two "may be used
interchangeably" depending on the **destination country**, and does not say which countries, so
`SUCCESSFUL` is deliberately left non-terminal. For US toll-free a real `DELIVERED` is expected:
handset-level receipts are available for A2P traffic on toll-free numbers and short codes, while
US long codes (10DLC included) receive only carrier-level receipts — industry behaviour rather
than an AWS guarantee. The conservative mapping is the safe direction to be wrong in: claiming a
delivery we never observed is worse than a message that needs reconciliation. But the failure mode
if only `SUCCESSFUL` ever arrives is real — every message would sit in `sent` forever and the
73-hour "no final event" alarm would fire on all of them. **`make smoke-aws` settles this at
effectively zero cost** by reporting the `eventType`/`messageStatus` actually received; record the
result here when it runs, and promote `SUCCESSFUL` only if the observed traffic requires it.

## D-022 — AWS errors are classified by modeled error code and `Reason`, never HTTP status

**Context:** the transient/permanent taxonomy has to hold for the AWS adapter too, but the D-016
heuristic does not transfer: `ThrottlingException` and `ServiceQuotaExceededException` arrive as
HTTP 400 on AWS, so a status-based rule would classify them permanently wrong.
**Decision:** classify on the modeled error code plus its `Reason` member.
- Transient: `ThrottlingException`, `InternalServerException`,
  `ConflictException/RESOURCE_NOT_ACTIVE`, `ServiceQuotaExceededException` with a `DAILY` reason
  (daily caps reset on their own), and botocore transport errors (connect/read timeout, endpoint
  resolution, connection reset).
- Permanent: `ValidationException`, `AccessDeniedException`, `ResourceNotFoundException`, other
  `ConflictException` reasons — notably `DESTINATION_PHONE_NUMBER_OPTED_OUT`, the analogue of
  Twilio's 21610 — and a request we built wrong (`ParamValidationError`).
- `ServiceQuotaExceededException` without a daily reason is almost certainly the monthly spend
  limit: permanent, and logged at error level, because retrying is useless until a human raises it.
- HTTP status is used in exactly one place, as a last resort: a 5xx that botocore could **not**
  map to a modeled shape (it falls back to `Error.Code` = the status, e.g. `"503"`). Without that
  branch such a response would be permanent with no retry at all, since the SDK's own retry is off.

**The SDK's retry is switched off** (`total_max_attempts=1`, which *includes* the first attempt;
`max_attempts` excludes it — a classic off-by-one). Botocore's standard mode retries read timeouts
and HTTP 500 *inside a single* `send()` call, which would duplicate an SMS invisibly to the crash
guard (D-006) and multiply with the worker's retry budget. Retry policy lives in the worker task.
**Consequences:** `send_text_message` has no idempotency token, so a read timeout is genuinely
ambiguous — the message may or may not have been accepted. It is classified transient, accepting
the duplicate risk, for the same reason D-012 gives on the Twilio side: a late OTP is worse than a
duplicated one. `ConfigurationSetName` is sent on **every** call: without it AWS emits no delivery
event at all and the message would sit in `sent` forever.

## D-023 — Multi-provider columns; the raw provider code is preserved, with no separate category

**Context:** with two providers writing to the same tables, the origin of a row and the meaning of
an error code become ambiguous. An earlier draft proposed a neutral `error_category` column
alongside the raw code.
**Decision:** migration 0003 is purely additive and does three things: adds `provider` to
`provider_status_events` and `inbound_messages` (backfilled to `'twilio'`, since every pre-existing
row came from Twilio), widens `provider_status_events.status` to 32 characters (AWS statuses reach
19, e.g. `CARRIER_UNREACHABLE`, against Twilio's 11), and widens the error-code columns to 128
(AWS has no numeric code, so what we persist is `<ErrorCode>/<Reason>`, up to ~66 characters).
`provider_error_code` keeps the raw code — it is part of the public contract of
`GET /v1/messages/{id}`.
**The proposed `error_category` column was deliberately not added.** The only neutral signal the
application layer actually branches on is "did the recipient opt out", and that is carried as a
typed field on the error itself (`PermanentProviderError.recipient_opted_out`, D-025) rather than
as a persisted enum. Adding a category column with a single real consumer would have been schema
for its own sake; it can be added later, additively, if a second consumer appears.
**Consequences:** the idempotency keys (`auto-reply:<sid>`, `inbound:<sid>`) keep no provider
namespace, which is safe because the SID formats are disjoint (`SM…` versus a UUID). The
`downgrade` narrows the columns and **fails loudly** if a stored value no longer fits: silently
truncating diagnostic data is worse than a failed downgrade.

## D-024 — AWS smoke strategy: DryRun plus simulator numbers

**Context:** AWS has no Test Credentials and no magic numbers (the problem D-019 hit on Twilio).
It does have three things Twilio lacks: a free `DryRun` flag, *simulator* numbers, and a sandbox
capped at US$ 1/month.
**Decision:** `scripts/aws_smoke.py`, with two Makefile targets, using the same adapter and the
same client configuration as production:
- `make smoke-aws-dry` — `DryRun` only. Sends nothing, costs nothing, and already catches wrong
  credentials, region, origination number and configuration set.
- `make smoke-aws` — DryRun, then a success send, then a failure send, then waits for both
  delivery reports to land on the queue.

Simulator numbers require no registration and their messages are "designed to stay within AWS End
User Messaging SMS, so that messages are not sent over the carrier network". Two destinations
matter: `+14254147755` (succeeds) and `+14254147167` (accepted on send, then **fails via delivery
report**) — the second one exercises the asynchronous path, which is precisely what the events
consumer has to handle.
**Consequences:** unlike D-019 on Twilio, the AWS happy path can be validated end to end before
any real number exists, at effectively zero cost. Expected output is `dry_run_ok` →
`success_send_ok` → `failure_send_accepted` → two `dlr_event` with `is_final=True` → `smoke_ok`;
a hang at `dlr_timeout` means the SNS topic or SQS queue policy is wrong, not the code. Run either
`make smoke-aws --watch-queue` **or** the `aws-events` service, never both — they would compete
for the same queue.

## D-025 — A permanent opt-out error from the provider records the revocation in the trail

**Context:** when a send failed because the recipient is opted out on the provider's side, the
message became `failed` and the consent trail recorded nothing. With Twilio that was tolerable
because the webhook forwards the STOP in parallel (D-018/D-019). With toll-free on AWS the premise
collapses: the documentation **does not state** that STOP is published to the two-way topic, and
for international sending (Brazil) two-way does not exist at all — AWS is explicit that "reliable,
two-way SMS conversations are only supported for recipients in the United States and Canada".
Without the STOP, the consent gate would keep approving sends and the database would keep marking
the user as consented: an auditing and compliance failure, not a delivery one.
**Decision:** a permanent opt-out error now appends a `revoked` event to the trail, channel
`provider_block`, actor `provider:<name>`, with no text (the model only requires text on
`granted`). The signal reaches the application layer as a **neutral** field
(`PermanentProviderError.recipient_opted_out`) populated by the adapters — AWS from
`ConflictException/DESTINATION_PHONE_NUMBER_OPTED_OUT`, Twilio from `21610`, which until then was
not detected at all. The revocation reuses `RevokeConsent` (which already cancels pending
messages) with `skip_if_already_revoked=True`, so a run of blocked sends does not generate an
identical event per attempt; explicit revocations (API, keyword) always append.
**Messages from `system:auto-reply` are excluded.** A block on an auto-reply says nothing about
the user's intent, and acting on it would be actively wrong: the `START` confirmation is enqueued
right after `ProcessInboundMessage` writes a fresh `granted`, while the provider's own opt-out
list may still contain the number (AWS only allows one `DeleteOptedOutNumber` per 30 days).
Revoking there would silently reverse an explicit opt-in and cancel every pending message for
that number. The block is only logged.
**Consequences:** it runs in its own transaction, **after** the failure commits — the window
between the two commits can only make the gate more restrictive, never less. The revocation is
best-effort: a failure there does not undo the dispatch result (the message is already correctly
`failed`), it only produces an error log for reconciliation. No database migration is needed (the
`channel`/`actor` columns already accommodate the values). The trail now contains revocations
whose origin is a provider inference rather than an observed user action — the `provider_block`
channel exists to keep that distinction legible in an audit.
**Known limitation:** `skip_if_already_revoked` is a check-then-append with no lock. Two workers
blocked on the same number at the same time can append two revocations. Accepted: the trail is
append-only, the derived status is still `revoked`, and the two events are honest records of two
distinct attempts — not worth a lock for a merely noisy outcome.

## D-026 — Brazil via international sending, with revocation living in the API

**Context:** US toll-free numbers gained
[international sending](https://aws.amazon.com/about-aws/whats-new/2025/08/aws-end-user-messaging-international-sending-toll-free),
and Brazil appears in the official country table with `International sending = Yes`. That removes
the need for a dedicated short code or a Sender ID — but the documentation is explicit about the
price: the sender "may be replaced downstream from AWS to send from a shared phone number or
sender ID", two-way conversation "is only supported for recipients in the United States and
Canada", and the automatic STOP reply does not work outside the US/Canada, with AWS requiring that
"you must provide an alternative opt-out method".
**Decision:** enable Brazil as **one-way** sending, with revocation living in the API
(`DELETE /v1/consents/{number}`) triggered by a control in the calling application — which satisfies both
the LGPD's "free and facilitated procedure" (Art. 8 §5) and AWS's requirement. No Brazilian `STOP`
reaches the inbound consumer, and there is no way to reply to one. Country scope is configuration
(`SMS_ALLOWED_COUNTRY_CODES`, default `[1]`): the gateway stays US-only until someone decides
otherwise, with no deploy.
**Consequences for the model:** the rule "which countries do we serve" moved out of `PhoneNumber`
and into `SendMessage`, where the business decision and the cost happen. The value object answers
only "is this a valid phone number?" again. Two behavioural changes follow and are deliberate:
(1) a destination in an unserved country now returns `unsupported_destination_country` instead of
`invalid_phone_number` — still a 400, with better diagnostics; (2) a foreign sender on inbound is
now **parsed** rather than discarded (the discard observed in D-019 was a side effect of the
`+1`-only domain, not a policy). Honouring a STOP from an unexpected country is safer than
ignoring it, and a foreign number has to survive parsing now that a delivery report can come from
Brazil.
**Quiet hours and price become per country:** US 8am–9pm (TCPA), Brazil 9am–10pm with Sundays
closed; price with an override per calling code (Brazil is roughly 4× the US). The Sunday block is
the **conservative** reading — the published rule targets marketing and this gateway is
transactional-only — so it is configuration (`SMS_QUIET_HOURS_OVERRIDES`) and can be relaxed
without touching code.
**Operational caveat:** an accented character switches the encoding to UCS-2 and drops the segment
from 160 to 70 characters, doubling the bill. Portuguese templates must be written without
accents; a test locks that behaviour in.
**Dependency:** D-025 stops being defence in depth and becomes the **only** opt-out detection
mechanism in Brazil, since there is no inbound. Do not disable it.
**Audit findings, fixed alongside:** (a) the PII log mask was a `\+1…` regex, meaning every
Brazilian number would go to the log **in full** — it now matches any E.164 and delegates
formatting to `PhoneNumber` itself, which also aligns the log with the error payload; (b) the
keyword auto-reply creates a message directly, without going through `SendMessage`, so it escaped
the country scope — `InboundConfig` gained the same allow-list and the same per-country price;
(c) the keyword `SIM` was dropped: the keyword sets are global, and an opt-in word **fails open**
(an American asking about a "SIM" card would have consent restored), unlike the opt-out words,
which fail closed; (d) the country gate was moved to **after** the idempotent replay check, since
otherwise turning Brazil off would turn replays of already-accepted messages into 400s (D-013).
**Second audit (over the fixes above, which the first one did not review):** (e) enabling a
country with no entry in `SMS_PRICE_PER_SEGMENT_USD_BY_COUNTRY` silently fell back to the US price
— every Brazilian message would be persisted at ~1/4 of its real cost; settings now refuse to boot,
naming both variables; (f) the `recipient_timezone` requirement came before the country gate, so a
non-urgent send to an unserved country reported the wrong field (citing the US window); the order
is now replay → country → window; (g) the Portuguese opt-out words **are not recognized by any
carrier**: we honour them, but the user gets no confirmation and there is no carrier-side block —
deliberate (honouring a clear opt-out beats ignoring it), and now explicit in the use case's
docstring; (h) log masking gained a cache, because it ran a full parse per number on every log
line.

## D-027 — Every AWS resource lives in one region

**Context:** AWS End User Messaging exists in several regions. Number registration is scoped to an
account **and a region**.
**Decision:** keep everything in a single region — the number, the configuration set, the SNS topics,
the SQS queues and the toll-free registration. The examples in this repository use `us-east-1`;
`SMS_AWS_REGION` in the gateway's environment must name the same one.
**Consequences:** creating any piece in another region means the resources cannot find each other
and the toll-free registration would have to start over, restarting the queue of up to 15 business
days. Confirm the region selector in the console — and `AWS_REGION` in the shell — before each
provisioning step.

## D-028 — Metrics are CloudWatch EMF lines on stdout, derived from the log events

**Context:** the system emitted logs and nothing else. The five operational alarms in
[deploy-checklist.md](deploy-checklist.md) §6 existed as prose quoting log event names, and two of
the conditions they describe — a dead beat, silent publish loss — are *absences*, which no log
line can report by definition. Two questions had to be settled: how a metric leaves a process, and
where the counting happens.

On transport: three of the four processes (worker, beat, events consumer) serve no HTTP, and four
of the five alarms fire from exactly those. A Prometheus `/metrics` endpoint would have meant a new
runtime dependency, an HTTP server started inside three processes that have no reason to listen, a
scrape target plus service discovery for scaled workers, and counters resetting on every restart.
Also considered and rejected: emitting nothing and defining CloudWatch Logs *metric filters* over
the events that already exist — zero code and zero cost, but it cannot produce a latency
percentile, and nothing in the repository would fail if it regressed, so `✅` under the roadmap's
own rule would have been unreachable.

On counting: every condition worth alarming on was already logged under a stable event name — §6
quotes those names verbatim. A metrics port in `domain/ports/`, injected into the use cases, was
the orthodox ports & adapters answer and the pattern `clock`, `queue` and `rate_limiter` already
follow. Against it: a second write next to each existing log call, free to drift from it; a
constructor change in eleven use cases and every builder in the composition root; and a new port
obliges every implementation, including the fake.

**Decision:** metrics are emitted as CloudWatch Embedded Metric Format lines on stdout, produced
by a structlog processor from a table in `config/metrics.py` keyed by log event name. The metric
rides on the event that produced it rather than on a line of its own, so it keeps the `request_id`
and `message_id` that make it diagnosable. `SMS_METRICS_ENABLED` (default **on** — a detector that
must be switched on is one found switched off during the incident it existed to catch) and
`SMS_METRICS_NAMESPACE` configure it.

Four supporting decisions, each load-bearing:

- **The processor runs before `mask_pii`.** It lifts event values into dimensions, and a dimension
  is written to the line in clear; ordering it after the mask would create a second, unmasked path
  to the log line. A test drives the installed chain and pins this.
- **Settings refuse to boot when `SMS_LOG_LEVEL` is above INFO while metrics are enabled.**
  structlog's filtering bound logger drops an event *before* any processor runs, so the level does
  not merely quieten the logs — it silently disables every metric derived from an INFO event. One
  of those is the beat heartbeat, and the dead-beat alarm is defined as its absence, so raising the
  log level would have fired that alarm on a healthy system. Same reasoning as D-026(e).
- **`sweep_completed` became unconditional.** It was logged only when the sweep found something,
  so an idle-but-healthy gateway emitted it never — the §6 dead-beat alarm was unimplementable
  against the old behaviour, not merely unimplemented. `held_messages_released`, which §6 also
  named, stays conditional and is explicitly *not* a heartbeat: it reports traffic.
- **HTTP metrics are dimensioned by route template, never by path.**
  `DELETE /v1/consents/{phone_number}` carries the recipient's number in its path, and the path of
  an unmatched request is caller-controlled; either as a dimension would write PII into a metric
  and let a caller mint unbounded billable series. An unmatched request reports `unmatched`.

**Consequences:** the transport is CloudWatch-specific. Outside AWS the lines are inert extra
fields, and the mapping table is the only thing a different backend would need to be re-read by,
but this is a lock-in and it is deliberate: D-027 already puts every resource in one AWS account.
Cardinality is now a cost: each unique metric-plus-dimension combination is a separate billable
custom metric, roughly forty series in the default configuration, which is why dimension values
come only from closed sets and why a test forbids an identifier as a dimension. The API's log
volume grows by one line per request — probes excluded, since a ten-second probe is ~8.6k requests
a day per replica and would dominate the latency series it is not part of. EMF extraction happens
at log ingestion, so a pipeline that does not deliver these lines to CloudWatch Logs yields no
metrics with no error; §6 carries a verification step and names metric filters as the fallback.
Finally, creating the alarms themselves stays operational, consistent with the checklist's
standing decision not to codify the AWS surroundings — §6 now states each one precisely enough to
be created without re-deriving it.

## D-029 — The AWS surroundings are CloudFormation templates, with the number left out

**Context:** [roadmap.md](roadmap.md) §4 carried the note *"Not planned: infrastructure-as-code for
the AWS surroundings"*. The reasoning was that the resources are created once, that the number and
its registration cannot be codified anyway, and that the deploy checklist already carries the
ordering and the policy traps. This entry reverses that note — it was a roadmap note rather than a
locked decision, so nothing here contradicts a `D-nnn`, but the reversal is material and belongs in
the log rather than in an edit to the note.

What the original reasoning got right is that a number cannot be codified, and that part is kept.
What it underweighted is that "created once" is not the same as "created correctly once". The
configuration set is the single most common failure of the service and it fails **silently**: with
the wrong name, or with a topic policy scoped to a replaced ARN, AWS emits no delivery event at all
and every message sits in `sent` forever. The checklist expressed the ordering and the traps as
prose to be followed by hand, which is exactly the shape of instruction that gets a step skipped —
and skipping this one produces no error anywhere.

**Decision:** three CloudFormation templates in `deploy/` — the messaging path (`events.yaml`), the
alarms (`observability.yaml`) and the IAM policies (`iam.yaml`) — validated by `cfn-lint` through
`make lint-infra` and a CI step. `deploy/README.md` says how to run them;
[deploy-checklist.md](deploy-checklist.md) stays the authority on what to confirm, so there are not
two sources of truth.

CloudFormation over the alternatives: every resource needed exists in its schema (verified against
the spec, not from memory — the namespace is `AWS::SMSVOICE::`, not the `AWS::PinpointSMSVoiceV2::`
one would guess); the `aws` CLI is already a dependency of the smoke scripts; there is no state file
for anyone to host; drift is detectable; and the checklist's ordering traps become declarative
dependencies instead of numbered prose. Rejected: a Python + boto3 script (boto3 already ships and
would pass the same gates, but imperative means owning idempotency, ordering and rollback by hand);
Terraform (not installed, and needs a state backend nobody in this repository maintains); bash plus
the CLI (no idempotency and no rollback — running it twice is not safe).

**The toll-free number stays out of the templates** and enters as a parameter. Releasing one is
permanent and its registration takes up to 15 business days of human review (D-020), so a
`delete-stack` must never be able to reach the one asset that cannot be recreated on demand.

**Consequences:**

- Two prerequisites remain genuinely uncodifiable and are now comments at the top of `events.yaml`
  rather than invisible: `InternationalSendingEnabled` for Brazil (D-026) — the `UpdatePhoneNumber`
  *API* supports it, `AWS::SMSVOICE::PhoneNumber` exposes no such property, so the gap is
  CloudFormation's and not AWS's — and leaving the sandbox, which is a Support case and not a
  resource at all.
- `MatchingEventTypes` is typed as a plain array of strings with no enum, so `cfn-lint` cannot
  catch a typo in `TEXT_ALL`. That single misspelling reproduces the silent failure the whole
  template exists to prevent, which is why `make smoke-aws` remains a required step rather than a
  nicety.
- `ConfigurationSetName` is `createOnly`. Renaming it replaces the resource, and the topic policy
  scoped to the old ARN then denies every publish — silently. The parameter carries the warning and
  `deploy/README.md` carries the recovery.
- The templates are checked but **not applied**. The credentials available in development hold only
  the minimum send and consume permissions, and even `cloudformation:ValidateTemplate` is denied, so
  `cfn-lint` is the only automated evidence there is. "Observed working" stays an open claim in the
  same category as the R-series in roadmap §3, and the silent-publish-loss alarm's metric-math
  expression in particular has never been evaluated by CloudWatch.
- Alarm coverage departs from the checklist in two places, both deliberate. Queue *depth* is not a
  second alarm next to age-of-oldest-message: with a healthy long-polling consumer depth is near
  zero, and a backlog shows up as age first. And there is no silent-publish-loss alarm on the
  inbound topic, because that alarm has to be gated on traffic to avoid paging on quiet nights, and
  nothing the application emits predicts inbound arrival — a stalled-queue alarm covers that path
  instead.
- The runtime — ECS/Fargate, VPC, secrets, task definitions — is explicitly still not codified. It
  depends on network decisions of whoever operates it, and it is the round where `SMS_LOG_LEVEL`
  stops depending on a human remembering a document.

## D-030 — The consent trail records who consented, alongside which service reported it

**Context:** `consent_events` answered *"this number consented to this text, at this instant"* and
could not answer *"which person clicked, from which address"* — the second question of any TCPA
contestation. The column that looks like it should hold that, `actor`, holds the return of
`authenticate`: the calling **service's** name. Every event registered through the API by
the same service carries the same value.

The gap matters most when the caller keeps no consent table of its own and treats this gateway as the
system of record: then nothing anywhere else holds the answer.

The alternatives were a typed subject (an enum of subject kinds, a validated identifier) and a
free-form JSON column. The first couples the gateway to one caller's identity model while it serves
several; the second invites a payload and cannot be indexed or reasoned about.

**Decision:** three nullable columns — `subject_ref`, `subject_ip`, `subject_user_agent`. They stay
outside the
`ConsentEvent.__post_init__` validation that requires `consent_text` for a grant, because consent
granted by keyword (a `START` over SMS) and revocation appended by the provider-block path (D-025 —
a permanent opt-out error from the provider records the revocation in the trail) have no subject at
all.

Sizes are chosen, not defaulted: 128 for the reference, 45 for the longest textual IPv6 address, and
`Text` for the user-agent with the limit enforced at the HTTP edge — a truncated user-agent is
corrupted evidence in the contestation the column exists to answer.

**Opacity is not uniform across the three, and treating it as uniform was the first version of this
entry.** `subject_ref` must be opaque: it lives in the caller's namespace, and validating its shape
would couple this gateway to one caller's identity model while it serves several. A user-agent has
no format to validate. But an IP address has a universal one, so `subject_ip` is **validated at the
HTTP edge** as a single IPv4/IPv6 address and stored canonicalised.

Measuring its length is not a substitute, which is what the first version did: 45 characters is the
longest textual IPv6 address, so a longer value cannot be one — but the two-hop `X-Forwarded-For`
chain `203.0.113.7, 198.51.100.4` is 25 characters and passed, then sat in the trail looking like an
address. Nothing reads this column, the table is never purged and no alarm inspects content, so a
wrong value is written in silence and surfaces years later, in front of the one reader who needed it
to be right. The cost is asymmetric in the same direction: too strict is a `400` during integration,
too loose is unusable evidence discovered in a contestation — and tightening later cannot clean the
rows already written.

A chain is **rejected, not repaired**. Which hop is the client depends on the caller's proxy
topology and where its trust boundary sits; guessing wrong records a different person's address as
evidence. A caller with no clean address omits the field.

**Consequences:**
- The three fields were previously **rejected**, not ignored: `RegisterConsentRequest` sets
  `extra="forbid"`, so a caller sending them got 400 `validation_error` for the whole request. Any
  ordering that provisions the caller's API key before this change lands breaks its first consent
  registration. The key comes after.
- An explicit `null` is accepted exactly like an absent key, and that is load-bearing rather
  than incidental. A caller may build its body with all three keys always present, filling `null`
  where it has no value — some consent paths have no HTTP request in hand at all.
  Rejecting `null` would reproduce, on the day the API key is provisioned, the exact failure the
  `extra="forbid"` finding existed to prevent. Pinned by tests, not by reading the type.
- An **IPv4-mapped** address is stored unmapped: `::ffff:203.0.113.7` becomes `203.0.113.7`. A
  node with no proxy in front of it reports the mapped form, so without this the same address
  arriving through two paths is stored two ways and never compares equal — which is the entire
  point of storing a canonical form. This does not contradict refusing to split a chain: the two
  spellings of a mapped address are the same address by definition (RFC 4291 §2.5.5.2), so the
  conversion is lossless and has one possible answer, while picking a hop out of a chain has
  several and only the caller knows which.
- `subject_ip` holds **one** address, enforced rather than assumed. A caller passing a whole
  `X-Forwarded-For` chain is rejected at any length, which means the caller has to resolve the
  client address itself or omit the field. Placeholders like `unknown` are rejected too: they fit
  any length rule and read as data until someone needs the column to be evidence.
- The subject is never logged. The masking processor understands E.164 numbers and nothing else, so
  an address or a user-agent on a log line would be there in clear. They are read from the table
  during a contestation, which is a query and not a log search.
- This is new personal data in a table that is **never purged**, unlike message bodies (D-014 —
  maintenance sweeper and retention purge run on the beat, bodies retained 30 days). That is
  deliberate: an audit trail that expires cannot answer a contestation that arrives later than it.
  It is also a standing obligation — a data subject request now has a second place to look.
- The `downgrade` drops the columns instead of refusing to run, departing from 0002 and 0003, which
  fail loudly rather than narrow a type over data that no longer fits. Dropping is the only way back
  here, and a downgrade that becomes impossible after the first consent is not a downgrade. The loss
  is one-way and the migration says so.
- The same three values would serve **revocation** equally well — the Brazilian opt-out control
  (D-026 — Brazil via international sending, with revocation living in the API) raises the identical
  question. `DELETE` has no body, so carrying them would mean query parameters or headers, which is
  a contract decision of its own. Not done here; recorded in roadmap §4.

## D-031 — Reading consent answers 200 with `none`, and the trail carries metadata only

**Context:** the consent state was computed inside the gate (`current_status`, since M2) and
reachable from nowhere. Two consumers needed it: the Brazilian opt-out control, which cannot render
state it cannot read (D-026 — Brazil via international sending, with revocation living in the API),
and a calling service that wants to show an opt-in control instead of an error.

Two questions had a real alternative each.

*What does a number with no trail return?* A client could easily be written assuming `404`. `404` is defensible — arguably there is no resource — but it
collapses two answers a caller must tell apart: "this number never consented" and "you called the
wrong URL, path or API version". A client that reads a `404` as "I could not tell" would, if this route answered `404`, invert the
meaning of every send to an unconsented number.

*What does the trail contain?* The obvious answer is the whole event. But an event carries
`consent_text` and, since D-030 (the consent trail records who consented, alongside which service
reported it), an IP address and a user-agent — and every API key in this gateway carries the same
authority, since there is no per-key scope. The full payload would hand personal data about any
number to any calling service.

**Decision:** `GET /v1/consents/{phone}` answers `200` with `status` of `granted` / `revoked` /
`none`. `404` keeps its existing meaning — the route or the resource is not there. The trail is
returned only with `?include_trail=true`, capped at 50 events newest first, and carries `kind`,
`channel`, `actor` and `occurred_at` and nothing else.

Status and trail are derived from **one** ordered read rather than two queries. This is not an
optimisation: a revocation committed between two queries would be answered as `granted` beside a
trail whose newest event is that revocation, and the response would contradict itself in the one
place a caller would trust it.

**Consequences:**
- The lookup **does not replace** the 422 at send time, and both the OpenAPI description and the
  README say so. A `STOP` arrives without warning, so a `granted` here is what was true when it was
  read, not a promise about the next request.
- `null` and `[]` are different answers for `trail`: the first means the caller did not ask, the
  second that it asked and there is nothing. Collapsing them would lose the distinction between "not
  requested" and "no history".
- Widening the payload later is easy and narrowing it is not, which is why it starts narrow. The
  natural time to revisit is when API keys gain scopes — the reason the subject columns are withheld
  is the absence of scopes, not the data itself.
- The route tells any authenticated service whether a number exists in the trail. `DELETE` already
  exposed as much, and the credential is internal, but it is now stated rather than discovered.
- The trail is read as a **narrow read model** (`ConsentTrailEntry`), not by rebuilding
  `ConsentEvent`. Two failure modes close together: the write entity validates write invariants —
  a grant must carry the text shown at opt-in — and re-running those while reading turns one
  malformed historical row into a permanent error for that number, on the route whose job is
  answering about it, while the gate beside it keeps working from a single column. And what is
  never loaded cannot be serialised by accident, which makes the withholding a property of the
  query rather than of whoever writes the response next.
- A trail longer than the cap reports `truncated: true`. The cap keeps the newest, so what falls
  off is the **original opt-in grant** — the event a contestation asks for first. `RegisterConsent`
  does not deduplicate, so a caller re-affirming consent per login reaches the cap in normal use,
  and a truncated trail that looked complete would be evidence quietly missing its first page.
  Pagination is still not offered; saying the trail is incomplete is the honest minimum.
- Every read is logged as `consent_read` with the calling service. Both write paths already record
  who acted; without this the read would be the one way to learn a number's consent state that
  leaves no trace, and a stolen key could enumerate the base silently.
- `current_status` stays as it is and keeps serving both consent gates. It is a `LIMIT 1` over the
  same index; this endpoint does not route through it, so a change here cannot reach the send path.

## D-032 — Verification is a resource of its own, and its exemption stops at a revocation

**Context:** a registration code goes to a number typed into a form seconds earlier. By
definition it has not consented, so the consent gate (D-003 — registered consent is a precondition
for sending, with an append-only trail) made the message impossible to send: every code came back
`consent_required`, and registration by phone was unreachable by construction.

A caller could work around it by calling `POST /v1/consents` before sending. That works and
is worse than the problem: a signup form is anonymous and proves nothing about the number, so anyone could type a stranger's number, abandon the form, and leave
that number recorded as having consented — to something it never saw. Nothing revoked it
afterwards, and since consent had no type, it also opened the gate for every other message the
caller sends.

Two shapes were on the table: a `purpose: "otp"` field on `POST /v1/messages`, or a resource of
its own.

**Decision:** a resource of its own, `POST /v1/verifications`, and the reason is narrower than
"separating concerns". **The consent exemption is only safe while the body is not the caller's.**
With a field on the send endpoint, any service holding a key could mail any text past the gate by
setting a boolean; the gate would be honour. Here the caller sends a code and the gateway composes
the sentence around it from a template it owns, so the exemption is bound to a message this side
wrote. It is the shape Twilio Verify uses, for the same reason.

Four things follow, and each was a decision rather than a detail:

- **The exemption applies at both consent checks.** Acceptance and the worker's re-check read one
  function. An exemption at the door alone would answer `202` and let the worker cancel the send
  seconds later — a failure with no error anywhere the caller can see.
- **It exempts `none` and never `revoked`.** "Never consented" and "asked to stop" sit next to
  each other in an enum and are opposite in law: STOP is absolute for the carrier, and the
  provider refuses the send anyway (D-025 — a permanent opt-out error from the provider records
  the revocation in the trail).
- **The caller generates the code.** The gateway sends it, never stores it, never checks it, and
  there will be no `check` counterpart. The caller's idempotency key should carry a digest of the code rather
  than the code, because `messages.idempotency_key` is never purged while bodies are purged at 30
  days (D-014 — maintenance sweeper and retention purge run on the beat) — a 15-minute secret
  would otherwise have outlived its own retention by years.
- **The template is required configuration with no default**, and the boot refuses one that lacks
  a placeholder, leaves GSM-7, or renders past a single segment at its longest substitution. A
  default would be another company's brand going out over the channel the carrier inspects, and
  one accented character halves the segment and doubles the cost of every code (D-026 — Brazil via
  international sending, with revocation living in the API, flagged the same trap).

**Consequences:**
- All four processes load the same settings, so the beat and the events consumer refuse to boot
  without a template they will never use. The alternative — validate only when set, fail at first
  use — is the silent fallback D-026(e) rejected.
- Owning the body means changing the text of a code is a deploy here, not a configuration change
  there. Accepted on purpose; the 45 characters of headroom in the current template are the
  budget for a longer brand.
- The ceiling is 5 per 10 minutes and 15 per hour per destination, counted in Redis. The first
  proposal, 5 per hour, is tighter than a typical login limiter and would fire on
  legitimate traffic rather than abuse.
- **When Redis cannot answer, the send is refused.** An in-memory fallback was considered and
  rejected on behaviour: it starts empty on every outage and lives per process, so it would hand
  a fresh budget to each container exactly while nothing is watching, and read like a limit to
  whoever found it later. The cost is real — a Redis outage stops phone signup — which is why
  `VerificationsUnavailable` exists **and is an alarm in `deploy/observability.yaml`**, not a line
  asking someone to create one by hand. Failing closed is defensible only while the closure is
  visible, so the argument and the alarm ship together (D-029 — the AWS surroundings are
  CloudFormation templates, with the number left out).
- `verification_rate_limited` (429) and `verification_unavailable` (503) stay distinct because
  the caller maps refusals by code: one means wait, the other means retry.
- A replay does not consume a slot. The caller retries on network failure under the same key, and
  charging each attempt would let a flaky connection lock a person out of signing up.
- `purpose` is persisted and read by both gates but **not** exposed on `GET /v1/messages/{id}`.
  Adding a field to a response the caller already parses is a contract change; widening later is
  additive and narrowing is not.
- **A refusal after the ceiling was taken gives the slot back.** The ceiling is consumed before
  the accept path runs, so an unknown sender number, a revocation or a country not served would
  otherwise spend a real person's budget on a mistake that was never theirs — one typo in the
  caller's `from_number` locking a user out of signing up for ten minutes. The refund is best
  effort: failing to give a slot back must not turn a 400 into a 503, and the slot expires with
  its window regardless. The same path returns the slot when two concurrent requests under one
  idempotency key both pass the replay check and only one creates anything.
- The route spends money behind a signup form that is usually anonymous. A limiter in front of the form is a second line
  and not a substitute — this gateway does not rely on it.

## D-033 — API keys carry no scope, and that is an accepted risk while every caller is trusted

**Context:** D-001 (internal services authenticate with a static API key, and the caller's identity
is persisted on the message) settled the *mechanism* and left the *authorisation* question
unasked, because there was no caller to authorise differently. Issuing a key to a real caller is the moment that question stops being theoretical: `authenticate`
resolves the key to a service name, and **no route consults that name before answering**. It is
returned and persisted as `messages.requester` and `consent_events.actor`. Whoever holds a key can
therefore send billed messages, register consent on any number, and `DELETE` the consent of any
number — a revocation that takes effect immediately and cancels pending messages. One credential,
money and compliance at once.

The name is not inert, though, and the first draft of this entry said it was. `dispatch_message`
reads `message.requester` twice: to exempt this gateway's own keyword auto-replies from the consent
re-check, and to exempt them from the opt-out revocation (D-025 — a permanent opt-out error from
the provider records the revocation in the trail). Both exemptions key on the literal
`"system:auto-reply"`, and nothing stopped an operator from issuing a key under that name — which
would have sent past a revocation that landed while a message was held, and swallowed the only
opt-out detector Brazil has. So the service name is a **namespace, not a label**: `settings.py`
now refuses to boot on any key whose service name is under the reserved `system:` prefix. The
authorisation surface being empty is a choice; the identity surface being unguarded was a bug.

Scoped keys are what providers at this scale ship: Twilio has Main, Standard and Restricted key
types, Stripe has restricted keys with per-resource read/write grants, and AWS answers the question
with IAM policies attached to the credential rather than with the credential itself. Ours is
therefore the minority position, deliberately.

The alternative that existed is authorisation per route — a set of grants on the key
(`messages:send`, `consents:write`, `consents:revoke`), checked in the same dependency that
already resolves the service. It is not expensive: the mapping would be one more field in
`SMS_API_KEYS`, and the check one line in `authenticate`. What it costs is a contract. Grants are
the sort of thing a caller encodes, an operator forgets to widen, and a deploy discovers at 3am
when a new route answers `403` to a service that used to work. Buying that when every caller
already needs every verb on the list buys nothing.

**Decision:** keys stay unscoped. The blast radius is bounded by the number of keys and by who
holds them, not by what a key may do. Three things follow, and they are the price of the choice
rather than notes about it:

- **One key per consuming service, never a shared one.** The name is the only attribution that
  exists; two services behind one key are one row in every audit answer.
- **The review trigger is a narrower caller.** The first service that needs *less* than the full
  list is when scope stops being deferrable — not a date, not a milestone.
- **A leaked key is rotated here**, by changing `SMS_API_KEYS` and redeploying. Deleting the value
  from a file does not help: the commit that carried it still does. Rotation is manual, as D-001
  said it would be.
- **The map is validated at boot, because the alternatives all fail silently.** An empty value
  authenticates a request that sends no header at all (`compare_digest(b"", b"")` is true), which
  is what an unresolved secret-manager reference looks like; a name under `system:` is the
  escalation above; two services sharing a value make `requester` follow dict order, which would
  quietly undo the one-key-per-service rule that everything here rests on. Each is a refusal to
  start, on the D-026(e) precedent (the per-country price is required, with no default).

**Consequences:** the consent trail becomes the compensating control, which is why it withholds
the subject columns on read (D-031 — reading consent answers 200 with `none`, and the trail carries
metadata only): an unscoped key that can read the trail should not be able to enumerate who
consented from where. Detection replaces prevention — `consent_events.actor` and
`messages.requester` name the caller behind every write, so an abused key is attributable after the
fact even though nothing stopped it. What this forecloses is any use of an API key as a *user*
credential: no key may ever reach a browser, a mobile app, or anything a person could read, because
there is no grant to narrow it with. And the first time a second service asks for a key, the answer
is not "issue another one" — it is to reopen this entry with a new one.
