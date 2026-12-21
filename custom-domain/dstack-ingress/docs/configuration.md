# Configuration Reference

Settings are validated at startup. Any invalid value stops the container with an error naming the variable: booleans must be exactly `true` or `false`, ports `1`–`65535` without leading zeros, counts and intervals whole numbers, and every `DOMAIN`/`DOMAINS` entry a valid hostname or `*.` wildcard.

## Required

| Variable | Description |
|----------|-------------|
| `DOMAIN` or `DOMAINS` | The domain to serve, or several in `DOMAINS`; both may be set. `DOMAINS` takes one domain per line, or a single comma-separated line (commas in a multi-line value are not separators). Supports wildcards (`*.example.com`). Lines starting with `#` are ignored. Without `ROUTING_MAP`, all of them go to `TARGET_ENDPOINT` |
| `GATEWAY_DOMAIN` | dstack gateway domain (e.g. `gateway.dstack-prod5.phala.network`). Published as your domain's CNAME target, so its first label must start with a letter or digit — Android's resolver rejects a leading underscore in an address lookup (including CNAME targets), so the older `_.<gateway-domain>` form resolves everywhere except Android |
| `TARGET_ENDPOINT` or `ROUTING_MAP` | `TARGET_ENDPOINT` accepts bare `host:port` (preferred) or with protocol prefix (`http://app:80`, `grpc://app:50051`; stripped at L4). `ROUTING_MAP` routes per SNI: `domain=host:port` per line (`*.example.com=host:port` matches one label, exact entries take precedence, unmatched names go to the first entry; every name must still appear in `DOMAIN`/`DOMAINS`) |

## Conditionally Required

| Condition | Variable(s) | Description |
|-----------|-------------|-------------|
| `CHALLENGE_TYPE=dns-01` + Cloudflare | `CLOUDFLARE_API_TOKEN` | Cloudflare API token (`Zone:Read`, `DNS:Edit`). See [DNS Providers](dns-providers.md#cloudflare) |
| `CHALLENGE_TYPE=dns-01` + Linode | `LINODE_API_TOKEN` | Linode Personal Access Token (`Domains: Read/Write`). See [DNS Providers](dns-providers.md#linode-dns) |
| `CHALLENGE_TYPE=dns-01` + Namecheap | `NAMECHEAP_USERNAME`, `NAMECHEAP_API_KEY`, `NAMECHEAP_CLIENT_IP` | Namecheap API credentials and whitelisted node IP. See [DNS Providers](dns-providers.md#namecheap) |
| `CHALLENGE_TYPE=dns-01` + Route53 | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_ROLE_ARN` | AWS credentials and IAM role ARN (also set `DNS_PROVIDER=route53`). See [DNS Providers](dns-providers.md#route53) |
| `DNS_SETUP_MODE=webhook` | `DNS_WEBHOOK_URL` | Endpoint to notify with required DNS records |

## Optional

### ACME & Certificates

| Variable | Default | Description |
|----------|---------|-------------|
| `CHALLENGE_TYPE` | `dns-01` | `dns-01` (lego + DNS credentials) or `tls-alpn-01` (lego, no DNS credentials) |
| `ACME_PROFILE` | | ACME certificate profile (e.g. `shortlived` for ~6-day certificates, `tlsserver` for 45-day, `classic`). Strict by default; prefix with `preferred:` (e.g. `preferred:shortlived`) to allow fallback. See [ACME & Certificates](acme-and-certificates.md) |
| `ACME_EMAIL` | | Optional, public ACME contact address (`CERTBOT_EMAIL` still works). See [ACME & Certificates](acme-and-certificates.md#the-acme-contact-address-is-optional-and-public) |
| `ACME_STAGING` | `false` | Use Let's Encrypt staging, in either mode (`CERTBOT_STAGING` still works) |
| `ACME_DIRECTORY_URL` | | ACME directory URL of a test server such as Pebble (takes precedence over `ACME_STAGING`; CAA records always name `letsencrypt.org`) |
| `RENEW_INTERVAL` | `43200` (`21600` for `shortlived`) | Seconds between successful certificate checks per domain. Failed domains back off independently by error class (`rate_limited`, `config_error`, `acme_transient`, `transient`) |
| `RENEW_DAYS_BEFORE` | client default | Days of remaining lifetime that trigger renewal (passed to lego as `--renew-days`). Must be `< 5` when `ACME_PROFILE=shortlived` |
| `DETERMINISTIC_TLS_KEY` | `false` | Derive a stable TLS key per domain from the dstack KMS for SPKI pinning. Unset `TLS_KEY_TYPE` keeps v1 P-256. See [ACME & Certificates](acme-and-certificates.md#deterministic-tls-keys-spki-pinning) |
| `TLS_KEY_TYPE` | `P-384` if `DETERMINISTIC_TLS_KEY` is false; `P-256` if true and unset | `P-384` (v2) or `P-256` (v1). Unset + `DETERMINISTIC_TLS_KEY=true` stays v1 so a pinned SPKI does not change on upgrade. New deterministic deployments should set `TLS_KEY_TYPE=P-384`. Random keys default to P-384 (nothing pins them). Passed to lego as `--key-type`. |
| `DETERMINISTIC_ACME_ACCOUNT` | `false` | Derive the ACME account key from the app key so every replica shares one account. See [ACME & Certificates](acme-and-certificates.md#shared-acme-account-derived-from-the-app-key) |


### DNS & Challenge Delegation

| Variable | Default | Description |
|----------|---------|-------------|
| `DNS_PROVIDER` | detected | `dns-01`: `cloudflare`, `linode`, `namecheap`, or `route53`. Detected from the credential variable when unset; set explicitly for `route53` |
| `SET_CAA` | `false` (`true` with `DELEGATION_ZONE`) | Enable CAA DNS record (`dns-01` only). Except on Cloudflare, non-wildcard domains with a CAA record use an `A` record instead of a `CNAME` (refreshed every `RENEW_INTERVAL`); Linode always uses an `A` record. See [DNS Delegation & TLS-ALPN-01](dns-delegation-and-tls-alpn.md) |
| `TXT_PREFIX` | `_dstack-app-address` | DNS TXT record prefix |
| `DELEGATION_ZONE` | | Zone this container writes into, so the DNS token needs no access to the served domain's own zone. See [DNS Delegation & TLS-ALPN-01](dns-delegation-and-tls-alpn.md#acme-challenge-delegation-least-privilege-dns-token) |
| `DELEGATION_PROPAGATION_SECONDS` | `120` | Wait after writing the delegated challenge TXT before validation (must outlast the 60s record TTL) |
| `DOH_RESOLVERS` | Google + Cloudflare | Comma-separated DoH endpoints used to verify records and check CAA before issuing (`DOH_RESOLVER` still works) |

### Operator DNS Setup & Webhook

| Variable | Default | Description |
|----------|---------|-------------|
| `DNS_SETUP_MODE` | `wait` | How to handle operator-managed records (`tls-alpn-01` and `dns-01` delegation): `wait`, `print`, or `webhook` |
| `DNS_SETUP_TIMEOUT` | `1800` | Seconds to wait for operator-managed records to appear |
| `DNS_SETUP_INTERVAL` | `15` | Seconds between DNS verification checks |
| `DNS_WEBHOOK_TOKEN` | | Shared secret for HMAC-SHA256 signing of webhook payloads |
| `DNS_WEBHOOK_TIMEOUT` | `15` | Seconds per webhook POST attempt |
| `DNS_SETTLE_SECONDS` | `30` | `tls-alpn-01`: wait after DNS verifies on first pass so the gateway's TXT cache expires |

### HAProxy & Network

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `443` | HAProxy listen port |
| `MAXCONN` | `4096` | HAProxy max connections |
| `TIMEOUT_CONNECT` | `10s` | Backend connect timeout (must include unit suffix, e.g. `10s`, `5m`) |
| `TIMEOUT_CLIENT` | `86400s` | Client-side timeout (24h for long-lived connections) |
| `TIMEOUT_SERVER` | `86400s` | Server-side timeout |
| `ALPN` | | TLS ALPN protocols (e.g. `h2,http/1.1`). Only set if backends support h2c |
| `ACCEPT_PROXY_PROTOCOL` | `false` | Read client address from PROXY protocol v1/v2 on `PORT`. See [Networking & Attestation](networking-and-attestation.md#client-address-proxy-protocol) |
| `SEND_PROXY_PROTOCOL` | `false` | Send client address to backends using PROXY protocol v2 |
| `TLSALPN_ADDRESS` | `127.0.0.1` | Loopback address lego's ACME responder binds to |
| `TLSALPN_PORT` | `9443` | Loopback port lego's ACME responder binds to |
| `TLS_TERMINATE_PORT` | `9444` | Loopback port the TLS frontend moves to in `tls-alpn-01` mode |

### Evidence Server

| Variable | Default | Description |
|----------|---------|-------------|
| `EVIDENCE_SERVER` | `true` | Serve evidence files at `/evidences/` on the TLS port. Set `false` for server-speaks-first backends. See [Networking & Attestation](networking-and-attestation.md#evidence--attestation) |
| `EVIDENCE_PORT` | `80` | Internal loopback port for the evidence HTTP server |

### Provider-Specific

| Variable | Default | Description |
|----------|---------|-------------|
| `AWS_REGION` | `us-east-1` | AWS region for Route53 |
| `NAMECHEAP_SANDBOX` | `false` | Use the Namecheap sandbox API |

## Legacy Aliases, Removed & Ignored Variables

- **Legacy aliases (still accepted)**: `CERTBOT_EMAIL` -> `ACME_EMAIL`, `CERTBOT_STAGING` -> `ACME_STAGING`, `DOH_RESOLVER` -> `DOH_RESOLVERS`.
- **Removed (no longer accepted)**: `ACME_CHALLENGE_ALIAS` was renamed to `DELEGATION_ZONE` and is **not** accepted; upgrade to `DELEGATION_ZONE`.
- **Ignored L7 variables (warn at startup)**: `CLIENT_MAX_BODY_SIZE`, `PROXY_READ_TIMEOUT`, `PROXY_SEND_TIMEOUT`, `PROXY_CONNECT_TIMEOUT`, `PROXY_BUFFER_SIZE`, `PROXY_BUFFERS`, `PROXY_BUSY_BUFFERS_SIZE`.
