---
id: INC-2026-027
type: postmortem
title: Malformed feature-flag config pushed to every region at once
services: [config-service, payments-api, ledger-writer]
severity: SEV1
date: 2026-04-28
duration_minutes: 34
tags: [config, feature-flags, global-rollout, blast-radius, validation, rollback]
---

# INC-2026-027: Malformed feature-flag config pushed to every region at once

> Synthetic postmortem for the fictional company Acme Pay. Modelled on a common public failure pattern; not a real incident.

## Summary

An engineer changed a feature-flag rule in config-service. The new rule contained a percentage written as the string "50%" instead of the number 50. config-service accepted it and pushed it to all three regions within 40 seconds. payments-api and ledger-writer crashed while parsing it and restarted in a loop until the config was rolled back.

## Impact

- All payment writes failed in all regions for 34 minutes.
- Reads (balances, history) continued to work from replicas.
- No data loss; queued writes replayed after recovery.

## Timeline

- 11:20 Config change approved and pushed. Rollout is global and immediate by design.
- 11:21 payments-api and ledger-writer pods enter CrashLoopBackOff in every region.
- 11:24 Pages for both services. Two separate responders start, unaware of each other.
- 11:37 A responder links the crash stack trace (`ValueError: invalid literal for int()`) to the config change.
- 11:41 Rollback attempted through the UI; it also fails because the UI validates against the bad schema version.
- 11:54 Previous config restored with the CLI and the `--force` flag.

## Root cause

config-service validated JSON syntax but not the schema of each flag type, so a type error passed validation. Rollout had no stages: one change reached 100% of hosts in every region at once. Consumers treated an unparseable config as fatal and crashed instead of keeping the last known good config.

## Contributing factors

- Two responders worked the same incident separately for 13 minutes; no incident commander was named.
- The rollback path had never been tested under failure.

## What went well

- Read traffic was unaffected because read paths do not load the flag config.

## Action items

- Validate every config change against the typed schema before it is accepted. (Owner: platform)
- Roll config out in stages: one canary host, one region, then all regions, with automatic halt on error rate. (Owner: platform)
- On a parse failure, consumers keep the last known good config and alert, instead of crashing. (Owner: payments, ledger)
- Practise config rollback in a quarterly game day. See runbook RB-006. (Owner: sre)
- Name an incident commander for any SEV1 within 5 minutes. (Owner: sre)
