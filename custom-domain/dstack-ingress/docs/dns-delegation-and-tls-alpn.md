# DNS Delegation, Wildcards & TLS-ALPN-01

## Wildcard Domain Support

You can use a wildcard domain (e.g. `*.myapp.com`) to route all subdomains to a single dstack application:

- The TXT record is automatically set as `_dstack-app-address-wildcard.myapp.com` (instead of `_dstack-app-address.*.myapp.com`)
- CAA records use both the `issuewild` and `issue` tags on the base domain: `issuewild` alone would leave other CAs free to issue for non-wildcard subdomains
- If the base domain is a zone apex (`*.myapp.com` served off the `myapp.com` zone), that `issue` record replaces any existing `issue` values there and governs every name in the zone without its own CAA record, so other CAs or ACME accounts can no longer issue for them. The container warns about this; give those names their own CAA records, or set `SET_CAA=false`. On Route53 this also removes the Amazon `issue` values that older versions wrongly added at the apex
- Two deployments with different ACME accounts, one serving `myapp.com` and one `*.myapp.com`, both write the `issue` record at `myapp.com` and overwrite each other's on every pass. Serve both names from one deployment, or set `SET_CAA=false` on one of them
- Requires dstack-gateway with wildcard TXT resolution support ([dstack#545](https://github.com/Dstack-TEE/dstack/pull/545))

## ACME Challenge Delegation (Least-Privilege DNS Token)

By default the DNS token must be able to edit the **served domain's own zone** (to write `_acme-challenge`, and — with `SET_CAA` — the CAA record). If the served name lives under a shared production zone (e.g. `svc.example.com` under `example.com`), that token can edit every record in the zone, which may be more privilege than you want.

> **Renamed.** This was `ACME_CHALLENGE_ALIAS`, from when the challenge was the only thing delegated. The old name is **not** accepted — a deployment still setting it silently leaves delegation mode and starts writing to the served domain's zone, which is what delegation exists to avoid. Rename it when upgrading.

Set `DELEGATION_ZONE=<delegation-zone>` to move every name this deployment needs into a zone your token controls. You create three CNAMEs in the served domain's zone **once, before deploying**, and then never touch DNS again — not when the app id moves, not when the ACME account is recreated, not when the gateway moves:

```
svc.example.com                      CNAME  svc.example.com.deleg.example.net
_dstack-app-address.svc.example.com  CNAME  _dstack-app-address.svc.example.com.deleg.example.net
_acme-challenge.svc.example.com      CNAME  _acme-challenge.svc.example.com.deleg.example.net
```

dstack-ingress publishes what they point at, in the delegation zone:

```
svc.example.com.deleg.example.net                      A      <address of GATEWAY_DOMAIN>
svc.example.com.deleg.example.net                      CAA    0 issue "letsencrypt.org;validationmethods=dns-01;accounturi=…"   (SET_CAA, on by default here)
_dstack-app-address.svc.example.com.deleg.example.net  TXT    "<app-id>:<port>"
_acme-challenge.svc.example.com.deleg.example.net      TXT    <challenge>   (transient)
```

Challenge TXT writes add a value and cleanups delete only that value, so two
instances of the same app can prove control at once without deleting each
other's in-flight record. `_dstack-app-address` is still a single value.

Cloudflare stores each TXT value as its own record, so add and delete are
atomic per value. Route53 and Namecheap replace a whole RRset or zone: two
replicas that read-modify-write at the same time can still drop a sibling.
The auth hook re-reads the record after the propagation wait and writes again
if our value is gone. That is best-effort; #3's renewal stagger makes true
overlap uncommon.

With `SET_CAA` the gateway pointer and the CAA share a name. Cloudflare answers a CAA query with the CAA beside a CNAME, so the pointer stays a CNAME there. Elsewhere it is an A record: by the DNS rules resolvers follow a CNAME without looking beside it, and Route53 and Linode refuse the pair. The address is the one `GATEWAY_DOMAIN` resolves to when the container writes it, and it is refreshed every `RENEW_INTERVAL`, so a gateway move reaches DNS only then, and only one of the gateway's addresses is published.

**A wildcard needs a fourth CNAME.** RFC 8659 evaluates `*.app.example.com` at `app.example.com`, so the base gets its own alias and the container publishes `issuewild` and `issue` CAA records behind it:

```
*.app.example.com                            CNAME  app.example.com.deleg.example.net
app.example.com                              CNAME  app.example.com.deleg.example.net
_dstack-app-address-wildcard.app.example.com CNAME  _dstack-app-address-wildcard.app.example.com.deleg.example.net
_acme-challenge.app.example.com              CNAME  _acme-challenge.app.example.com.deleg.example.net
```

The base has to be a name you can alias, which rules out a zone apex — an apex carries SOA and NS records and a CNAME excludes them. `*.example.com` served straight off the `example.com` zone is therefore not a fit for delegation; a label down, `*.app.example.com`, is.

The records above are checked the same way `tls-alpn-01` checks its own: two DoH resolvers, both CAA wire formats, and `DNS_SETUP_MODE` deciding what happens while they are missing.

Later passes check only the `_acme-challenge` CNAME, plus that no CAA record forbids issuance. Under `dns-01` the CA reads a TXT record and never connects here, so the other two records are about serving rather than issuance, and a renewal is not blocked on them — a routing problem can be fixed at any time, an expired certificate cannot. They are still checked on the first pass, where the point is to tell you whether you created them correctly. `wait` (the default) blocks until they appear, so you can start the container and create the records afterwards; `print` lists them and continues without checking; `webhook` POSTs them to `DNS_WEBHOOK_URL` for an operator service to create automatically.

## Certificates without DNS Credentials (`tls-alpn-01`)

The default `dns-01` flow needs a DNS API token inside the CVM: the container creates the CNAME, TXT and CAA records itself. `CHALLENGE_TYPE=tls-alpn-01` removes that requirement — nothing in the container can touch your DNS zone — at the cost of you creating three records by hand (or via a webhook).

```yaml
services:
  dstack-ingress:
    image: ghcr.io/dstack-tee/dstack-ingress:<tag>
    environment:
      - CHALLENGE_TYPE=tls-alpn-01
      - DOMAIN=app.example.com
      - TARGET_ENDPOINT=http://app:80
      # Printed as the CNAME target, and used to verify that the hostname
      # really resolves to the gateway before issuance starts.
      - GATEWAY_DOMAIN=gateway.dstack-prod5.phala.network
      # - ACME_EMAIL=you@example.com   # optional, and published
      # - DNS_SETUP_MODE=wait          # default; blocks until the records exist
    ports:
      - "443:443"
    volumes:
      - /var/run/dstack.sock:/var/run/dstack.sock
      - cert-data:/etc/letsencrypt
      - evidences:/evidences
```

On first start the container prints the exact records to create, then polls public DNS until they are visible:

```
==========================================================================
  DNS records required for app.example.com
==========================================================================
  CNAME  app.example.com
         -> gateway.dstack-prod5.phala.network
  TXT    _dstack-app-address.app.example.com
         -> b1ea785543bbbb19ce9de33744321360992bf63b:443
  CAA    app.example.com
         -> 0 issue "letsencrypt.org;validationmethods=tls-alpn-01;accounturi=https://..."
==========================================================================
```

`DNS_SETUP_MODE` picks what happens after printing: `wait` (default) blocks until the records resolve or `DNS_SETUP_TIMEOUT` elapses; `print` continues immediately; `webhook` POSTs the records to `DNS_WEBHOOK_URL` first and then waits, so a service of yours can create them automatically.

### The TXT Record Names an *Instance*, Not an App

Under `dns-01` the TXT record carries the **app ID** and the gateway load-balances across every instance of the app. `tls-alpn-01` cannot work that way. The challenge is answered by whichever instance holds the ACME order, and Let's Encrypt validates from several vantage points at once (5 distinct source IPs within ~2 seconds, measured), while the gateway races connections across the app's instances. The challenge would land on the wrong replica almost every time. So this mode publishes the **instance ID** instead, pinning the hostname to one instance.

Two consequences:

- **`tls-alpn-01` mode is effectively single-instance.** All traffic for the hostname goes to the pinned instance; you lose the gateway's failover.
- **The TXT record changes when the CVM instance is replaced.** Redeploying means updating DNS. `DNS_SETUP_MODE=webhook` exists so this can be automated; doing it by hand means downtime on every redeploy.

### Limitations

- **No wildcards.** RFC 8737 forbids `tls-alpn-01` for wildcard identifiers, and the CA will not offer the challenge. The container refuses to start rather than serve a name it can never obtain a certificate for, so a wildcard anywhere in `DOMAIN`/`DOMAINS` is a startup error even if the other names are fine. Use `dns-01` for `*.example.com`.
- **The gateway must be reachable on port 443.** The CA connects to port 443 of whatever the CNAME resolves to; the port is fixed by the protocol.
- **CAA must permit `tls-alpn-01`.** A record left over from a `dns-01` deployment says `validationmethods=dns-01` and will make the CA refuse. The container checks this before asking for a certificate (except with `DNS_SETUP_MODE=print`), so you get a clear message instead of a failed validation.
- **Losing the `cert-data` volume changes the account URI.** With `dns-01` the container just rewrites the CAA record; here it cannot, so a pinned `accounturi` would start rejecting issuance until you update it by hand.

### Webhook Payload

`DNS_SETUP_MODE=webhook` POSTs this envelope to `DNS_WEBHOOK_URL`:

```json
{
  "payload": "{\"app_id\":\"…\",\"challenge\":\"tls-alpn-01\",\"domain\":\"app.example.com\",\"instance_id\":\"…\",\"records\":[…],\"timestamp\":1234567890,\"version\":1}",
  "hmac_sha256": "…",
  "attestation": { "quote": "…", "event_log": "…", "attestation": "…", "report_data": "…" }
}
```

`attestation` holds the `GetQuote` response (TDX only) and, on dstack 0.6+, the `/v1/Attest` response's `attestation` field.

`payload` is a *string* so you sign and hash exactly the bytes you received. Verify `hmac_sha256` with `DNS_WEBHOOK_TOKEN`, and — since this request asks you to point a hostname at the instance it names — verify `attestation` too (dstack-verifier `/verify` takes it as is): its `report_data` is `sha256(payload)`, so it proves which enclave produced those records. Check the app ID and measurements in it before changing DNS. Take `report_data` from the verified result — `sha256(payload)` in its first 32 bytes, then 32 zero bytes — not from `attestation.report_data`, which the container fills in itself.

Neither the HMAC nor the attestation expires, so a captured envelope stays valid forever; replaying an old one would point the hostname back at an instance that no longer serves it. The `timestamp` inside `payload` is covered by both, so use it: reject envelopes more than a few minutes old, and remember, per `domain`, the `timestamp` of the last one you applied. Reject anything older. A failed POST is retried with the identical envelope, so treat a byte-identical `payload` as a retry of the one already applied rather than a new request.

`records` can hold several records with the same type and name: a wildcard asks for both an `issue` and an `issuewild` CAA at its base. Create each one; do not replace by type and name alone.

### Why lego and not certbot

certbot cannot do `tls-alpn-01`. Its standalone plugin is HTTP-01 only, the maintainers declined to implement the challenge ([certbot#6724](https://github.com/certbot/certbot/issues/6724)), and the `acme` library removed it outright in 4.2.0 — the last release carrying `acme.standalone.TLSALPN01Server` is 4.1.1, where it is already marked deprecated. This path therefore runs [lego](https://github.com/go-acme/lego), pinned by checksum in the Dockerfile. The `dns-01` path still uses certbot and is untouched.

Because haproxy owns the public port, the proxy peeks at each ClientHello and forwards only connections advertising the `acme-tls/1` ALPN protocol to lego's responder on loopback; everything else goes to the normal TLS frontend. Issuance and renewal therefore never interrupt serving traffic. In this mode haproxy starts on a self-signed placeholder certificate — it has to be listening before the first certificate can be issued — and reloads onto the real one as soon as it arrives.
