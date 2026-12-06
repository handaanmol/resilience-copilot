---
id: INC-2026-021
type: postmortem
title: Retry storm amplifies card-processor slowdown into full outage
services: [payments-api, card-processor, checkout-web]
severity: SEV1
date: 2026-03-19
duration_minutes: 68
tags: [retries, retry-storm, backoff, circuit-breaker, load-amplification, timeouts]
---

# INC-2026-021: Retry storm amplifies card-processor slowdown into full outage

> Synthetic postmortem for the fictional company Acme Pay. Modelled on a common public failure pattern; not a real incident.

## Summary

The external card processor slowed down: p99 latency rose from 300 ms to 4 s. Three layers of Acme Pay each retried failed calls three times with no jitter. Load on the processor grew by up to 27 times, the processor began shedding our traffic, and a partial slowdown became a 68-minute outage.

## Impact

- Card payment success rate fell from 99.6% to 12% for 68 minutes.
- checkout-web showed spinners and double-charge warnings; 41 merchants opened tickets.
- Six duplicate charges were created by retries without idempotency keys and refunded manually.

## Timeline

- 14:10 card-processor p99 latency starts climbing.
- 14:13 payments-api thread pool saturates; checkout-web times out and retries.
- 14:15 Processor returns HTTP 429 to Acme Pay; retries increase further.
- 14:32 Incident commander asks for retries to be disabled. No feature flag exists, so a deploy is needed.
- 15:05 Deploy with retries reduced to one attempt at the payments-api layer only.
- 15:18 Success rate recovers.

## Root cause

Retries were configured independently at checkout-web, payments-api and the processor client library, each with three attempts and fixed 200 ms delays. Retries multiply across layers: 3 × 3 × 3 = 27 calls for one user action. There was no retry budget, no jitter and no circuit breaker, so the system pushed the most load onto the dependency exactly when it was weakest.

## Contributing factors

- Client timeouts (10 s) were longer than the user's patience, so users also retried by clicking again.
- Idempotency keys were not sent on the retried processor calls.
- No dashboard showed retry volume separately from first attempts.

## What went well

- The processor's 429 responses made the overload visible quickly.
- Refunds for duplicate charges were done within the same day.

## Action items

- Retry only at one layer (payments-api), with exponential backoff, full jitter and a retry budget of 10% of requests. (Owner: payments)
- Add a circuit breaker around card-processor with a fallback "try again shortly" response. See runbook RB-005. (Owner: payments)
- Send idempotency keys on every processor call. (Owner: payments)
- Put retries behind a runtime flag so they can be turned off without a deploy. (Owner: platform)
- Chart retries per second next to requests per second. (Owner: sre)
