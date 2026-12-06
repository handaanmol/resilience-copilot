---
id: RB-005
type: runbook
title: card-processor circuit breaker open or flapping
services: [payments-api, card-processor]
severity: SEV1-SEV2
owner: payments
last_reviewed: 2026-04-10
tags: [circuit-breaker, retries, backoff, dependency, timeouts, 429]
related: [INC-2026-021]
---

# RB-005: card-processor circuit breaker open or flapping

> Synthetic runbook for the fictional company Acme Pay.

## Background

payments-api wraps every call to the external card processor in a circuit breaker. The breaker opens when more than 50% of calls in a 20-second window fail or exceed 2 seconds. While open, payments-api returns "Payment provider busy, please try again shortly" without calling the processor. After 30 seconds the breaker lets a few trial calls through (half-open).

Retries happen only in payments-api: at most 2 attempts, exponential backoff with full jitter, within a retry budget of 10% of requests. Every call carries an idempotency key.

## When to use

- Alert `card-processor breaker open > 2m`, or
- The breaker is flapping (opening and closing more than 5 times in 10 minutes).

## Step 1: Check the processor

1. Check the processor status page and our dependency dashboard (p99 latency, 429 and 5xx rates).
2. If the processor reports an incident, open a ticket with them and keep the breaker as is. It is doing its job.

## Step 2: Stop making it worse

1. Confirm retries per second are within budget. If not, set `payments.retries.enabled=false`.
2. Do not lower the breaker threshold or force it closed while the processor is unhealthy.

## Step 3: Flapping breaker

Flapping usually means the processor is only partly healthy. Increase the open duration from 30 s to 120 s with `payments.breaker.open_seconds=120` to give it room to recover.

## Step 4: Failover (SEV1 only)

If the outage lasts more than 15 minutes and the business approves, route card traffic to the backup processor: `payments.processor.primary=backup`. Expect higher fees and about 1% lower approval rate.

## Verify

Breaker closed for 10 minutes, success rate above 99%.
