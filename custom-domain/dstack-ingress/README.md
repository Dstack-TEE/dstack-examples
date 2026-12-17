# dstack-ingress

TCP proxy with automatic TLS termination for dstack applications.

## Overview

dstack-ingress is a HAProxy-based L4 (TCP) proxy that provides:

- Automatic SSL certificate provisioning and renewal via Let's Encrypt (`dns-01` and `tls-alpn-01`)
- Opt-in ACME certificate profiles (`ACME_PROFILE=shortlived` for 6-day certs, `tlsserver` for 45-day, `classic`)
- Multi-provider DNS support (Cloudflare, Linode DNS, Namecheap, Route53)
- Pure TCP proxying — all protocols (HTTP, WebSocket, gRPC, arbitrary TCP) work transparently
- Wildcard domain support and SNI-based multi-domain routing
- Certificate evidence generation for TEE attestation verification
- Strong TLS configuration (TLS 1.2+, hybrid post-quantum key exchange `X25519MLKEM768` / `SecP256r1MLKEM768`, AES-256-GCM / ChaCha20-Poly1305)

## How It Works

1. **Bootstrap**: On first start, obtains SSL certificates from Let's Encrypt using `dns-01` validation (configuring CNAME/A, TXT, and optional CAA records) or prints/webhooks the required records in `tls-alpn-01` mode.
2. **TLS Termination**: HAProxy terminates TLS and forwards the decrypted TCP stream to your backend at L4.
3. **Certificate Renewal**: A background daemon checks for renewal every 12 hours (or every 6 hours by default for `ACME_PROFILE=shortlived`). Failed domains back off independently by error class and emit structured log events; healthy domains continue serving uninterrupted, and HAProxy reloads gracefully with zero downtime on renewal.
4. **Evidence Generation**: Generates cryptographically linked attestation evidence (ACME account, certificates, TDX quote / dstack attestation) for TEE verification.

## Quickstart

### Single Domain

```yaml
services:
  dstack-ingress:
    image: ghcr.io/dstack-tee/dstack-ingress:2.8@sha256:60e682449534715a2f2e5b72326ca4229209c8e26c931c6f34d27e02200ac086
    ports:
      - "443:443"
    environment:
      - DNS_PROVIDER=cloudflare
      - CLOUDFLARE_API_TOKEN=${CLOUDFLARE_API_TOKEN}
      - DOMAIN=${DOMAIN}
      - GATEWAY_DOMAIN=${GATEWAY_DOMAIN}
      - CERTBOT_EMAIL=${CERTBOT_EMAIL}
      - SET_CAA=true
      - TARGET_ENDPOINT=app:80
    volumes:
      - /var/run/dstack.sock:/var/run/dstack.sock
      - /var/run/tappd.sock:/var/run/tappd.sock
      - cert-data:/etc/letsencrypt
      - evidences:/evidences
    restart: unless-stopped

  app:
    image: your-app
    volumes:
      - evidences:/evidences:ro
    restart: unless-stopped

volumes:
  cert-data:
  evidences:
```

`TARGET_ENDPOINT` accepts bare `host:port` (preferred) or with protocol prefix (`http://app:80`, `grpc://app:50051`). The protocol prefix is stripped — HAProxy forwards raw TCP regardless of protocol.

### Multi-Domain with Routing

Use `ROUTING_MAP` to route different domains to different backends via SNI:

```yaml
services:
  ingress:
    image: ghcr.io/dstack-tee/dstack-ingress:2.8@sha256:60e682449534715a2f2e5b72326ca4229209c8e26c931c6f34d27e02200ac086
    ports:
      - "443:443"
    environment:
      DNS_PROVIDER: cloudflare
      CLOUDFLARE_API_TOKEN: ${CLOUDFLARE_API_TOKEN}
      CERTBOT_EMAIL: ${CERTBOT_EMAIL}
      GATEWAY_DOMAIN: gateway.dstack-prod5.phala.network
      SET_CAA: true
      DOMAINS: |
        app.example.com
        api.example.com
      ROUTING_MAP: |
        app.example.com=app-main:80
        api.example.com=app-api:8080
    volumes:
      - /var/run/dstack.sock:/var/run/dstack.sock
      - /var/run/tappd.sock:/var/run/tappd.sock
      - letsencrypt:/etc/letsencrypt
      - evidences:/evidences
    restart: unless-stopped

  app-main:
    image: nginx
    volumes:
      - evidences:/evidences:ro
    restart: unless-stopped

  app-api:
    image: your-api
    volumes:
      - evidences:/evidences:ro
    restart: unless-stopped

volumes:
  letsencrypt:
  evidences:
```

### Wildcard Domain

```yaml
services:
  dstack-ingress:
    image: ghcr.io/dstack-tee/dstack-ingress:2.8@sha256:60e682449534715a2f2e5b72326ca4229209c8e26c931c6f34d27e02200ac086
    ports:
      - "443:443"
    environment:
      - CLOUDFLARE_API_TOKEN=${CLOUDFLARE_API_TOKEN}
      - DOMAIN=*.myapp.com
      - GATEWAY_DOMAIN=gateway.dstack-prod5.phala.network
      - CERTBOT_EMAIL=${CERTBOT_EMAIL}
      - SET_CAA=true
      - TARGET_ENDPOINT=http://app:80
    volumes:
      - /var/run/dstack.sock:/var/run/dstack.sock
      - /var/run/tappd.sock:/var/run/tappd.sock
      - cert-data:/etc/letsencrypt
    restart: unless-stopped
  app:
    image: nginx
    restart: unless-stopped
volumes:
  cert-data:
```

## Documentation

| Guide | Contents |
|-------|----------|
| [Configuration Reference](docs/configuration.md) | All required, conditionally required, and optional environment variables, validation rules, and legacy aliases |
| [ACME & Certificates](docs/acme-and-certificates.md) | Short-lived 6-day certificates (`ACME_PROFILE=shortlived`), deterministic TLS keys, structured logs, backoff, and `healthcheck` |
| [DNS Providers](docs/dns-providers.md) | Cloudflare, Linode, Namecheap, and Route53 credentials, permissions, and Compose examples |
| [DNS Delegation, Wildcards & TLS-ALPN-01](docs/dns-delegation-and-tls-alpn.md) | Wildcard CAA rules, least-privilege `DELEGATION_ZONE`, and credential-free `tls-alpn-01` mode + webhook |
| [Networking, TLS & Attestation](docs/networking-and-attestation.md) | Hybrid PQC TLS, PROXY protocol (`ACCEPT_`/`SEND_PROXY_PROTOCOL`), `/evidences/` endpoint, and verification chain |
| [Building & Releasing](docs/building-and-releasing.md) | Reproducible builds, OCI metadata, SLSA provenance, and `pin-release.sh` |
| [Testing](docs/testing.md) | Unit tests, staging verification, and CVM end-to-end testing |

## License

MIT License

Copyright (c) 2025

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
