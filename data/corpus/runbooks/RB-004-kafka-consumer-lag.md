---
id: RB-004
type: runbook
title: Kafka consumer lag is growing
services: [kafka, notifications-worker]
severity: SEV2-SEV3
owner: sre
last_reviewed: 2026-08-01
tags: [kafka, consumer-lag, poison-message, dead-letter-queue, scaling]
related: [INC-2026-038]
---

# RB-004: Kafka consumer lag is growing

> Synthetic runbook for the fictional company Acme Pay.

## When to use

The alert `consumer lag > 5m on any partition` or `consumer restarts > 3 in 10m` has fired.

## Step 1: Is lag on all partitions or one?

Run `kafka-consumer-groups --describe --group <group>` and look at the LAG column per partition.

- **Lag on all partitions:** the consumer is too slow or the producer rate spiked. Go to Step 3.
- **Lag on one or two partitions:** almost always a stuck message (poison message) or a slow key. Go to Step 2. Scaling out will not help. (Lesson from INC-2026-038.)

## Step 2: Stuck partition

1. Check consumer logs for repeated exceptions at the same offset.
2. If the service has a dead-letter topic, confirm the message was sent there after 3 attempts. If it was not, the DLQ handler may be broken; page the owning team.
3. If there is no DLQ and the business owner agrees, skip the single offset:
   `kafka-consumer-groups --group <group> --topic <topic>:<partition> --reset-offsets --to-offset <offset+1> --execute`
   Stop the consumer group first. Copy the skipped message to the incident ticket so it can be replayed later.

## Step 3: Slow consumer

1. Check consumer CPU and downstream latency (email provider, push provider).
2. Scale out up to the partition count; more consumers than partitions do nothing.
3. If a downstream provider is slow, enable batching or reduce concurrency rather than adding retries.

## Verify

Lag should fall steadily. Estimate time to drain: lag ÷ (consume rate − produce rate).
