# Single issuer per app, then distribute the certificate

Design for item #3 of Phala-Network/phala-cloud-monorepo#3545.
Review this before any code. Do not implement until the owner closes the
open questions at the end.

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
key. 409 on `replaces` is the lock: the loser fetches instead of ordering.
That is the core. Fetch must not be limited to the public name, or GeoDNS
deadlocks a region (below).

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

**Plan order (owner):** #5 (dns-01 → lego, including the 409 override), then
#6 (P-384 / v2 derivation), then this loop (#3 implementation), then #4
(`SET_ALIAS=false`). This document stays design-only until #5 and #6 land.

## How a replica gets a certificate

On every pass, for each domain:

```
1. If the local leaf is usable (see "due" and "install checks") and not due:
   done.
2. Fetch from every peer endpoint (see "Where to fetch"), with SNI = the
   domain. Install the first leaf that passes the install checks and is
   newer than the local leaf.
3. If no cert yet (bootstrap): wait the jitter window, watching for an
   in-flight challenge (see "Bootstrap"). Fetch again.
4. Issue:
     - If we have a previous matching leaf: newOrder with replaces=<that cert>.
     - If we have none: newOrder without replaces (bootstrap only).
5. On 409 alreadyReplaced: do not retry the order without replaces.
   Fetch (step 2) with backoff until a matching newer leaf appears.
   Escape: if fetch keeps failing and the local leaf is inside the hard
   expiry floor, issue WITHOUT replaces (spends one slot; see "Escape").
6. On success: install, serve. Other replicas will see it at step 2.
```

### Where to fetch (GeoDNS)

The certificate is public: whoever issued it is terminating TLS with it.
Handshaking **only the public name is not enough**. With GeoDNS or a
per-region LB, a replica in region 2 never reaches a region-1 issuer. It
gets 409 on `replaces` and then never sees the new leaf.

Fetch, in order, until one leaf passes the install checks:

1. Each host in `CERT_FETCH_ENDPOINTS` (comma-separated), TCP 443, SNI =
   the domain. These are the per-node `gateway.<suffix>` (or `_.<suffix>`)
   names, not the customer LB.
2. The public name (customer LB / GeoDNS), same SNI.

Source of the list: **both**. The operator may set `CERT_FETCH_ENDPOINTS`
explicitly. Cloud's compose helper (#7) fills it from the app's gateway
target list when the app spans more than one suffix. Explicit operator
value wins; the helper should still write it so a blank compose is not
silent. An empty list means "public name only", which is enough for a
single-region app and **wrong** for GeoDNS / per-region LB.

Contract:

```
CERT_FETCH_ENDPOINTS=gateway.dstack-prod5.phala.network,gateway.dstack-prod8.phala.network
```

Comma-separated hostnames, no scheme, no path, TCP 443, SNI = the customer
domain. Prefer `gateway.<suffix>` over `_.<suffix>` (Android).

Self-hit: a handshake may land on ourselves. That leaf fails the "newer
than local" check or we have no leaf; we try the next endpoint.

We do **not** use Certificate Transparency as a required path. We do
**not** write the cert into DNS.

### Install checks

Before writing anything next to the derived key:

- `cert_matches`: leaf SPKI equals the derived TLS public key.
- The chain from the handshake verifies to a trusted root.
- The issuer is the configured CA (staging vs production).
- SANs cover the domain.
- `notAfter` is **later than the local leaf's**. Never install an older
  cert that a lagging replica still serves.

Store the **full chain** from the handshake, not the leaf alone.

A leaf that fails any check is ignored.

### Due (ARI, then lifetime)

Boulder only treats `replaces` as in-window if the order falls inside the
ARI suggested window. **"Due" is ARI first**, the way lego already does.
Fallback when ARI is missing: two thirds into the lifetime (half if
lifetime < 10 days), or `RENEW_DAYS_BEFORE`.

Every replica holds the same cert, so they all become due together. That
is fine: one issues with `replaces`, the rest 409 and fetch. **Do not add
renewal jitter** to "save slots"; it does not, and it lengthens the window
where some replicas still serve the old leaf.

A fetched cert that is already due is not installed as "current"; the
replica goes on to issue (with `replaces`) or wait on 409.

### 409 alreadyReplaced

RFC 9773: the cert named in `replaces` already has a replacement.
**Fetching is the only legal next step**, except the escape hatch below.

lego today (v5.3.1 and 5.10.x): on `AlreadyReplacedError`,
`OrderService.New` sets `orderReq.Replaces = ""` and retries. That spends
the 5/7d budget. This design forbids that retry. Drive `newOrder`
ourselves, or wrap that retry. `--ari-disable` is not an answer: we need
`replaces` when we are the issuer.

certbot: no `replaces` today, so it cannot be the issuer under this design.

### Escape: issuer died before anyone fetched

If the winner issued, replaced the old cert, then died before any peer
fetched, every `replaces` of the old leaf is 409, and nobody has the new
leaf or even its ARI CertID (AKI + serial). Fetching every peer still
fails. Without an escape, every replica serves until the old leaf expires.

**Escape:** if fetch keeps failing and the local matching leaf is inside a
hard floor of expiry — **24 hours**, or one quarter of the lifetime,
whichever is smaller — issue **without** `replaces`. That spends one of
the five weekly slots. Acceptable: the alternative is an expired cert on
every replica.

Do not take this path while a matching newer leaf is still fetchable, or
while the local leaf is outside the floor.

### Bootstrap (no local leaf)

Two replicas with no cert, both calling newOrder without `replaces`, both
succeed: two weekly slots gone, and Boulder will not 409 that.

A 0–89 s jitter is **shorter than one issuance**. Delegated dns-01 sleeps
120 s for propagation alone; the winner is not serving until after
finalize and the haproxy reload. Two cold replicas 60 s apart will both
order.

1. **Jitter window must outlast a full issuance.** Use
   `max(DELEGATION_PROPAGATION_SECONDS, 120) + 180` seconds as the window,
   then
   `jitter_s = uint16(sha256(instance_id || domain)[:2]) % window`.
   One replica is systematically earlier. This is not a lock.
2. **In-flight signal.** After item #1, challenge TXT values from several
   replicas sit side by side at `_acme-challenge`. If we see a TXT value
   that is not ours, someone else is proving the name: wait and fetch,
   do not order. Stale values from a crashed replica must not block
   forever: ignore a foreign value older than the jitter window (TXT
   TTL is 60 s; treat "still present after one window" as stale and
   order). Auth of our own value does not count as foreign.

`DSTACK_INSTANCE_ID` is already in the environment.

## Serving before we have a leaf

Unchanged: dns-01 with no cert on disk issues (or, now, fetches) before
haproxy starts. tls-alpn-01 already starts haproxy on a placeholder so the
CA can complete the handshake. Fetch-from-443 only helps once **some**
replica is serving the real leaf.

## Failure modes

| Situation | Behaviour |
|-----------|-----------|
| We are the only replica | Fetch fails, jitter expires, we issue, we serve. |
| Peer already renewed, we still have the old leaf | We `replaces`; 409; we fetch from peer endpoints. |
| Issuer was in another GeoDNS region | Public name misses; `CERT_FETCH_ENDPOINTS` hits that region's gateway. |
| Issuer died after replaces, before anyone fetched | Fetch fails; once inside the hard floor, issue without replaces. |
| Peer is issuing right now | Foreign challenge TXT: wait and fetch. Else jitter. |
| Public name does not reach any replica yet | Fetch fails. Bootstrap issue still works for dns-01. |
| `SET_ALIAS=false` (item #4), customer LB is down | Fetch the gateways in `CERT_FETCH_ENDPOINTS`. Do not issue a second cert if we still have a matching leaf outside the hard floor. |
| Derived key and fetched leaf disagree | Ignore the fetch. Do not install. |
| Fetched leaf is older than local | Ignore. Never downgrade. |

## Client split (until #5)

| Mode | Issuer | Fetcher |
|------|--------|---------|
| dns-01 (certbot) | Not until #5 (no `replaces`). Fetch-only is **not** "single issuer". | — |
| tls-alpn-01 (lego) | Yes, once the 409 retry is overridden. | Yes. |

The customer path is dns-01. Preferred implementation, when coding is
allowed: one Python loop that drives orders, used by both modes once
dns-01 is on lego, and never lets lego retry without `replaces`.

## Tests (when coding)

- Fetch installs a handshake leaf iff every install check passes; rejects
  a different SPKI, a staging leaf on prod, a missing SAN, and an older
  `notAfter`.
- 409 does not produce a second newOrder (mock ACME).
- Fetch walks `CERT_FETCH_ENDPOINTS` before the public name.
- Bootstrap jitter is a function of instance id; window ≥ issuance time.
- Foreign `_acme-challenge` TXT delays issue; a stale one does not.
- Hard-floor escape issues without `replaces` only then.
- A not-due matching local cert never issues.
- lego is not invoked in a way that clears `replaces` after 409.
- "Due" prefers a mocked ARI window over the 2/3 fallback.

## What this document is not

- Item #4 (`SET_ALIAS=false`): the public name is the customer LB; fetch
  still needs `CERT_FETCH_ENDPOINTS` for the per-node gateways.
- Item #5/#6: lego 5.10.3, `--key-type`, P-384 v2 derivation. The loop
  must pass `--key-type` explicitly once the default becomes EC384.
- A lock service, a shared volume, or a Phala Cloud API for "give me the
  cert".

## Closed questions (owner)

1. Plan order: #5, then #6, then this implementation, then #4.
2. `CERT_FETCH_ENDPOINTS`: operator **and** Cloud helper (#7). Format above.
