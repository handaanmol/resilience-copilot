---
id: INC-2026-042
type: postmortem
title: DNS cache flush causes thundering herd on internal resolvers
services: [dns-resolvers, payments-api, auth-gateway, ledger-writer]
severity: SEV2
date: 2026-09-09
duration_minutes: 22
tags: [dns, thundering-herd, cache, resolver, timeouts, jitter]
---

# INC-2026-042: DNS cache flush causes thundering herd on internal resolvers

> Synthetic postmortem for the fictional company Acme Pay. Modelled on a common public failure pattern; not a real incident.

## Summary

A routine node-image upgrade restarted the node-local DNS cache on every host in us-west within two minutes. All services lost their cached DNS answers at the same moment and sent their lookups to the two internal resolvers together. Resolver CPU hit 100%, lookups timed out, and services across the region saw intermittent connection failures for 22 minutes.

## Impact

- Intermittent 5xx errors (peak 18%) across payments-api, auth-gateway and ledger-writer in us-west.
- Customers saw slow or failed checkouts; some payments succeeded on a second try.

## Timeline

- 13:30 Node-image upgrade starts with a 50% surge setting.
- 13:32 Node-local DNS caches restart on all hosts.
- 13:33 Resolver query rate jumps from 4k to 95k queries per second.
- 13:35 Multiple services page for errors; symptoms look unrelated at first.
- 13:44 Network on-call sees resolver CPU saturation.
- 13:47 Upgrade paused; two extra resolvers added.
- 13:55 Error rates back to baseline.

## Root cause

All caches were emptied at once, so every client missed the cache together and stampeded the resolvers. This is a thundering herd. The resolvers were sized for steady-state cache-miss traffic, not for a full cold start of the region. Client DNS timeouts of 5 seconds with immediate retries made the load worse.

## Contributing factors

- The upgrade used a 50% surge, so half the region restarted at once.
- No alert existed for resolver saturation; we learned about it from downstream symptoms.
- Many unrelated services alerting at once hid the common cause.

## Action items

- Roll node upgrades at 10% surge with a pause between batches. (Owner: platform)
- Serve stale DNS answers for up to 5 minutes when the resolver is slow (`serve-stale`). (Owner: network)
- Autoscale resolvers on query rate and alert at 70% CPU. (Owner: network)
- Add jitter to client DNS retries. (Owner: platform)
- When several services alert at once, check shared dependencies first: DNS, auth, config, network. Add this to RB-001. (Owner: sre)
