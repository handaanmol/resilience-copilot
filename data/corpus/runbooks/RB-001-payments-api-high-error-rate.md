---
id: RB-001
type: runbook
title: payments-api high error rate or latency
services: [payments-api]
severity: SEV1-SEV3
owner: payments
last_reviewed: 2026-09-15
tags: [errors, latency, triage, dependencies, 5xx]
related: [INC-2026-014, INC-2026-021, INC-2026-042]
---

# RB-001: payments-api high error rate or latency

> Synthetic runbook for the fictional company Acme Pay.

## When to use

The alert `payments-api 5xx rate > 2% for 5m` or `payments-api p99 latency > 1.5s for 10m` has fired.

## Step 1: Is it only us?

Check whether other services are alerting at the same time. If several unrelated services alert together, suspect a shared dependency first: DNS resolvers, auth-gateway, config-service or the network. Go to the matching runbook before touching payments-api. (Lesson from INC-2026-042.)

## Step 2: Check upstream TLS and auth errors

Search payments-api and auth-gateway logs for `x509`, `certificate has expired` and `handshake failure`. If found, go to RB-003 (certificate rotation). (Lesson from INC-2026-014.)

## Step 3: Check the card-processor dependency

Open the dependency dashboard. If card-processor p99 is above 1 s or returning 429s:

1. Check that the circuit breaker is open (RB-005). If it is not, open it manually.
2. Check retry volume. If retries per second exceed 10% of requests, set the runtime flag `payments.retries.enabled=false`.
3. Do not scale payments-api up; more instances send more load to a struggling dependency.

## Step 4: Check recent changes

List deploys and config changes in the last 60 minutes. If the incident started within 10 minutes of a change, roll it back first and investigate after. For config changes use RB-006.

## Step 5: Saturation

Check CPU, thread-pool usage and database connection-pool wait time. If the connection pool is exhausted, check ledger-db health (RB-002) before raising pool size.

## Escalation

- SEV1 if card success rate is below 90% for 5 minutes. Name an incident commander within 5 minutes.
- Page payments secondary after 15 minutes without a clear cause.
