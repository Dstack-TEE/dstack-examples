# Single issuer per app, then distribute the certificate

Design for item #3 of Phala-Network/phala-cloud-monorepo#3545.
Review this before any code.

## Problem

One domain is one app id, spanning several nodes or regions. All instances
already derive the same TLS private key (`DETERMINISTIC_TLS_KEY`). They must
also share **one certificate per renewal cycle**.

Let's Encrypt's 5-certificates-per-identifiers-per-7-days limit is spent even
on ARI `replaces` (Boulder `ra/ra.go` `countCertificateIssued`). Per-CVM
issuance cannot fit 6-day certs. `replaces` must be sent by the **same ACME
account** that holds the cert (item #2), and a certificate can only be replaced
once: a second `replaces` for that cert returns **409 `alreadyReplaced`**.

Constraints that rule out the obvious stores:

- Distribution must work **across regions**. Node-local volumes, the gateway's
  disk, and "the other container on this host" are not a bus.
- Boulder does **not** implement RFC 8555 account `orders`. An instance cannot
  list "the certificates this account issued" and download the latest.

Out of scope: a separate ACME challenge zone; several independent apps issuing
the same identifier set.

## Goal

```
  replica A (region 1)     replica B (region 2)     replica C (region 3)
         |                        |                        |
         +----- same app id, same KMS, same TLS key -------+
         |                        |                        |
         |              at most one newOrder per cycle     |
         |                        |                        |
         +----- every replica serves the same cert --------+
```

Any replica may be the issuer. The others install that cert under the derived
key, after checking the leaf public key matches (`cert_matches`).

## Prerequisites (already decided)

| Flag | Why |
|------|-----|
| `DETERMINISTIC_TLS_KEY=true` | Same private key on every replica, so a fetched cert is installable. |
| `DETERMINISTIC_ACME_ACCOUNT=true` | Same ACME account, so any replica can `replaces` and 409 is meaningful. |

Without both, this design does not run: keep today's per-instance issuance.

Item #5 (dns-01 → lego) and #6 (P-384 default) are later. This design is
client-agnostic. The 409/`replaces` override is specified for lego because that
is where the footgun lives (`acme/api/order.go` retries `alreadyReplaced` by
clearing `replaces` and re-ordering). certbot 5.x does not send `replaces` at
all; dns-01 cannot be the single-issuer client until #5.

## How a replica gets a certificate

On every pass, for each domain:

```
1. If the local leaf is valid, matches our key, and is not due: done.
2. Fetch: take the leaf (and chain) from a TLS handshake to the public name
   with SNI = the domain. If it matches our key and is not due: install, done.
3. Wait a deterministic jitter (see below), fetch again.
4. Issue:
     - If we have a previous matching leaf: newOrder with replaces=<that cert>.
     - If we have none: newOrder without replaces (bootstrap only).
5. On 409 alreadyReplaced: do not retry the order without replaces.
   Fetch (step 2) with backoff until a matching newer leaf appears, or the
   pass budget ends.
6. On success: install, serve. Other replicas will see it at step 2.
```

Install is always: write the PEM next to the derived private key, then reload
haproxy. Never write a leaf whose SPKI does not match the derived key.

### Why fetch from the public name

The certificate is already public: whoever issued it is terminating TLS with
it. Connecting to the customer's name (or, before #4, to `GATEWAY_DOMAIN` with
the right SNI) returns that leaf from whatever replica the LB/gateway chose.
No extra storage, no extra DNS record, no CT lag, works across regions.

Self-hit: the handshake may land on ourselves. If we have no usable leaf, the
fetched cert will fail `cert_matches` or still be due; we continue. After
jitter, a replica that issued in the meantime is more likely to be in the pool.

We do **not** use Certificate Transparency as a required path. It is
account-agnostic, lagged, and easy to pin to the wrong leaf. Optional later,
not in v1.

We do **not** write the cert into DNS. PEM does not fit a single TXT; a
chunked scheme is another shared-mutable record set, which item #1 just made
value-specific for challenges and which we should not reopen for 4 kB of
leaf+chain.

### Jitter (bootstrap only)

Two replicas with no cert, both skipping fetch, both calling newOrder without
`replaces`, both succeed: two of the five weekly slots gone before anyone has
served. Boulder will not 409 that.

Delay issue (step 4) by

```
jitter_s = (uint16(sha256(instance_id || domain)[:2]) % 90)
```

so one replica is systematically earlier. Everyone still fetch-retries during
that window. This is not a lock and not a leader election; it only spreads the
first newOrder. If two still race, we spend two slots that week and then 409
saves the rest.

`DSTACK_INSTANCE_ID` is already in the environment.

### 409 alreadyReplaced

RFC 9773: the cert named in `replaces` already has a replacement. Another
replica finished the renewal. **Fetching is the only legal next step.**

lego today (v5.3.1 and 5.10.x): on `AlreadyReplacedError`,
`OrderService.New` sets `orderReq.Replaces = ""` and retries. That is a new
certificate for the same identifiers and **spends the 5/7d budget**. This
design forbids that retry. Implementation: do not call lego's `run`/`renew`
in a way that hits that path; drive `newOrder` ourselves, or wrap/replace
that retry. `--ari-disable` is not an answer: we need `replaces` when we
are the issuer.

certbot: no `replaces` today, so it cannot be the issuer under this design.

### What "due" means

Same rule we already use for deterministic TLS certs: two thirds into the
lifetime (half if lifetime < 10 days), or `RENEW_DAYS_BEFORE`. A fetched cert
that is already in that window is not installed as "current"; the replica
goes on to issue (with `replaces`) or wait on 409.

A fetched cert that does not match our derived key is ignored, even if it is
for the same DNS names. That is someone else's deployment, or a stale
pre-deterministic leaf.

## Serving before we have a leaf

Unchanged: dns-01 with no cert on disk issues (or, now, fetches) before
haproxy starts. tls-alpn-01 already starts haproxy on a placeholder so the
CA can complete the handshake. Fetch-from-443 only helps once **some**
replica is serving the real leaf. Until then, bootstrap issuance (step 4
without `replaces`) is required.

## Failure modes

| Situation | Behaviour |
|-----------|-----------|
| We are the only replica | Fetch fails, jitter expires, we issue, we serve. |
| Peer already renewed, we still have the old leaf | We `replaces`; 409; we fetch the new leaf. |
| Peer is issuing right now | Fetch misses; we `replaces` or bootstrap; 409 or we lose the race; we fetch. |
| Public name does not reach any replica yet | Fetch fails. Bootstrap issue still works for dns-01. tls-alpn-01 still needs inbound 443 for the challenge itself, as today. |
| `SET_ALIAS=false` (item #4), customer LB is down | Fetch fails. Do not issue a second cert if we still have a matching not-expired leaf; keep serving it. |
| Derived key and fetched leaf disagree | Ignore the fetch. Do not install. |

## Client split (until #5)

| Mode | Issuer | Fetcher |
|------|--------|---------|
| dns-01 (certbot) | Not until #5 (no `replaces`). Fetch-only is still useful: a replica can install a cert another dns-01 replica issued, but two certbot replicas will still both call `certonly`/`renew` without `replaces`. **Do not ship fetch-only for dns-01 as "single issuer".** | — |
| tls-alpn-01 (lego) | Yes, once the 409 retry is overridden. | Yes, from day one of this item. |

Shipping #3 against tls-alpn-01 first would skip the customer's dns-01
deployment. The customer path is dns-01. So **#3 implementation follows #5**
for the dns-01 client, or #5 is done in the same stack with the 409 override
in lego. Preferred: implement the loop in our code (Python), call lego (or
the ACME library) only for "create this order with this `replaces` / CSR",
and never let lego retry without `replaces`.

That Python loop is the same for both modes once dns-01 uses lego.

## Tests (when coding)

- Fetch installs a handshake leaf iff `cert_matches`; rejects a different SPKI.
- 409 does not produce a second newOrder (mock ACME; assert one order, then fetch).
- Bootstrap jitter is a function of instance id, not random wall time, so two
  ids get two delays.
- A not-due matching local cert never issues.
- lego is not invoked in a way that clears `replaces` after 409.

## What this document is not

- Item #4 (`SET_ALIAS=false`): fetch target stays the public name; the
  customer LB is then the thing we handshake. No change to this loop.
- Item #5/#6: lego 5.10.3, `--key-type`, P-384 v2 derivation. The fetch/issue
  loop must pass `--key-type` explicitly once the default becomes EC384.
- A lock service, a shared volume, or a Phala Cloud API for "give me the
  cert".
