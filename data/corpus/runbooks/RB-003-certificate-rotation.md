---
id: RB-003
type: runbook
title: Certificate expired or about to expire (internal mTLS and edge)
services: [auth-gateway, edge, payments-api]
severity: SEV1-SEV3
owner: platform-security
last_reviewed: 2026-03-02
tags: [tls, certificates, mtls, rotation, expiry]
related: [INC-2026-014]
---

# RB-003: Certificate expired or about to expire

> Synthetic runbook for the fictional company Acme Pay.

## When to use

- Logs show `x509: certificate has expired or is not yet valid` or TLS handshake failures, or
- The certificate expiry alert fired (21-day warning or 7-day critical).

## Step 1: Identify the certificate

1. From the error, find the host name and port of the failing connection.
2. Inspect the served certificate: `openssl s_client -connect <host>:<port> -servername <host> </dev/null 2>/dev/null | openssl x509 -noout -subject -enddate`.
3. Check whether it is managed by the rotation job: `certctl status <cert-name>`. If it says `unmanaged`, it will not renew by itself.

## Step 2: Issue a replacement

- Managed certificate: force renewal with `certctl renew <cert-name>`.
- Unmanaged certificate: issue from the internal CA with `certctl issue --name <cert-name> --ttl 90d`, then enrol it: `certctl enroll <cert-name>`.

## Step 3: Deploy

1. If the service supports hot reload, the new certificate is picked up within 60 seconds.
2. If not (auth-gateway before v3.4), restart one region at a time. Wait for the error rate to recover in each region before moving to the next.

## Step 4: Verify

Repeat the `openssl s_client` check and confirm the new expiry date. Confirm error rates are back to baseline.

## Prevention

Every certificate must be enrolled in automated rotation. Run the weekly scan `certctl scan --all-namespaces` and fix any `unmanaged` entries.
