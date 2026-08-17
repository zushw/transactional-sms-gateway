# Deploying the AWS surroundings

Three CloudFormation stacks covering the messaging path the gateway needs: the configuration set
and its event plumbing, the alarms, and the IAM policies. Everything is created in **`us-east-1`**
(D-027) — a resource in another region is invisible to the others and the toll-free registration
would restart its queue of up to 15 business days.

This file says **how to run it**. [../docs/deploy-checklist.md](../docs/deploy-checklist.md) stays
the authority on **what to confirm**, including everything below that no template can express.

| Stack | Template | What it creates |
|---|---|---|
| `sms-events` | [events.yaml](events.yaml) | configuration set + SNS event destination, 2 topics, 2 queues, 2 dead-letter queues, subscriptions, topic and queue policies |
| `sms-iam` | [iam.yaml](iam.yaml) | the send policy and the consume policy, as managed policies |
| `sms-alarms` | [observability.yaml](observability.yaml) | on-call topic, the 7 application alarms and the 5 AWS-native ones |

## What is deliberately not here

- **The toll-free number.** Releasing one is permanent and its registration takes up to 15
  business days (D-020), so no `delete-stack` may ever be able to reach it. It enters as the
  `PhoneNumberId` parameter instead.
- **`InternationalSendingEnabled` for Brazil.** The `UpdatePhoneNumber` API supports it;
  `AWS::SMSVOICE::PhoneNumber` exposes no such property. It stays a CLI step — the command is in
  the comment at the top of `events.yaml`.
- **Leaving the sandbox** (production access, monthly spend limit, API rate). Support cases, not
  resources. Same comment.
- **The application runtime** — ECS/Fargate, VPC, ALB, secrets, task definitions. It depends on
  network decisions of whoever operates it, and it is its own round. Nothing here starts a
  container.
- **KMS/SSE** on the topics and queues. Only if policy requires it, and it requires choosing a
  CMK: AWS-managed keys do not work for this path and the discard is silent
  (deploy-checklist.md §2.3).

## Order

The order matters: `iam.yaml` and `observability.yaml` both read `events.yaml`'s exports, so
deploying them first fails on a missing export rather than doing something subtly wrong.

```bash
export AWS_REGION=us-east-1
aws sts get-caller-identity          # confirm the account before creating anything

# 1. Messaging path.
aws cloudformation deploy \
  --stack-name sms-events \
  --template-file deploy/events.yaml \
  --parameter-overrides ConfigurationSetName=sms-gateway

# 2. Permissions. CAPABILITY_NAMED_IAM because the managed policies have fixed names.
aws cloudformation deploy \
  --stack-name sms-iam \
  --template-file deploy/iam.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides EventsStackName=sms-events

# 3. Alarms.
aws cloudformation deploy \
  --stack-name sms-alarms \
  --template-file deploy/observability.yaml \
  --parameter-overrides EventsStackName=sms-events OnCallEmail=oncall@example.com
```

`aws cloudformation deploy` is create-or-update and reports `No changes to deploy` when there is
nothing to do, so re-running it is safe. Validate before applying:

```bash
make lint-infra        # offline, no credentials, runs in CI
```

## Parameters worth setting deliberately

| Parameter | Stack | Default | Why you might change it |
|---|---|---|---|
| `ConfigurationSetName` | events | `sms-gateway` | Must equal `SMS_AWS_CONFIGURATION_SET`. **Changing it after the fact replaces the resource** and breaks delivery silently — see below |
| `PhoneNumberId` | events, iam | `*` | The default matches any number in the account, which is what lets the stacks deploy before the number exists. Narrow it to the real id once it does |
| `QueueNamePrefix` | events | `sms` | Produces `sms-dlr` and `sms-inbound`. Change it to run two environments in one account |
| `ProviderDimension` | alarms | `aws` | Must equal `SMS_PROVIDER`, or every application alarm watches a series nothing writes to |
| `MetricsNamespace` | alarms | `SmsGateway` | Must equal `SMS_METRICS_NAMESPACE` |
| `OnCallEmail` | alarms | *(empty)* | AWS emails a confirmation link a human must click. Until then the topic has no subscriber and every alarm notifies nobody |
| `PermanentFailureMinimumVolume` | alarms | `20` | Dispatches per 15 minutes before the failure-ratio alarm means anything. Raise it if normal traffic is higher |

## Wiring the application

The queue URLs and the configuration set name come out of the events stack:

```bash
aws cloudformation describe-stacks --stack-name sms-events \
  --query 'Stacks[0].Outputs' --output table
```

Set `SMS_AWS_CONFIGURATION_SET`, `SMS_AWS_DLR_QUEUE_URL` and `SMS_AWS_INBOUND_QUEUE_URL` from
those outputs, plus `SMS_PROVIDER=aws` and `SMS_AWS_REGION=us-east-1`. Attach `SendPolicyArn` to
the identity running the worker and `ConsumePolicyArn` to the one running the events consumer.

## Confirming it actually works

`cfn-lint` proves the templates are well formed. It cannot prove events flow — no test can
exercise an IAM or topic policy. Two steps do:

```bash
make smoke-aws-dry     # free; validates credentials, region, number and configuration set
make smoke-aws         # simulator numbers; sends, then watches the queue for the reports
```

A hang at `dlr_timeout` means a topic or queue policy is wrong, not that the code is broken.
Record which `messageStatus` the success path emits — `DELIVERED` or only `SUCCESSFUL`. That is
open question **R1** in the roadmap and one real send settles it.

Then confirm the metrics arrive, because every application alarm depends on it: after the first
send, look for the `SmsGateway` namespace under CloudWatch → Metrics. EMF is extracted at log
*ingestion*, so a pipeline that does not deliver those stdout lines into CloudWatch Logs produces
no metrics and no error — and the alarms sit in `INSUFFICIENT_DATA`, which on a dashboard looks
much like quiet.

Finally, induce alarm 5. Stop the beat, confirm `sms-alarms-dead-beat` fires within 15 minutes,
start it again. It is the only alarm here whose missing-data treatment is `breaching`, and an
alarm whose treatment was never exercised is a guess.

## When it does not work

**Nothing arrives on the queues.** Almost always a policy, in this order:

1. Is `SMS_AWS_CONFIGURATION_SET` the name this stack created? A send that names no configuration
   set, or a different one, emits no event at all — silently.
2. Does the delivery-report topic policy still condition on the *current* configuration set ARN?
3. Does the queue policy still name its topic? Subscribing by hand outside CloudFormation does not
   write it.

**Delivery stopped after a change to `ConfigurationSetName`.** That property is `createOnly`:
CloudFormation replaced the configuration set, the new one has a different ARN, and the topic
policy scoped to the old ARN now denies every publish. Nothing errors. Re-deploy so the policy
picks up the new ARN, and confirm with `make smoke-aws`.

**Someone edited a resource in the console.** That is what drift detection is for:

```bash
aws cloudformation detect-stack-drift --stack-name sms-events
aws cloudformation describe-stack-resource-drifts --stack-name sms-events \
  --stack-resource-drift-status-filters MODIFIED DELETED
```

It is not automatic — nothing runs it for you. Run it after any incident someone fixed by hand.

**An alarm never leaves `INSUFFICIENT_DATA`.** Either the metrics are not reaching CloudWatch (see
above), or a dimension does not match: `ProviderDimension` must equal `SMS_PROVIDER` and
`MetricsNamespace` must equal `SMS_METRICS_NAMESPACE`. A CloudWatch dimension that matches no
metric raises nothing at all.

## Deleting

`delete-stack` on `sms-events` removes the configuration set, and delivery events stop. The
toll-free number is untouched — it was never a resource of the stack, which is the entire reason
it is a parameter. Delete `sms-alarms` and `sms-iam` first: both import `sms-events`'s exports,
and CloudFormation refuses to delete a stack whose exports are still in use.
