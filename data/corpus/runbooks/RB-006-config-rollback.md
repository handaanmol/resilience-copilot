---
id: RB-006
type: runbook
title: Roll back a bad config or feature-flag change
services: [config-service, payments-api, ledger-writer]
severity: SEV1-SEV3
owner: platform
last_reviewed: 2026-05-12
tags: [config, feature-flags, rollback, crashloop, staged-rollout]
related: [INC-2026-027]
---

# RB-006: Roll back a bad config or feature-flag change

> Synthetic runbook for the fictional company Acme Pay.

## When to use

- Services entered CrashLoopBackOff or started failing within minutes of a config or feature-flag change, or
- A staged config rollout halted automatically.

## Step 1: Find the change

`configctl history --since 2h` lists every change with author, version and rollout stage. Match the start time of the errors with a change.

## Step 2: Roll back

1. Use the CLI, not the UI. The UI validates against the current schema and can refuse to restore an older version (INC-2026-027).
2. `configctl rollback --to <previous-version> --force`
3. Rollback goes to all regions at once. This is the one case where a global push is correct.

## Step 3: Recover consumers

- Services on config-client v2 or later keep the last known good config and recover by themselves within 30 seconds.
- Older services may need a rolling restart: `kubectl rollout restart deploy/<service>`.

## Step 4: Freeze

Put a config freeze on the affected namespace until the root cause is understood: `configctl freeze --namespace <ns> --reason <incident-id>`.

## Prevention

- All changes go through staged rollout: canary host, one region, all regions, with automatic halt if the error rate rises by more than 1 percentage point.
- Schema validation is mandatory for every flag type.
- Practise this rollback in the quarterly game day.
