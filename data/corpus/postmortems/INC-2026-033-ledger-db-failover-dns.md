---
id: INC-2026-033
type: postmortem
title: Ledger database failover takes 9 minutes because pools cache stale DNS
services: [ledger-db, ledger-writer, payments-api]
severity: SEV2
date: 2026-06-03
duration_minutes: 11
tags: [database, postgres, failover, dns, connection-pool, ttl]
---

# INC-2026-033: Ledger database failover takes 9 minutes because pools cache stale DNS

> Synthetic postmortem for the fictional company Acme Pay. Modelled on a common public failure pattern; not a real incident.

## Summary

The primary ledger-db (PostgreSQL) host failed a hardware health check and the managed service promoted the standby in 35 seconds. But ledger-writer kept sending writes to the old primary's IP address for 9 more minutes, because its connection pool resolved the database DNS name once at start-up and kept long-lived connections open.

## Impact

- Payment writes failed or timed out for 11 minutes in us-east.
- Other regions were unaffected.
- Writes were retried from the outbox table after recovery; no data loss.

## Timeline

- 02:14 Primary fails health check; managed failover starts.
- 02:15 Standby promoted; the DNS record now points to the new primary.
- 02:15 ledger-writer errors: `connection refused` and `read-only transaction` from the old host.
- 02:19 On-call confirms the database itself is healthy and suspects the application.
- 02:24 ledger-writer pods restarted; new connections resolve the new primary.
- 02:25 Error rate recovers.

## Root cause

The connection pool had no maximum connection lifetime and the JVM cached DNS results forever (`networkaddress.cache.ttl=-1`). The pool also did not test connections when borrowing them. Failover at the database layer was fast, but the application could not follow it.

## Contributing factors

- The DNS record TTL was 300 seconds, longer than our failover target.
- The ledger-db failover runbook ended at "confirm standby promoted" and did not include checking clients.
- Failover had been tested only with a fresh application deploy, which hides the caching problem.

## What went well

- The outbox pattern meant no payment was lost.
- Alerting on write error rate fired within one minute.

## Action items

- Set pool max lifetime to 5 minutes and validate connections on borrow. (Owner: ledger)
- Set JVM DNS cache TTL to 30 seconds; set the record TTL to 30 seconds. (Owner: ledger, platform)
- Extend runbook RB-002 with client-side checks after failover. (Owner: sre)
- Run a monthly chaos experiment: force a database failover under live traffic and measure client recovery time. (Owner: sre)
