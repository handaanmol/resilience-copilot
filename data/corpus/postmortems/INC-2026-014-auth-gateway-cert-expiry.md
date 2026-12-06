---
id: INC-2026-014
type: postmortem
title: Expired internal mTLS certificate takes down auth-gateway
services: [auth-gateway, payments-api]
severity: SEV1
date: 2026-02-11
duration_minutes: 47
tags: [tls, certificates, mtls, expiry, automation]
---

# INC-2026-014: Expired internal mTLS certificate takes down auth-gateway

> Synthetic postmortem for the fictional company Acme Pay. Modelled on a common public failure pattern; not a real incident.

## Summary

At 09:02 UTC the client certificate that auth-gateway uses for mutual TLS to the token service expired. Every token validation failed with a handshake error, so payments-api rejected 100% of authenticated requests for 47 minutes. Card authorisations fell to zero in all regions.

## Impact

- 100% of authenticated API calls failed between 09:02 and 09:49 UTC.
- About 182,000 card authorisations were declined and had to be retried by merchants.
- No data was lost or corrupted.

## Timeline

- 09:02 First handshake failures: `x509: certificate has expired or is not yet valid`.
- 09:04 Error-rate alert fires for payments-api. On-call starts with payments-api, not auth-gateway.
- 09:19 On-call notices the TLS error string in auth-gateway logs.
- 09:31 New certificate issued manually from the internal CA.
- 09:44 Certificate deployed; auth-gateway pods restarted region by region.
- 09:49 Error rate back to baseline.

## Root cause

The certificate was issued by hand in 2025 with a one-year lifetime and was not enrolled in the automated rotation job. The expiry dashboard only tracked public, edge-facing certificates, so internal mTLS certificates were invisible to it. The rotation runbook existed but assumed every certificate was already managed by the rotation job.

## Contributing factors

- The payments-api alert pointed responders at the symptom, not the dependency that failed.
- Restarting pods was required to pick up the new certificate; there was no hot reload.
- Seventeen minutes were spent before anyone read the auth-gateway logs.

## What went well

- The internal CA could issue a replacement in minutes.
- Region-by-region restart avoided a second, self-inflicted outage.

## Action items

- Enrol every certificate, internal and external, in automated rotation with 30-day renewal. (Owner: platform-security)
- Add an expiry alert at 21 and 7 days for all certificates found by a weekly scan of the cluster. (Owner: sre)
- Support certificate hot reload in auth-gateway. (Owner: identity)
- Add "check upstream TLS errors" as step one in the payments-api high error rate runbook. (Owner: payments)
