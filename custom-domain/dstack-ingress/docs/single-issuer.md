# Single issuer per app, then distribute the certificate

Design for item #3 of Phala-Network/phala-cloud-monorepo#3545.
Review this before any code.

We do **not** modify lego (no patch, no fork, no upstream ask). One app id
across many replicas is our product feature; lego's 409 fallback is left
as-is. A race that reaches lego may spend one extra certificate slot. We
make that case rare in our loop and tell the customer the residual risk.

## Problem

One domain is one app id, spanning several nodes or regions. All instances
already derive the same TLS private key (`DETERMINISTIC_TLS_KEY`). They must
also share **one certificate per renewal cycle**.

Let's Encrypt's 5-certificates-per-identifiers-per-7-days limit is spent even
on ARI `replaces` (Boulder `ra/ra.go` `countCertificateIssued`). Per-CVM
issuance cannot fit 6-day certs. `replaces` must be sent by the **same ACME
account** that holds the cert (item #2), and a certificate can only be replaced
once: a second `replaces` for that cert returns **409 `alreadyReplaced`**.

lego (v5.3 through 5.10) on 409 clears `replaces` and re-orders
(`acme/api/order.go`). That extra order spends a 5/7d slot. We do not change
that. Official lego binaries only.

Constraints that rule out the obvious stores:

- Distribution must work **across regions**. Node-local volumes, the gateway's
  disk, and "the other container on this host" are not a bus.
- Boulder does **not** implement RFC 8555 account `orders`. An instance cannot
  list "the certificates this account issued" and download the latest.

Out of scope: a separate ACME challenge zone; several independent apps issuing
the same identifier set; patching or wrapping lego's order retry.

## Goal

```
  replica A (region 1)     replica B (region 2)     replica C (region 3)
         |                        |                        |
         +----- same app id, same KMS, same TLS key -------+
         |                        |                        |
         |         usually one newOrder per cycle          |
         |         (a race may spend one extra slot)       |
         |                        |                        |
         +----- every replica serves the same cert --------+
```

Any replica may be the issuer. The others **fetch** that cert (public name
and `CERT_FETCH_ENDPOINTS`) and install it under the derived key. We avoid
calling lego until fetch and stagger say nobody else has a newer leaf.

## Prerequisites (already decided)

| Flag | Why |
|------|-----|
| `DETERMINISTIC_TLS_KEY=true` | Same private key on every replica, so a fetched cert is installable. |
| `DETERMINISTIC_ACME_ACCOUNT=true` | Same ACME account, so `replaces` is the same account. |

Without both, this design does not run: keep today's per-instance issuance.

**Plan order (owner):** #5 (dns-01 → official lego, no 409 patch), then #6
(P-384 / v2 derivation), then this loop, then #4 (`SET_ALIAS=false`).

## How a replica gets a certificate

On every pass, for each domain:

```
1. If the local leaf is usable (install checks) and not due: done.
2. Fetch from every peer endpoint (see "Where to fetch"), SNI = the domain.
   Install the first leaf that passes the install checks and is newer than
   the local leaf.
3. If still no usable not-due leaf:
   a. Bootstrap (no local leaf): wait the issuance-length jitter, watching
      for a foreign in-flight challenge TXT (#1). Fetch again.
   b. Renewal (local leaf is due): wait the per-instance stagger inside
      the due/ARI window (hash of instance_id and domain). Fetch again.
4. Only then order via lego:
     - If we have a previous matching leaf: lego will send replaces.
     - If we have none: new order (bootstrap).
   If two replicas still reach this step, lego may 409 and re-order
   without replaces: one extra certificate (see "Customer risk").
5. Escape: if fetch keeps failing and the local leaf is inside the hard
   expiry floor, order even without a successful fetch (see "Escape").
6. On success: install, serve. Other replicas pick it up at step 2.
```

### Where to fetch (GeoDNS)

The certificate is public: whoever issued it is terminating TLS with it.
Handshaking **only the public name is not enough**. With GeoDNS or a
per-region LB, a replica in region 2 never reaches a region-1 issuer.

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
single-region app and **wrong** for GeoDNS / per-region LB. Adding a node
in a new region is a compose change (the list is part of the compose hash).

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

Every replica holds the same cert, so they all become due together. With
no 409 override, that is dangerous if they all order. **Renewal stagger**
spreads who may order (next section). A fetched cert that is already due
is not installed as "current"; the replica continues into stagger / order.

### Renewal stagger (inside the due window)

Once the leaf is due, do **not** order immediately. Delay:

```
window_s = max(issuance_budget_s, 900)
issuance_budget_s = max(DELEGATION_PROPAGATION_SECONDS, 120) + 180
stagger_s = uint32(sha256(instance_id || "\0" || domain)[:4]) % window_s
```

`issuance_budget_s` is a lower bound on one dns-01 issuance (propagation
plus ACME). The window is at least 15 minutes so a winner can finish and
become fetchable before the next replica's stagger expires.

This is deterministic (same instance, same domain, same delay). It is not
a lock. During the wait, keep fetching (step 2). If a newer matching leaf
appears, install it and **do not order**.

Take back the earlier "don't add renewal jitter" line: without a 409
override, the stagger is what saves slots.

### Bootstrap (no local leaf)

Two replicas with no cert, both ordering, both succeed: two weekly slots
gone (no 409; there is nothing to replace).

Same `issuance_budget_s` window, same hash delay. Plus the in-flight
signal from item #1: if `_acme-challenge` already has a TXT value that is
not ours, someone else is proving the name — wait and fetch, do not order.
Stale values from a crashed replica must not block forever: ignore a
foreign value older than one window (TXT TTL is 60 s; treat "still present
after one window" as stale and order). Our own value does not count as
foreign.

`DSTACK_INSTANCE_ID` is already in the environment.

### Escape: issuer died before anyone fetched

If the winner issued, then died before any peer fetched, fetch keeps
failing. Without an escape, every replica serves until the old leaf
expires.

**Escape:** if fetch keeps failing and the local matching leaf is inside a
hard floor of expiry — **24 hours**, or one quarter of the lifetime,
whichever is smaller — order anyway. That spends one of the five weekly
slots. Acceptable: the alternative is an expired cert on every replica.

Do not take this path while a matching newer leaf is still fetchable, or
while the local leaf is outside the floor.

### What we do *not* do on 409

We do not wrap, patch, or configure lego to skip its `alreadyReplaced`
retry. If our stagger and fetch failed to keep a second replica out of
`lego run`, lego may issue one extra certificate. That is the residual
risk, not a bug in this design.

## Customer risk

Under a race, **at most one extra certificate per race** (lego's one
retry without `replaces`). We do not loop.

**Expected rate.** Replicas only order after fetch misses and their
stagger expires. A second replica orders in the same race only if it
reaches `lego run` before the winner's leaf is fetchable on
`CERT_FETCH_ENDPOINTS` or the public name — roughly, if two staggers
fall within one `issuance_budget_s` (~5 minutes for delegated dns-01)
*and* fetch cannot see the winner. With a ≥15 minute stagger window and
working fetch endpoints, that should be uncommon. Bootstrap uses the
same window plus the challenge-TXT signal.

**Worst case against 5 per 7 days.** Short-lived certs need about 2–3
issuances per week for the whole deployment. Each race can add one extra.
If fetch is completely broken (empty `CERT_FETCH_ENDPOINTS` under GeoDNS,
or every peer down) and N replicas all pass stagger without seeing each
other, up to N issuances can land in one window. For **N ≥ 5** that can
exhaust the week's budget in a single bad cycle. Operators of multi-region
apps must set `CERT_FETCH_ENDPOINTS` (or let Cloud #7 fill it). That
failure mode is configuration, not an expected steady state.

Tell the customer this in product copy when we ship: shared account +
fetch + stagger; a rare race costs one extra slot; GeoDNS without
`CERT_FETCH_ENDPOINTS` is the dangerous case.

## Serving before we have a leaf

Unchanged: dns-01 with no cert on disk fetches (or issues) before haproxy
starts. tls-alpn-01 already starts haproxy on a placeholder so the CA can
complete the handshake. Fetch-from-443 only helps once **some** replica is
serving the real leaf.

## Failure modes

| Situation | Behaviour |
|-----------|-----------|
| We are the only replica | Fetch fails, stagger/jitter expires, we issue, we serve. |
| Peer already renewed, we still have the old leaf | Fetch from peer endpoints; install if newer. |
| Issuer was in another GeoDNS region | Public name misses; `CERT_FETCH_ENDPOINTS` hits that region's gateway. |
| Issuer died after issue, before anyone fetched | Fetch fails; once inside the hard floor, order again (one slot). |
| Peer is issuing right now | Foreign challenge TXT or stagger: wait and fetch. |
| Two replicas still order | lego may spend one extra slot. See "Customer risk". |
| Public name does not reach any replica yet | Fetch fails. Bootstrap issue still works for dns-01. |
| `SET_ALIAS=false` (item #4), customer LB is down | Fetch the gateways in `CERT_FETCH_ENDPOINTS`. Do not order a second cert if we still have a matching leaf outside the hard floor. |
| Derived key and fetched leaf disagree | Ignore the fetch. Do not install. |
| Fetched leaf is older than local | Ignore. Never downgrade. |

## Tests (when coding)

- Fetch installs a handshake leaf iff every install check passes; rejects
  a different SPKI, a staging leaf on prod, a missing SAN, and an older
  `notAfter`.
- Fetch walks `CERT_FETCH_ENDPOINTS` before the public name.
- Renewal stagger is a function of instance id and domain; window ≥
  issuance budget and ≥ 900 s.
- After stagger, a replica that can fetch a newer leaf does not order.
- Bootstrap jitter is a function of instance id; window ≥ issuance time.
- Foreign `_acme-challenge` TXT delays issue; a stale one does not.
- Hard-floor escape orders only then.
- A not-due matching local cert never issues.
- "Due" prefers a mocked ARI window over the 2/3 fallback.

No test that lego's 409 path is suppressed: we do not suppress it.

## What this document is not

- Item #4 (`SET_ALIAS=false`): the public name is the customer LB; fetch
  still needs `CERT_FETCH_ENDPOINTS` for the per-node gateways.
- Item #5/#6: official lego 5.10.3, `--key-type`, P-384 v2 derivation.
  The loop must pass `--key-type` explicitly. No from-source lego build.
- A lock service, a shared volume, or a Phala Cloud API for "give me the
  cert" — see "Later", below.

## Later (not this item)

Coordinate "only one instance refreshes" through the **dstack gateway**
(a lease, or a shared cert store the gateway provides) instead of anything
in lego. Do not build that now.

Caveat: on Phala Cloud each node runs its own standalone gateway, and the
HAProxy direct path (Cloud #8) bypasses the gateway. Cross-region
coordination through the gateway therefore needs its own design with the
dstack/Cloud side.

## Closed questions (owner)

1. Plan order: #5, then #6, then this implementation, then #4.
2. `CERT_FETCH_ENDPOINTS`: operator **and** Cloud helper (#7). Format above.
3. Do not modify lego. Residual extra issuance is a customer-facing risk.
