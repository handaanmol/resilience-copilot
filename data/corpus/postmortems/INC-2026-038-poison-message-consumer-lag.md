---
id: INC-2026-038
type: postmortem
title: Poison message puts notifications-worker in a crash loop; consumer lag hits 2 hours
services: [notifications-worker, kafka]
severity: SEV2
date: 2026-07-22
duration_minutes: 131
tags: [kafka, consumer-lag, poison-message, dead-letter-queue, crash-loop]
---

# INC-2026-038: Poison message puts notifications-worker in a crash loop; consumer lag hits 2 hours

> Synthetic postmortem for the fictional company Acme Pay. Modelled on a common public failure pattern; not a real incident.

## Summary

A partner sent a payment-receipt event with a null currency field. notifications-worker threw an unhandled exception on that message, crashed, restarted, read the same message again and crashed again. Because offsets are committed only after a message is processed, the consumer never moved past it. Consumer lag on the `payment-receipts` topic grew to two hours.

## Impact

- Receipt emails and push notifications were delayed by up to 2 hours 11 minutes.
- Payments themselves were not affected.
- About 3,900 customers contacted support asking if their payment went through.

## Timeline

- 18:02 Bad event published to partition 7 of `payment-receipts`.
- 18:02 notifications-worker pod for partition 7 enters a crash loop.
- 18:40 Consumer-lag alert fires (threshold: 30 minutes of lag).
- 19:05 On-call scales out the consumer group; no effect, because lag is stuck on one partition.
- 19:51 Engineer finds the failing offset in logs and skips it by resetting the consumer group offset.
- 20:13 Lag back to zero.

## Root cause

The consumer had no dead-letter queue and no per-message error handling. Any message that could not be processed blocked its whole partition forever. The input schema was not validated at the producer or at the consumer.

## Contributing factors

- The lag alert threshold (30 minutes) was too high for a customer-visible flow.
- Scaling out cannot help when lag is concentrated on one partition; the runbook did not say this.
- Skipping an offset by hand is risky and required a senior engineer.

## Action items

- Add a dead-letter topic: after 3 failed attempts, publish the message to `payment-receipts.dlq` and move on. (Owner: notifications)
- Validate the event schema at the producer gateway. (Owner: partner-integrations)
- Alert on per-partition lag above 5 minutes and on consumer restarts. (Owner: sre)
- Update runbook RB-004 with "check if lag is on one partition" and safe offset-skip steps. (Owner: sre)
