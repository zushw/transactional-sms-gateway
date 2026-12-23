# Diagrams

The flows of the gateway, drawn with [Excalidraw](https://excalidraw.com). Each image has a
`.excalidraw` file beside it: open it on excalidraw.com to edit, then export the SVG again.
The written design is in [design.md](../design.md).

## Overview

The processes, the stores and the two ways reports come back.

![Overview](overview.svg)

## Accepting a send

`POST /v1/messages` validates, checks consent and persists. It never calls the provider.

![Accepting a send](accept.svg)

## Delivering

What the worker does with a queued message, and why a crash does not send it twice.

![Delivering](dispatch.svg)

## Delivery reports

Twilio and AWS use different transports and end in the same use case.

![Delivery reports](delivery-reports.svg)

## Life of a message

The states and the only moves allowed between them.

![Life of a message](message-states.svg)

## Consent

Who writes to the consent trail and who reads it.

![Consent](consent.svg)

## One-time codes

The one send that does not require prior consent, and what keeps it safe.

![One-time codes](verification.svg)
