# Networking, TLS & Attestation

## TLS & Post-Quantum Cryptography

HAProxy terminates TLS at L4 (`mode tcp`) and forwards the decrypted TCP stream to the configured backend:

- **Protocol**: TLS 1.2+ (`no-tls-tickets`)
- **Hybrid Post-Quantum Key Exchange (TLS 1.3)**: `X25519MLKEM768` and `SecP256r1MLKEM768`, with classical fallbacks `X25519`, `secp256r1`, and `secp384r1`
- **Cipher Suites**: Prioritizes 256-bit / ChaCha20 suites (`TLS_AES_256_GCM_SHA384`, `TLS_CHACHA20_POLY1305_SHA256`, `TLS_AES_128_GCM_SHA256`; TLS 1.2 prioritizes `ECDHE-*-AES256-GCM-SHA384` and `ECDHE-*-CHACHA20-POLY1305`)

## Client Address (PROXY Protocol)

The gateway relays TCP, so haproxy sees each connection come from the gateway, and the backend sees it come from haproxy. To give the backend the client's address instead (requires dstack-gateway 0.5.9 or later):

1. Have the gateway send it: in the app compose, set `"port_policy": {"ports": [{"port": <PORT>, "pp": true}]}`, with `PORT` as configured for this container (on Phala Cloud, the port policy's "Proxy protocol (pp)" switch). Guest OS 0.5.9+ reports the policy when the CVM registers with the gateway; older images need `public_tcbinfo` on so the gateway can read it from the TCB info.
2. Set `ACCEPT_PROXY_PROTOCOL=true`, so haproxy reads that header. Change both in the same deployment: a header haproxy does not expect, or one it expects and does not get, fails every connection. This includes anything that reaches `PORT` without the gateway, such as a host port mapping or another container in the CVM.
3. Set `SEND_PROXY_PROTOCOL=true`, and have the backend accept PROXY protocol v2 from haproxy only, for example Caddy's `proxy_protocol` listener wrapper or nginx's `listen ... proxy_protocol` with `set_real_ip_from`. With `ROUTING_MAP`, this applies to every backend.

In `tls-alpn-01` mode the address also survives the hop to the TLS frontend on loopback, which already uses the PROXY protocol internally. The ACME responder never sees the header.

If the gateway itself sits behind an L4 load balancer, the gateway operator must enable `inbound_pp_enabled` on it (and PROXY protocol on the load balancer), or the address passed on is the load balancer's.

## Evidence & Attestation

Evidence files are served at `https://your-domain.com/evidences/` by default (via payload inspection in HAProxy's TCP mode). They can also be accessed by the backend application through the shared `/evidences` volume.

To disable the built-in evidence endpoint and serve evidence files only through your backend, set `EVIDENCE_SERVER=false`.

The endpoint matches the first bytes of an HTTP/1.x request, so:

- With `ALPN` including `h2`, clients that negotiate HTTP/2 (curl's default) send their evidence requests to the backend instead. Use `curl --http1.1`, or serve `/evidences` from the backend too.
- haproxy waits up to 5 seconds for a request that could start with `GET` or `HEAD`. A backend whose server speaks first (SMTP, MySQL, ...), or whose client's first message starts with `G` or `H` and is shorter than 16 bytes, sees that delay on every connection. Set `EVIDENCE_SERVER=false` for such backends.

### Evidence Files

| File | Description |
|------|-------------|
| `acme-account.json` | ACME account used to request certificates |
| `cert-{domain}.pem` | Let's Encrypt certificate for each domain |
| `sha256sum.txt` | SHA-256 checksums of all evidence files |
| `quote.json` | TDX quote with `sha256sum.txt` digest in `report_data` (TDX only) |
| `attestation.json` | dstack attestation (`/v1/Attest`) with the same `report_data`, on dstack 0.6+ on every platform |

### Verification Chain

The attestation's 64-byte `report_data` is the SHA-256 of `sha256sum.txt` followed by 32 zero bytes, and `sha256sum.txt` lists `acme-account.json` and every `cert-<domain>.pem`. That is all it covers: no nonce, no timestamp, no TLS key, nothing about the connection. Anyone can fetch these files and relay them, so an attestation that matches the files only proves that *some* CVM published them. All of the following are needed:

1. **The attestation is genuine.** POST `attestation.json` (or `quote.json`) to [dstack-verifier](https://github.com/Dstack-TEE/dstack/tree/HEAD/dstack/verifier)'s `/verify`, or check a `quote.json` quote against Intel collateral with `dcap-qvl`. The verifier's `is_valid` must be `true`; take `report_data` from its `details.report_data`, not from the `report_data` field in `quote.json`, which the agent echoes back.
2. **It is your app.** The verifier replays the event log into `details.app_info`; check that `app_id` and `compose_hash` there are the app you expect, and `os_image_hash` a known dstack OS image. A genuine attestation from someone else's CVM proves nothing about yours.
3. **The files are the attested ones.** `sha256(sha256sum.txt)` is the first 32 bytes of `report_data`, and `sha256sum -c sha256sum.txt` passes.
4. **The connection uses the attested certificate.** The leaf certificate served on your TLS connection is the first certificate in `cert-<domain>.pem` (compare fingerprints, or the SPKI hash to tolerate renewals with `DETERMINISTIC_TLS_KEY=true`). Otherwise a man in the middle can serve its own certificate and relay the real `/evidences`.
5. **No one else can get a certificate.** The CAA records the container publishes for the domain (at the base name for a wildcard) pin `accounturi` to the account URI in `acme-account.json` — `.uri` for certbot, `.registration.uri` or `.registration.accountURL` for lego — and no other `issue`/`issuewild` record at that name allows another CA or account. The account key never leaves the CVM, so while these records are in place only the CVM can obtain a certificate for the domain, and step 4 holds for every client, not just the one that checked. A CAA lookup only shows the current state: whoever controls the DNS zone can remove the pin, get a certificate and put it back. Monitor Certificate Transparency logs (e.g. crt.sh) for certificates of the domain that are not in the evidence.
   Without the pin (`SET_CAA=false`, or `tls-alpn-01` without the printed CAA record) anyone who can pass ACME validation for the domain — whoever controls its DNS or the route to it — can get a valid certificate, and the evidence cannot rule that out.
