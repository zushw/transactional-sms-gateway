# Roadmap

Where the gateway has been and where it is going. This file answers "is X built?" and "what is
left?"; it does not repeat *why* a choice was made — that is [decisions.md](decisions.md) — nor
how the system works today, which is [design.md](design.md).

Milestones are ordered as they happened, anchored to the decision log (D-nnn). A milestone is
`Done` only when the behaviour is implemented **and** covered by tests that fail if it regresses.
Work that depends on a real provider account is tracked separately in §3, because "implemented"
and "observed in production" are different claims and conflating them would be dishonest.

| Status | Meaning |
|---|---|
| ✅ | Done: implemented, tested, documented |
| ⏳ | Blocked on something outside the code (account provisioning, calendar, legal) |
| 📋 | Planned: agreed, not started |

---

## 1. Delivered surface

What exists today, in one view.

| | |
|---|---|
| **HTTP endpoints** | 10 — 2 messages, 3 consents, 1 verification, 2 Twilio webhooks, 2 probes |
| **Use cases** | 12 — send, dispatch, get, register/revoke/read consent, status event, inbound, release held, sweep, purge |
| **Providers** | 3 behind one port — AWS End User Messaging, Twilio, fake |
| **Processes** | 4 — API, worker, beat, AWS events consumer |
| **Tables** | 4, over 5 hand-written reversible migrations |
| **Metrics** | 14, as CloudWatch EMF on stdout from all four processes; 13 alarms in the templates — 8 on application metrics, 5 on the queues and DLQs |
| **Tests** | 463 — unit (domain, no mocks), integration (testcontainers), architecture (import-linter) |
| **Infrastructure** | 3 CloudFormation templates — messaging path, alarms, IAM; validated in CI |
| **Quality gates** | ruff format + lint, mypy strict, import-linter, cfn-lint, branch coverage floor 90% (~92%), pip-audit |
| **Docs** | README, design, decisions (33 ADRs), deploy checklist, this roadmap |

---

## 2. Milestones delivered

### M1 — Foundation ✅

Ports & adapters with the domain kept free of infrastructure, and the schema designed up front.

| Item | Status | Ref |
|---|---|---|
| Ports & adapters layout; manual composition root | ✅ | D-005 |
| Import contracts enforced in CI *and* as a pytest test (2 contracts) | ✅ | D-005 |
| `phonenumbers` + `zoneinfo` admitted into the domain as pure computation | ✅ | D-005 |
| Single synchronous stack (SQLAlchemy 2.0 + psycopg 3), no duplicated async layer | ✅ | D-004 |
| All four tables created in migration 0001; models mirror them from day one | ✅ | D-010 |
| Static API key per calling service, constant-time compare, requester persisted | ✅ | D-001 |
| Single error contract `{code, message, details, request_id}` | ✅ | — |
| `X-Request-ID` propagated and bound to every log line (pure-ASGI middleware) | ✅ | — |
| Design and decision docs versioned in the repository | ✅ | D-009 |

### M2 — Acceptance path ✅

The synchronous half: validate, price, decide, persist, enqueue — no provider call.

| Item | Status | Ref |
|---|---|---|
| E.164 value object; masked rendering used by logs and error payloads alike | ✅ | — |
| GSM-7/UCS-2 segmentation (160/153, 70/67; extended chars cost 2 septets) | ✅ | — |
| Estimated cost = segments × per-segment price, in `Decimal` | ✅ | — |
| Consent as a precondition, append-only trail, status derived from the latest event | ✅ | D-003 |
| Quiet hours: hold with `scheduled_at` instead of rejecting; `urgent` bypasses | ✅ | D-002 |
| Idempotency: unique key + sha256 payload fingerprint | ✅ | D-007, D-011 |
| Replay → 200 with the original result; key reuse with a different payload → 409 | ✅ | D-007 |
| Concurrent same-key race arbitrated by the unique constraint, loser replays | ✅ | D-013 |
| Replay evaluated **before** the consent gate and the country gate | ✅ | D-013, D-026 |

### M3 — Delivery path ✅

The asynchronous half: the worker, its retry budget and the jobs that keep the queue honest.

| Item | Status | Ref |
|---|---|---|
| Celery `send` + `events` queues; beat with three schedules | ✅ | — |
| Crash guard: `sending` committed before the provider call; no SID → never resent | ✅ | D-006 |
| Transient error → back to `queued`, exponential backoff with full jitter | ✅ | D-012 |
| Retries exhausted → `failed` with `retries_exhausted` | ✅ | D-012 |
| Redis token bucket in Lua, per sender number, injected clock | ✅ | D-008, D-015 |
| Waiting for an MPS token does not consume the transient-error retry budget | ✅ | D-015 |
| Sweeper: stalled `sending` → `failed reconciliation_required`; orphaned `queued` → re-enqueued | ✅ | D-014 |
| Daily body retention purge (outbound and inbound), 30 days | ✅ | D-014 |
| Consent re-checked at dispatch; anything revoked while waiting is cancelled | ✅ | D-003 |
| Graceful shutdown on all four processes (lifespan, warm shutdown, SIGTERM flag) | ✅ | — |

### M4 — Twilio, events and inbound ✅

| Item | Status | Ref |
|---|---|---|
| `TwilioSmsProvider` with an explicit timeout on every call | ✅ | D-016 |
| Error classification by HTTP status; raw Twilio code preserved | ✅ | D-016 |
| `X-Twilio-Signature` validated synchronously, fail-closed 403, proxy-aware base URL | ✅ | D-017 |
| Every delivery report stored with an `applied` flag; duplicate/retroactive ignored | ✅ | D-017 |
| Report arriving before the SID commits: bounded retry, then recorded `unmatched` | ✅ | D-017 |
| Keyword families STOP/START/HELP, exact match after trimming, case-insensitive | ✅ | D-018 |
| STOP records the revocation and cancels pending in the same transaction | ✅ | D-018 |
| HELP/START auto-replies behind a flag, default off, exempt from the consent gate | ✅ | D-018 |
| Auto-reply idempotency key `auto-reply:<sid>` — a duplicated webhook never doubles | ✅ | D-018 |
| Non-keyword inbound archived for audit only | ✅ | D-018 |
| Smoke script, legacy and live modes | ✅ | D-019 |

### M5 — AWS End User Messaging ✅

A second provider behind the same port. The send path is shared; only the event
path differs.

| Item | Status | Ref |
|---|---|---|
| Toll-free chosen over 10DLC (throughput, lead time, carrier-managed opt-out) | ✅ | D-020 |
| `AwsSmsProvider`; `ConfigurationSetName` on **every** call | ✅ | D-022 |
| SDK retry switched off (`total_max_attempts=1`) so no send duplicates invisibly | ✅ | D-022 |
| Classification by modeled error code + `Reason`, never by HTTP status | ✅ | D-022 |
| Last-resort branch for an unmodeled 5xx (botocore falls back to `Error.Code`) | ✅ | D-022 |
| SNS → SQS → dedicated consumer; no public AWS-facing endpoint exists | ✅ | D-021 |
| SQS message deleted **only after** the use case commits | ✅ | D-021 |
| DLR/dispatch race released early with a short visibility timeout, never a poison pill | ✅ | D-021 |
| Both subscription shapes handled (with and without the SNS envelope) | ✅ | D-021 |
| Terminality from the status mapping, not from `isFinal` | ✅ | D-021 |
| All 18 documented `messageStatus` values classified; nothing invented (2 tests pin both) | ✅ | D-021 |
| Migration 0003, purely additive: `provider` column, widened status and error codes | ✅ | D-023 |
| Downgrade fails loudly rather than truncating diagnostic data | ✅ | D-023 |
| Provider opt-out block appends a revocation, channel `provider_block` | ✅ | D-025 |
| Opt-out surfaced as a neutral typed field; Twilio 21610 detected for the first time | ✅ | D-025 |
| `system:auto-reply` blocks excluded — they say nothing about user intent | ✅ | D-025 |
| Smoke via DryRun + simulator numbers, including the async-failure path | ✅ | D-024 |
| Every resource in `us-east-1` | ✅ | D-027 |

### M6 — Brazil as a configurable destination ✅

| Item | Status | Ref |
|---|---|---|
| Country scope is configuration (`SMS_ALLOWED_COUNTRY_CODES`), default US-only | ✅ | D-026 |
| The "which countries" rule moved out of `PhoneNumber` into `SendMessage` | ✅ | D-026 |
| `unsupported_destination_country` (400) instead of a misleading `invalid_phone_number` | ✅ | D-026 |
| Per-country quiet hours (US 8–21; BR 9–22, Sundays closed) — overridable | ✅ | D-026 |
| Per-country price; settings **refuse to boot** for an allowed country with no price | ✅ | D-026 |
| Opt-out for Brazil lives in the API, satisfying LGPD Art. 8 §5 and AWS's requirement | ✅ | D-026 |
| Foreign senders on inbound parsed rather than discarded | ✅ | D-026 |
| Portuguese opt-out keywords honoured; opt-in `SIM` deliberately dropped (fails open) | ✅ | D-026 |
| Accent → UCS-2 → halved segment: locked by a test, flagged in the deploy checklist | ✅ | D-026 |
| Country gate ordered after the replay check, before the timezone requirement | ✅ | D-026 |

### M7 — Privacy, security and delivery hardening ✅

| Item | Status | Ref |
|---|---|---|
| PII masking as a structlog processor: every field, any depth | ✅ | — |
| PII masking as a stdlib `logging` filter — covers uvicorn's access log | ✅ | D-026 |
| The mask matches any E.164 **and** `%2B` (the opt-out path carries the number URL-encoded) | ✅ | D-026 |
| Masking cached: it was re-parsing a number on every log line | ✅ | D-026 |
| A message body never appears at INFO level | ✅ | — |
| Container runs as a non-root user; secrets only via environment/secret manager | ✅ | — |
| `pip-audit` over the **shipped** dependency set, as its own CI job + weekly schedule | ✅ | — |
| Branch coverage with a `fail_under` floor of 90%, enforced by CI | ✅ | — |
| `X-API-Key` declared as an OpenAPI security scheme (spec advertises it; Swagger authorizes) | ✅ | — |
| AWS wire-format conformance audited field by field against the official reference | ✅ | D-021 |


### M8 — Observability ✅

The system emitted logs only, and the five operational alarms existed as prose quoting log event
names. Two of the conditions they describe are *absences*, which no log line reports.

| Item | Status | Ref |
|---|---|---|
| Metrics as CloudWatch EMF on stdout — works in all four processes, no new dependency | ✅ | D-028 |
| Derived from the existing log events by a table, so no use case knows metrics exist | ✅ | D-028 |
| The five checklist alarms all have a metric, each pinned by a test on the real code path | ✅ | D-028 |
| `sweep_completed` made unconditional: the dead-beat alarm was unimplementable without it | ✅ | D-028 |
| `held_messages_released` documented as traffic, explicitly **not** a heartbeat | ✅ | D-028 |
| All 8 `DispatchOutcome` values counted; a test fails if a new outcome lands without a metric | ✅ | D-028 |
| HTTP latency, dimensioned by route **template** — the first measurement of design.md's p95 | ✅ | D-028 |
| Metrics processor ordered before the PII mask, so a dimension cannot bypass it | ✅ | D-028 |
| `SMS_LOG_LEVEL` above INFO refuses to boot: it would disable the alarms silently | ✅ | D-028 |
| Unmapped AWS vocabulary and non-terminal status events surfaced (the R1 diagnostic) | ✅ | D-021, D-028 |
| Checklist §6 rewritten from prose into 7 alarm definitions, with missing-data treatment | ✅ | D-028 |

Creating the alarms in CloudWatch is deliberately **not** claimed here: it is operational, tracked
in [deploy-checklist.md](deploy-checklist.md) §6.2, and the checklist asks for alarm 5 to be
verified by inducing it — an alarm whose missing-data treatment was never exercised is a guess.

### M9 — The AWS surroundings as templates ✅

The checklist expressed the provisioning order and the policy traps as prose to be followed by
hand. The most important step of it — the configuration set — fails **silently** when skipped or
mistyped, which is the shape of instruction most likely to be skipped and least likely to be
noticed.

| Item | Status | Ref |
|---|---|---|
| Configuration set + SNS event destination, topics, queues, DLQs, subscriptions | ✅ | D-029 |
| Both topic policies, each conditioned on the ARN its path actually publishes through | ✅ | D-029 |
| Queue policies written explicitly; the subscription ordered after them | ✅ | D-021, D-029 |
| `RawMessageDelivery` asymmetric on purpose, with the reason beside each value | ✅ | D-021 |
| `maxReceiveCount` held above the consumer's lookup budget, commented on both sides | ✅ | D-021 |
| The 7 application alarms, with the dead beat's `breaching` treatment | ✅ | D-028, D-029 |
| Stalled-queue and non-empty-DLQ alarms on both paths | ✅ | D-029 |
| Silent publish loss gated on send traffic, since SNS emits nothing when idle | ✅ | D-029 |
| Send and consume as separate managed policies, following the process split | ✅ | D-029 |
| The toll-free number kept **out** of the stack, as a parameter | ✅ | D-020, D-029 |
| `cfn-lint` as a dev dependency, `make lint-infra`, and a CI step | ✅ | D-029 |
| `deploy/README.md`: order, parameters, wiring, drift detection, what to do when it breaks | ✅ | D-029 |

`cfn-lint` proves the templates are well formed, not that events flow; what a real deployment
showed is tracked in §3.

### M10 — Who consented, not just which service reported it ✅

The trail answered "this number consented to this text, at this instant" and could not answer
"which person clicked, from which address" — the second question of any contestation. A caller that keeps no consent table of its own leaves that answer held nowhere.

| Item | Status | Ref |
|---|---|---|
| Three nullable subject columns; migration 0004, additive | ✅ | D-030 |
| Outside the `GRANTED` validation — keyword consent has no subject | ✅ | D-030 |
| `subject_ref` and the user-agent opaque; `subject_ip` validated as one address | ✅ | D-030 |
| An `X-Forwarded-For` chain is rejected **at any length**, and never repaired | ✅ | D-030 |
| IPv4-mapped stored unmapped; explicit `null` accepted like an absent key | ✅ | D-030 |
| The subject never reaches a log line, pinned by a test | ✅ | D-030 |
| The rejected value is not echoed back in the error payload | ✅ | — |
| `downgrade` drops the columns; the one-way loss is declared, not hidden | ✅ | D-030 |



### M11 — Consent is readable, not only writable ✅

The state was computed inside the gate since M2 and reachable from nowhere. Two consumers needed
it: the Brazilian opt-out control, and the caller that wants to show an opt-in control instead of
an error.

| Item | Status | Ref |
|---|---|---|
| `GET /v1/consents/{phone}` — `granted` / `revoked` / `none`, `200` for a number never seen | ✅ | D-031 |
| `404` keeps its meaning: the route or resource is not there | ✅ | D-031 |
| Trail behind `?include_trail=true`, capped at 50, newest first | ✅ | D-031 |
| Metadata only — no consent text, no subject columns, while keys have no scope | ✅ | D-030, D-031 |
| Status and trail from **one** ordered read, so they cannot contradict each other | ✅ | D-031 |
| `null` (not asked) and `[]` (asked, nothing) kept apart | ✅ | D-031 |
| A trail past the cap reports `truncated`, so the missing opt-in grant is visible | ✅ | D-031 |
| Read as a narrow read model: write invariants are not re-run on the read path | ✅ | D-031 |
| Every read logged with the calling service, like both write paths | ✅ | D-031 |
| The number masked in the access log **with a query string after it** | ✅ | D-026 |
| Documented as no substitute for the 422 at send time | ✅ | D-003, D-031 |



### M12 — A code can reach a number that has not consented ✅

Registration by phone was unreachable by construction: the code goes to a number typed seconds
earlier, so the consent gate refused every one. The workaround is recording consent
from an anonymous form — a record nobody gave.

| Item | Status | Ref |
|---|---|---|
| A resource of its own; the body composed here, never sent by the caller | ✅ | D-032 |
| The exemption applied at **both** consent checks, from one rule | ✅ | D-032 |
| Exempt from `none`, never from `revoked` | ✅ | D-025, D-032 |
| Template required, with the boot refusing a non-GSM-7 or multi-segment one | ✅ | D-026, D-032 |
| Checked at its longest substitution, not a convenient one | ✅ | D-032 |
| Ceiling of 5/10min and 15/hour per destination, both windows read before either is written | ✅ | D-032 |
| Unable to count, the route refuses — and the refusal is a metric **and an alarm** | ✅ | D-029, D-032 |
| A replay costs no ceiling slot | ✅ | D-007, D-032 |
| A refusal after the ceiling was taken gives the slot back | ✅ | D-032 |
| A template with an unknown placeholder refuses to boot legibly, not by traceback | ✅ | D-032 |
| `purpose` persisted and read by both gates, kept out of the HTTP contract | ✅ | D-032 |



---

## 3. Validation status

Two different claims, kept apart on purpose.

### Validated against real provider traffic ✅

Everything here was observed, not asserted.

| What | Evidence |
|---|---|
| Twilio authentication and the adapter's request/timeout handling | live API, trial account (D-019) |
| Error classification with real codes: 572002, 572006, and a genuine **21610** after a real STOP | live API (D-019) |
| `X-Twilio-Signature` validated with the account's real secret, end to end into the worker | live traffic (D-019) |
| Physical delivery: `sent` → `delivered` in 2s, through tunnel + queue + worker into the trail | live traffic (D-019) |
| A real STOP from a handset: Twilio replied itself **and** forwarded to our webhook | live traffic (D-018) |

Also observed on AWS with a real send through a toll-free number: `SUCCESSFUL` arrives first and
`DELIVERED` about twenty seconds later, so keeping `SUCCESSFUL` non-terminal (D-021) costs nothing on
that route. It is one message to a US handset, not a sample. The messaging and IAM stacks have been
deployed to a real account.

### Still open ⏳

| # | Open question | Resolution | Interim mitigation |
|---|---|---|---|
| R2 | Does `STOP` reach the inbound topic on toll-free? | observe real traffic | D-025 closes the trail from the send-time opt-out error either way; in Brazil it is the *only* detector |
| R4 | Real cost per segment and real MPS | first invoice; number's reported throughput | both are configuration, not code |
| R6 | Do the alarms deploy and evaluate? | deploy the alarm stack and induce alarm 5 | `cfn-lint` runs in CI; the silent-publish-loss alarm's metric-math expression has never been evaluated by CloudWatch |

---

## 4. Planned

| # | Item | Why |
|---|---|---|
| P3 | Message search (`GET /v1/messages` with filters and pagination) | support cannot answer "did this number get it?" without SQL |
| P4 | Operations runbook | reconciliation, DLQ, the AWS 30-day opt-out window, provider switch drain |
| P5 | A heartbeat for the Celery `events` queue, and container probes for the processes that serve no HTTP | what M8 left uncovered |
| P6 | The consent subject on revocation too | the same "which account clicked" question `POST` now answers |
| P7 | An index on `consent_events.subject_ref` | the data-subject lookup is a sequential scan over a table that is never purged |
| P9 | Stop the OpenAPI advertising a `422` the app never returns | FastAPI adds it to every route with a path or query parameter, while the handler answers `400 validation_error` |
| P11 | A `.dockerignore` | the image is clean only because the Dockerfile copies named paths |
| P12 | Pin the constant-time comparison in `authenticate` | no test fails if `secrets.compare_digest` becomes `==` |
| P13 | Resolve origination identities at boot | AWS does not resolve an E.164 number to its phone-number resource when authorizing, so an IAM policy scoped to that resource denies a send made in the E.164 form; today the map in `SMS_AWS_ORIGINATION_IDENTITIES` is typed by hand |

The application runtime — ECS/Fargate, VPC, ALB, secrets, task definitions — is not codified: it
depends on network decisions of whoever operates the gateway.
