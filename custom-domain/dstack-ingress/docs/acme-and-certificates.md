# ACME & Certificates

## Short-lived Certificates (`ACME_PROFILE=shortlived`)

Set `ACME_PROFILE=shortlived` to request Let's Encrypt's 6-day (160-hour) short-lived certificates (other profiles such as `tlsserver` for 45-day or `classic` are also supported):

- **Default strictness**: `ACME_PROFILE=<name>` is fail-closed (`--required-profile` on certbot, `--profile` on lego) so a deployment never silently falls back to 90-day certificates. Use `ACME_PROFILE=preferred:<name>` (e.g. `preferred:shortlived`) if you want fallback when testing against a CA without profile support.
- **Automatic upgrade from 90-day certificates**: When `ACME_PROFILE=shortlived` is enabled against an existing volume holding a certificate with lifetime `> 10 days`, the container immediately re-issues it on the next pass rather than waiting ~60 days. Under `preferred:shortlived`, a serial-based marker prevents repeated replacement loops if the CA fell back to a longer-lived certificate.
- **Defaults & guards**: Unset `RENEW_INTERVAL` defaults to `21600` (6 hours) instead of 12 hours. Setting `RENEW_DAYS_BEFORE >= 5` with `shortlived` is rejected at startup so renewals do not loop on every pass.
- **Rate limits & multi-replica warning**: Let's Encrypt enforces a limit of **5 certificates per exact set of identifiers per 7 days**. A single instance renews every ~3.3 days (~2.1/week), which fits comfortably; however, `certbot` (`dns-01`) does not yet send ARI `replaces` to exempt renewals. Running multiple independent replicas sharing the same domain without a shared `cert-data` volume, or redeploying frequently without persisting `/etc/letsencrypt`, can hit that 5/7d limit.
- **Client compatibility**: `shortlived` (and `tlsserver`) certificates omit the deprecated Subject Common Name (CN) and omit CRL/OCSP revocation URLs; modern TLS clients validate against SANs and accept short-lived certificates without revocation pointers.
- **dns-01 client**: lego (same binary as tls-alpn-01), with `--key-type` always set. Delegation uses `--dns exec` and `EXEC_MODE=RAW` so the hook writes `_acme-challenge.<domain>.<DELEGATION_ZONE>`. CNAME following is left on so lego checks the delegated zone, not the served CNAME. Existing certbot accounts and live lineages are imported on first start so CAA `accounturi` and current certificates survive. Namecheap challenge issuance uses lego's auto-detected client IP (no override); `NAMECHEAP_CLIENT_IP` still applies to our dnsman.py alias/TXT/CAA writes.

## Structured Logs, Backoff & Healthcheck

Failed domains back off independently by error class instead of retrying all domains every minute:

- `rate_limited`: honors the CA's `Retry-After` timestamp (+ 30–120s jitter), or backs off `3600s`–`21600s` (1h–6h).
- `config_error`: backs off `900s` → `1800s` → `3600s` → `7200s` (15m–2h) for CAA refusals, unsupported profiles, or DNS authentication/zone errors.
- `acme_transient`: exponential backoff `300s` → `600s` → `1200s` → `2400s` → `3600s` (5m–1h) to avoid exhausting Let's Encrypt's 5 failed validations per hostname per hour limit.
- `transient`: `60s` → `120s` → ... → `1800s` for DNS setup waits or local evidence/reload retries.

Every certificate lifecycle transition emits a single-line structured log event (with DNS/webhook secrets redacted) suitable for log-based alerting:

- `[dstack-ingress] event=cert_ready domain=... profile=... lifetime_h=... expires_at=... expires_in_h=...`
- `[dstack-ingress] event=cert_error domain=... class=... attempt=... retry_in_s=... cert_expires_in_h=... reason="..."`
- `[dstack-ingress] event=cert_recovered domain=... previous_class=... attempts=... cert_expires_in_h=...`
- `[dstack-ingress] event=cert_expiry_warning level=CRITICAL domain=... cert_expires_in_h=...` (emitted when renewal fails and the served certificate has `< 36h` remaining for `< 10d` certs, or `< 168h` for longer certs)

If you opt into dstack 0.6 `requirements.health_check`, add a Compose `healthcheck` to the `dstack-ingress` service (checking the HAProxy process rather than individual renewal errors so transient ACME issues do not pull a still-valid instance out of rotation):

```yaml
    healthcheck:
      test: ["CMD-SHELL", "kill -0 \"$(cat /var/run/haproxy/haproxy.pid)\" 2>/dev/null"]
      interval: 15s
      timeout: 5s
      retries: 3
```

## The ACME Contact Address Is Optional, and Public

`ACME_EMAIL` (or `CERTBOT_EMAIL`) may be left unset in **either** mode. RFC 8555 makes the ACME `contact` field optional, and Let's Encrypt stopped sending expiry notification mail in 2025, so setting one buys little.

It also does not stay private. The ACME account document is published as attestation evidence at `/evidences/acme-account.json`, so an address set here is readable by anyone who fetches the evidence endpoint. Leave it unset unless you specifically want a contact on the account.

Under the hood the two clients differ: lego simply omits the flag, while certbot needs `--register-unsafely-without-email` — its "unsafely" naming predates Let's Encrypt dropping expiry mail, and the container passes it for you.

## Shared ACME Account (derived from the app key)

Set `DETERMINISTIC_ACME_ACCOUNT=true` to derive the ACME account key from
dstack `/GetKey` with path `acme/account` (mapped secp256k1 → P-256, the same
construction as deterministic TLS keys). `purpose` is not part of GetKey's
derivation and is not used to separate keys. Default is `false`: upgrades keep
the existing random account.

When on, every instance of the same app shares one ACME account, so any replica
can renew with ARI `replaces`. Switching on for a deployment that already has a
random account is a **new ACME account** and costs **one fresh issuance per
domain** (the old account cannot `replaces` onto the new one).

CAA `accounturi` is rewritten only when `SET_CAA=true`. If you pinned CAA by
hand (`SET_CAA=false`), update that record to the new account URI before the
next issuance or the CA will refuse with CAA-forbids.

## Deterministic TLS Keys (SPKI Pinning)

Set `DETERMINISTIC_TLS_KEY=true` to derive a P-256 TLS key per domain from the dstack `/GetKey` endpoint instead of generating a random one. The key depends only on the app's KMS-derived key and the domain, so every instance, restart, upgrade and certificate renewal serves the same public key, and clients can pin its SPKI. Works in both challenge modes; turning it on for an existing deployment re-issues the certificate with the derived key on the next pass.

The SPKI stays the same only as long as the app ID and the KMS do. It changes when the app is deployed under a new app ID, when it moves to a different KMS, or when it runs without a KMS (the local key provider ties keys to the host). There is no rotation: if the key has to be replaced, so do the pins. The derived key is not covered by the agent's signature chain; bind it to the app through the attested evidence instead.

In `dns-01` mode certbot cannot keep a lineage for a key it did not generate, so these certificates live under `/etc/letsencrypt/deterministic/` and are renewed by the container at the same point certbot would (two thirds into the lifetime, or half for lifetimes under 10 days, or `RENEW_DAYS_BEFORE`), without ARI. In `tls-alpn-01` mode lego renews them on its normal schedule.
