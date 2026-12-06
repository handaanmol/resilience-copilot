---
id: RB-002
type: runbook
title: ledger-db primary failover (planned or unplanned)
services: [ledger-db, ledger-writer]
severity: SEV1-SEV2
owner: ledger
last_reviewed: 2026-06-20
tags: [database, postgres, failover, dns, connection-pool, replication]
related: [INC-2026-033]
---

# RB-002: ledger-db primary failover

> Synthetic runbook for the fictional company Acme Pay.

## When to use

- The managed database service reports a failover, or
- Write errors such as `read-only transaction` or `connection refused` appear in ledger-writer, or
- You are running a planned failover for maintenance or a chaos experiment.

## Step 1: Confirm the database side

1. In the database console, confirm the standby was promoted and is accepting writes.
2. Check replication lag on the new primary's replicas is under 5 seconds.
3. Resolve the writer endpoint: `dig +short ledger-db-writer.internal`. It must return the new primary's IP.

## Step 2: Confirm clients followed the failover

This step is where INC-2026-033 lost 9 minutes.

1. Check ledger-writer error rate. It should recover within 60 seconds of promotion.
2. Check how many connections each ledger-writer pod holds to the old primary IP: `ss -tn dst <old-ip> | wc -l`.
3. If connections to the old IP remain after 2 minutes, do a rolling restart of ledger-writer: `kubectl rollout restart deploy/ledger-writer -n ledger`.

## Step 3: Replay the outbox

Writes that failed during failover are stored in the outbox table. Check that the outbox relay is draining: `SELECT count(*) FROM outbox WHERE sent_at IS NULL;` should fall towards zero.

## Planned failover checklist

- Announce in #payments-oncall 15 minutes before.
- Confirm pool max lifetime is 5 minutes or less and connections are validated on borrow.
- Measure and record client recovery time; the target is under 60 seconds.

## Escalation

Page the ledger team and the database vendor if the standby is not promoted within 2 minutes.
