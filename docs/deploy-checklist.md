# Deploy checklist

Preconditions and steps for putting the gateway into production. Items marked **[legal]** or
**[operational]** are outside the code by scope decision.

An `[x]` here means the step was **done and verified**, with the evidence named on the line
itself — never that it looks done or is planned. Most items assert something about an account, and
those stay open until someone has looked at the account: a shipped code half does not tick them.
A few are preconditions of a different kind — a decision to take, a property of the artifact being
deployed — and those close here, with the entry or the command that closed them named.

Two provider paths are supported. Section 2 covers AWS End User Messaging (the chosen provider,
D-020/D-027); section 3 covers Twilio, which stays valid as the rollback target and for anyone
running the gateway against Twilio. Do section 1 either way.

## 1. Compliance (blocking — before any real send)

- [ ] **[legal]** TCPA/CTIA review of the consent flow, of the text shown at opt-in, and of the
      messaging policy. The code implements the mechanics; it does not constitute legal
      compliance. Keep the exact opt-in text under version control: message
      types that callers send must be covered by it.
- [ ] **[operational]** Number registration completed with the chosen provider (toll-free
      registration on AWS, or brand + campaign in the TCR via Twilio for 10DLC).
- [ ] Record the **real throughput assigned to the number** and set `SMS_DEFAULT_MPS` /
      `SMS_MPS_OVERRIDES` accordingly (the default of 4 is a development guess; an AWS toll-free
      number starts at 3 MPS).
- [ ] If Brazil is in scope (D-026): confirm the app exposes an opt-out control that calls
      `DELETE /v1/consents/{phone}`. There is no inbound STOP on international sending, and AWS
      requires an alternative opt-out method. Portuguese message templates must be written
      **without accents** — one accented character halves the segment size and doubles the bill.

## 2. AWS End User Messaging

Everything below is created in **one region** (D-027; the examples use `us-east-1`). A resource created in another region is
invisible to the others, and the toll-free registration would restart its queue of up to 15
business days. Confirm the region selector in the console, and `AWS_REGION` in the shell, before
each step.

### 2.1 Account guardrails

- [ ] A Cost budget with an alert (e.g. US$ 5/month at 80%). The SMS sandbox already caps SMS
      spend at US$ 1/month; the budget catches anything else created by accident.
- [ ] `aws sts get-caller-identity` — confirm which account and identity you are operating as.

### 2.2 Number

- [ ] Request the **toll-free** number and complete the registration form. Describe **every**
      intended use at once (one-time passwords / 2FA **and** transactional notifications) and every
      destination country — the use case is locked in at registration and a mismatch can cost the
      number (D-020). Lead time: up to 15 business days.
- [ ] For Brazil: set `InternationalSendingEnabled = true` on the number (console or
      `UpdatePhoneNumber`). No extra monthly fee; billing is per message at the destination rate.
      **Manual, and it stays manual:** `AWS::SMSVOICE::PhoneNumber` exposes no such property, so
      no template can do this even though the API can (D-029). Without it every send to +55 is
      refused while the stacks look healthy.

      ```bash
      aws pinpoint-sms-voice-v2 update-phone-number --region us-east-1 \
        --phone-number-id <id> --international-sending-enabled
      ```
- [ ] `DeletionProtectionEnabled = true` on any production number — releasing one by accident is
      permanent.
- [ ] Note that the Twilio number does **not** port to AWS. The sender the end user sees changes;
      tell the calling services.

### 2.3 Delivery events and inbound (config set → SNS → SQS)

Without a configuration set **no delivery event is emitted at all**, silently, and messages sit in
`sent` forever. This is the single most common failure of the service.

Everything in this section is created by [`deploy/events.yaml`](../deploy/events.yaml) (D-029);
[`deploy/README.md`](../deploy/README.md) has the commands. Tick each box against the deployed
stack rather than against the template — `cfn-lint` proves the template is well formed, not that
events flow, and §2.6 is what settles that.

- [ ] One configuration set, with an event destination of type SNS matching `TEXT_ALL`.
      The template carries the value, but the resource schema types `MatchingEventTypes` as a
      plain array of strings with **no enum**, so a typo passes every check and matches nothing.
- [ ] Two SNS topics + two SQS queues (delivery reports, inbound), each queue with a dead-letter
      queue and a redrive policy. DLQ retention longer than the source queue's (14 days).
- [ ] Subscriptions: `RawMessageDelivery=true` on the **delivery-report** queue only (the event
      carries its own timestamp); **false** on inbound, whose payload has no timestamp and relies
      on the SNS envelope for ordering (D-021).
- [ ] **Topic policies — the most common cause of "nothing arrives":**
      - the delivery-report topic must allow `sns:Publish` to principal `sms-voice.amazonaws.com`,
        conditioned on `aws:SourceAccount` and the **configuration set** ARN;
      - the inbound topic is published via the number's `TwoWayChannelArn` and does **not** go
        through the configuration set — its policy conditions on the **phone-number** ARN.
- [ ] The queue must accept messages from its topic. Subscribing **through the console** sets this
      up automatically; via the CLI the queue policy has to be edited by hand. The template writes
      it explicitly and orders the subscription after it.
- [ ] If SSE/KMS is required by policy: a symmetric CMK with a key policy for
      `sms-voice.amazonaws.com` (topic) and `sns.amazonaws.com` (queue). AWS-managed keys do not
      work here and the discard is silent. **Not in the template** — it requires choosing a CMK,
      which is a decision, not a default.

> **Warning:** the topic policy is scoped to the configuration set ARN. Recreating the
> configuration set under a different name **breaks delivery silently** — events simply stop.

### 2.4 IAM

Running on ECS/EC2, use a role and boto3 resolves it — which is why **no AWS credential ever
appears in `.env`**. Running outside AWS, an IAM user with keys is the fallback.

- [ ] Minimum policy — sending requires permission on the number **and** on the configuration set,
      both in the same action. Missing the second yields `AccessDeniedException` without saying
      which one was missing.

[`deploy/iam.yaml`](../deploy/iam.yaml) creates this as **two** managed policies rather than the
single one below: the worker sends and never touches SQS, the events consumer drains SQS and never
sends, so one combined policy grants each process the other's permissions for no reason (D-029).
It creates no role and no user — the trust policy depends on where the processes run, which is the
runtime round's decision. The JSON below is the same grant, kept as the reference for anyone
attaching it by hand.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "sms-voice:SendTextMessage",
      "Resource": [
        "arn:aws:sms-voice:us-east-1:ACCOUNT:phone-number/*",
        "arn:aws:sms-voice:us-east-1:ACCOUNT:configuration-set/sms-gateway"
      ]
    },
    {
      "Effect": "Allow",
      "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility",
                 "sqs:GetQueueAttributes"],
      "Resource": [
        "arn:aws:sqs:us-east-1:ACCOUNT:sms-dlr",
        "arn:aws:sqs:us-east-1:ACCOUNT:sms-inbound"
      ]
    }
  ]
}
```

### 2.5 Quotas (open one Support case with all of them)

A new account starts sandboxed. Use "Add another request" to ask for these together:

- [ ] Production access (`SMS Production Access`).
- [ ] Monthly spend limit (`TextMessageMonthlySpend`) — starts at US$ 1/month; request headroom
      over projected spend. Verify with `DescribeSpendLimits` before going live: forgetting this
      stops production on the first dollar.
- [ ] `SendTextMessage` API rate (starts at 1 RPS — not enough for any worker parallelism).

### 2.6 Smoke (D-024)

Run in the sandbox, before production access, with the simulator numbers — nothing reaches a
carrier and the cost is effectively zero.

- [ ] `make smoke-aws-dry` passes (`DryRun` only; validates credentials, region, origination
      number and configuration set at no cost).
- [ ] `make smoke-aws` ends in `smoke_ok` with two final events. A hang at `dlr_timeout` means the
      topic or queue policy is wrong (2.3), not the code.
- [ ] End to end through the application: a message sent via the API to `+14254147755` reaches
      `delivered`, and one to `+14254147167` reaches `undelivered`. That last transition is the
      proof the whole circuit closed: config set → SNS → SQS → consumer → database.
- [ ] Run `make smoke-aws --watch-queue` **or** the `aws-events` service, never both — they
      compete for the same queue.
- [ ] **Record which `messageStatus` the success path actually emits** — `DELIVERED` or only
      `SUCCESSFUL`. The mapping treats `SUCCESSFUL` as non-terminal on purpose (D-021), so if the
      route emits only `SUCCESSFUL`, every message stays in `sent` and the 73-hour alarm fires on
      all of them. This smoke is the cheap way to find out; note the answer in D-021.

### 2.7 Application configuration

- [ ] `SMS_PROVIDER=aws`, `SMS_AWS_REGION=us-east-1`, `SMS_AWS_CONFIGURATION_SET`.
- [ ] `SMS_AWS_DLR_QUEUE_URL` and `SMS_AWS_INBOUND_QUEUE_URL` (only the events consumer reads
      these).
- [ ] `SMS_FROM_NUMBERS` / `SMS_DEFAULT_FROM_NUMBER` with the AWS number.
- [ ] `SMS_PRICE_PER_SEGMENT_USD` reflecting base + carrier fee, not just the base; revisit after
      the first invoice. For Brazil, `SMS_PRICE_PER_SEGMENT_USD_BY_COUNTRY` is **mandatory** —
      settings refuse to boot with an allowed country that has no price, precisely so Brazilian
      messages are not silently costed at the US rate.

## 3. Twilio

- [ ] **Adapter smoke (D-019):** once the account has an active number, run
      `make smoke-twilio-live` (`SMS_SMOKE_FROM`/`SMS_SMOKE_TO`) — one real send through
      `TwilioSmsProvider`, confirming the SID. This is the first validation of the adapter's happy
      path: OneConsole accounts have no Test Credentials, so that path reaches deploy without
      prior execution. (Older accounts with Test Credentials can run `make smoke-twilio` first, at
      no cost.)
- [ ] `SMS_PROVIDER=twilio`, `SMS_TWILIO_ACCOUNT_SID`, `SMS_TWILIO_AUTH_TOKEN` (via secret
      manager, never in a versioned file).
- [ ] `SMS_TWILIO_STATUS_CALLBACK_URL=https://<host>/webhooks/twilio/status`.
- [ ] The number's inbound webhook pointing at `https://<host>/webhooks/twilio/inbound`.
- [ ] `SMS_PUBLIC_BASE_URL=https://<host>` (signature validation behind a proxy, D-017).
- [ ] Decide on auto-replies: Twilio's default answers STOP/HELP/START itself (D-018). Only enable
      `SMS_KEYWORD_AUTO_REPLIES_ENABLED` if Advanced Opt-Out was customized not to reply.
- [ ] **Smoke with a real handset**: send one message, confirm `delivered` via the delivery report,
      send STOP from the phone and confirm the revocation plus a 422 on the next send.

## 4. Infrastructure

- [ ] Postgres 16 with backups and `SMS_DATABASE_URL`; run `alembic upgrade head` before starting
      the new version (migrations are reversible; review them first).
- [ ] Redis with appropriate persistence (`SMS_REDIS_URL`) — the Celery queue lives in it.
- [ ] The application processes (see [design.md](design.md#processes)): API, worker, beat and —
      with AWS — the events consumer. **Exactly one beat.**
- [ ] Probes: liveness `GET /health`, readiness `GET /ready`.
- [ ] TLS terminated at the proxy; the API reachable only from the internal network (plus Twilio,
      if its webhooks are in use — with AWS no public event endpoint exists at all).
- [ ] Decide whether to expose `/docs` and `/openapi.json` (internal API; restrict if the
      perimeter is not trusted).

## 5. Security

- [ ] Generate strong `SMS_API_KEYS` (random, one per consuming service); have a rotation plan.
- [ ] Issue one key per consuming service and hand it over through a secret manager, never through a
      channel that keeps history. A wrong key and a missing key both answer `401 invalid_api_key`, and
      `messages.requester` plus `consent_events.actor` record the service name.
- [x] Know what the key grants before issuing it: keys carry **no scope**. The holder can send
      billed messages, register consent, and delete the consent of any number — the `DELETE`
      revokes immediately and cancels pending messages. It is a credential for money and for
      compliance at once. *Closed 2026-08-27 by D-033 (API keys carry no scope, and that is an
      accepted risk while every caller is trusted), which records the per-route-grant alternative
      that was rejected and names the review trigger: the first caller that needs less than the
      full list.*
- [ ] If a key ever reaches a git history, **rotate it here**; deleting it from the file does not
      help, because the old commit keeps carrying the value.
- [x] Secrets exclusively via environment/secret manager; confirm `.env` ships in neither the
      image nor the repository. *Verified 2026-08-27, both halves: `git log --all -- .env` returns
      nothing and the file is in `.gitignore`; the running image has no `/app/.env`, because the
      Dockerfile copies named paths (`src`, `migrations`, `alembic.ini`, `pyproject.toml`,
      `uv.lock`, `README.md`) and never `COPY .`. Re-check this if a `COPY` is ever widened —
      there is no `.dockerignore` to catch it.*
### 5.1 Issuing a key, in order

- [ ] **Decide where each runtime reads it from.** `SMS_API_KEYS` is a setting of this gateway, and
      the caller needs the same value. `deploy/` has no compute template, so this is the operator's call.
- [ ] **Generate the value at random**, `python -c "import secrets; print(secrets.token_urlsafe(32))"`
      or equivalent, and put it straight into the secret. A value that passes through a chat, a
      ticket, a terminal history or a paste buffer is already a value to rotate.
- [ ] **Write the rotation procedure before the first key exists.** D-001 settled that rotation is
      manual — change `SMS_API_KEYS`, redeploy.
- [ ] **Confirm the value arrived, by the process starting.** The settings refuse to boot on an empty
      key value, on a name under the reserved `system:` prefix, and on a value shared by two services
      (D-033).

- [ ] Dependency CVE audit runs in CI (`make audit` — the `audit` job, on every push/PR plus a
      weekly schedule, since a new advisory needs no commit to become relevant). It audits the
      **shipped** set (`uv export --no-dev`), matching what the Dockerfile installs. A red audit
      job means triage, not a lint failure — that is why it is a separate job.
- [ ] **[operational]** Decide who watches that weekly job and who owns upgrading a flagged
      dependency. To accept a specific advisory deliberately, use
      `pip-audit --ignore-vuln <ID>` and record the reason.
- [ ] Containers run as a non-root user (already in the Dockerfile); keep it that way.

## 6. Operations and observability

- [ ] Collect JSON logs (stdout) — phone numbers are already masked and a message body is never
      logged at INFO.

### 6.1 Application metrics (D-028)

The processes emit CloudWatch EMF on stdout, so these metrics appear in the namespace
`SMS_METRICS_NAMESPACE` (default `SmsGateway`) as soon as the lines reach CloudWatch Logs. No
alarm below can be created before this is confirmed:

- [ ] **Confirm the metrics actually arrive.** After the first send, look for the namespace under
      CloudWatch → Metrics. EMF is extracted at *ingestion*, so a pipeline that does not deliver
      these lines into CloudWatch Logs produces no metrics and no error. If they are absent, the
      fallback is a CloudWatch Logs **metric filter** per event name over the same log group — the
      event names are in the table below, and the numbers are already on the line.
- [ ] Note the cost before enabling in production: each metric-plus-dimension combination is a
      separate billable custom metric (~40 series in the default configuration). Confirm current
      custom-metric pricing; `SMS_METRICS_ENABLED=false` turns the whole thing off.
- [ ] `SMS_LOG_LEVEL` stays at INFO or DEBUG. Above that, the events these metrics derive from are
      dropped before the processor runs — the settings refuse to boot rather than leave the alarms
      quietly disabled.

### 6.1b Verification route

- [ ] `SMS_VERIFICATION_TEMPLATE` set in **every** process, not only the API: all four load the
      same settings and refuse to boot without it (D-032 — verification is a resource of its own,
      and its exemption stops at a revocation).
- [ ] The template matches the text registered with the carrier, character for character. It is
      the message the operator inspects, and the brand in it is what the registration names.
- [ ] Confirm the stack created `<stack>-verification-ceiling-uncountable`
      (`deploy/observability.yaml`). Anything above zero means **phone signup is down** — Redis,
      not the gateway. Failing closed was chosen over an in-memory fallback precisely because the
      closure would be visible, so this alarm is part of that decision rather than a nicety.
- [ ] Watch `VerificationsRateLimited` after go-live. A spike is either an attack on one handset
      or the caller's retry logic misbehaving; both want a human, neither is self-correcting.

### 6.2 The alarms

Every metric carries a `provider` dimension except the HTTP ones. `Sum` is the statistic
throughout; "missing data" is the treatment that matters most and is not the same for all of them.

| # | Alarm | Metric | Period | Condition | Missing data | Why |
|---|---|---|---|---|---|---|
| 1 | Message needs reconciliation | `MessagesRequiringReconciliation` | 5 min | `>= 1` | `notBreaching` | Stuck in `sending` and **never resent** by design (D-006). Check with the provider whether it actually went out before resending by hand; the `provider` dimension says which one to ask |
| 2 | Delivery report matched nothing | `StatusEventsUnmatched` | 15 min | `>= 1` | `notBreaching` | Past the lookup budget, so not the normal dispatch race — either a report for a message we never sent or a SID that never persisted |
| 3 | Permanent failures above normal | `DispatchOutcomes` | 15 min | ratio `> 0.2` | `notBreaching` | Metric math: `outcome=failed_permanent` over the sum of all outcomes. A ratio, not a count — the same absolute number means different things at different volumes. Add a minimum-volume guard so one failure in three sends does not page anyone |
| 4 | Monthly spend limit reached | `AwsQuotaExhausted` | 5 min | `>= 1` | `notBreaching` | Retrying is useless until a human raises the quota (D-022). Every send is failing while this is true |
| 5 | **Dead beat** | `SweepRuns` | 15 min | `< 1` | **`breaching`** | The sweep runs every 5 minutes and now reports itself even when it finds nothing, so three consecutive silences means the beat is gone — and with it the release of `held` messages and the retention purge. `breaching` is the whole point: the absence *is* the signal, and `notBreaching` would disable this alarm exactly when it is needed |
| 6 | Unmapped event vocabulary | `AwsStatusUnmapped` | 1 h | `>= 1` | `notBreaching` | A `messageStatus` outside the 18 documented values. D-021 refuses to promote a status it has not classified, so this is a code change waiting to be made, not a transient |
| 7 | Acceptance latency | `HttpRequestDuration` | 5 min | p95 `> 200` ms | `notBreaching` | The p95 [design.md](design.md) claims. Dimensioned by route template, so `POST /v1/messages` can be watched on its own |

- [ ] Alarms 1–7 created, each pointing at an SNS topic a human actually reads.
      [`deploy/observability.yaml`](../deploy/observability.yaml) creates all seven plus the
      on-call topic (D-029); `OnCallEmail` is optional and, until someone clicks AWS's
      confirmation link, the topic has no subscriber and every alarm notifies nobody.
- [ ] **The dimensions match the running application.** `ProviderDimension` must equal
      `SMS_PROVIDER` and `MetricsNamespace` must equal `SMS_METRICS_NAMESPACE`. A CloudWatch
      dimension that matches no metric raises nothing — the alarm simply stays in
      `INSUFFICIENT_DATA`, which on a dashboard is hard to tell from quiet.
- [ ] **Alarm 5 verified by inducing it**: stop the beat, confirm the alarm fires within 15
      minutes, start it again. An alarm whose missing-data treatment was never exercised is a
      guess — and this is the one whose default (`missing`) would have silently done nothing.

Example, with the treatment that is easy to get wrong:

```bash
aws cloudwatch put-metric-alarm --alarm-name sms-dead-beat \
  --namespace SmsGateway --metric-name SweepRuns --dimensions Name=provider,Value=aws \
  --statistic Sum --period 900 --evaluation-periods 1 \
  --comparison-operator LessThanThreshold --threshold 1 \
  --treat-missing-data breaching \
  --alarm-actions arn:aws:sns:us-east-1:ACCOUNT:sms-ops
```

Two signals are deliberately **not** alarms. `HeldMessagesReleased` only fires when something was
actually due, so it reports traffic and its silence means nothing — it is not a heartbeat, and the
earlier version of this checklist was wrong to pair it with `sweep_completed`. `StatusEventsNotTerminal`
is the **R1** diagnostic (roadmap §3): if it rises while nothing reaches a terminal state, the route
is emitting `SUCCESSFUL` and never `DELIVERED`, and every message is sitting in `sent`. Watch it on
a dashboard during the first real traffic rather than paging on it.

### 6.3 AWS-specific monitoring

These are AWS's own metrics — no application code can emit them. All five are created by
[`deploy/observability.yaml`](../deploy/observability.yaml).

- [ ] AWS-specific monitoring:
      - **age of the oldest message** on both queues, and **a non-empty DLQ is an alert** on both
        dead-letter queues — four alarms. Queue *depth* is deliberately not a fifth: with a healthy
        long-polling consumer depth sits near zero, and a backlog surfaces as age first (D-029);
      - **silent publish loss** (a recreated configuration set, a broken topic policy or KMS
        discards events with no error): empty queues raise nothing on their own, so this is the
        only detection there is. It cannot be a plain `NumberOfMessagesPublished == 0` alarm,
        for two reasons found while codifying it: SNS emits **no datapoint at all** when a topic
        is idle, so the alarm would sit in `INSUFFICIENT_DATA` rather than fire, and on a quiet
        night a working alarm would page anyway. The template gates it on the application's own
        count of successful sends — messages went out, events did not — which is the condition
        actually worth waking someone for. There is **no equivalent for the inbound topic** and
        none is created: nothing the gateway emits predicts inbound arrival, so silence there is
        indistinguishable from nobody having replied. The stalled-queue alarm covers that path.
      - This expression has never been evaluated by CloudWatch , so confirm it reaches `OK` on the first real traffic rather than assuming it.
      - unmapped event vocabulary: alarm 6 above, now a metric rather than a log line to grep.
- [ ] The daily retention job runs at 4am UTC (`purge_message_bodies`); confirm it ran after the
      first day. A dead beat (alarm 5) means this stopped too.
- [ ] Postgres backup/retention aligned with the 30-day message-body policy (old backups also
      contain PII).

## 7. Rollback

- [ ] The previous image is available; `alembic downgrade` tested for the release's migration
      (downgrades that narrow columns fail on purpose when the stored data no longer fits).
- [ ] Queued messages survive a deploy (Redis is outside the containers' lifecycle); workers do a
      warm shutdown (finishing the in-flight task) on SIGTERM.
- [ ] **Switching providers requires draining.** `from_number` is resolved and persisted at
      acceptance, and `held` messages can wait hours. Before flipping `SMS_PROVIDER`, confirm
      **zero `held`/`queued` messages carry the old provider's sender number** — otherwise their
      dispatch reaches the new adapter with an unmapped number and fails in bulk. The same applies
      in reverse when rolling back.
- [ ] Keep the old provider's number and webhook active until in-flight delivery reports have
      drained. With AWS, keep the events consumer running during a rollback to Twilio — reports
      for already-sent messages keep arriving.
