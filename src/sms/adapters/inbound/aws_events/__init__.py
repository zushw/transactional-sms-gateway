"""SQS consumer process for AWS End User Messaging events (delivery reports and inbound SMS).

AWS does not call a webhook: a configuration set publishes delivery events to an SNS topic and
the number publishes inbound messages to another, each fanned out to an SQS queue. This
package polls those queues and drives the same use cases the Twilio webhook drives.

Run it as its own process: ``python -m sms.adapters.inbound.aws_events``.
"""
