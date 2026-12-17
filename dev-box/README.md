# dstack Dev Box

dstack v0.6 no longer ships a dev OS image with SSH and debugging tools. Add this one container to your compose file to get them back: root SSH into the CVM, a full Debian toolset, the host filesystem, the host Docker daemon, and a shell in the host OS itself.

> [!WARNING]
> This gives anyone with a valid certificate and its private key full root on the CVM: every container, the decrypted disk, and every secret in memory. It breaks the confidentiality guarantee your users rely on. The dev box is part of the attested `app-compose`, so verifiers can see it's there. Use it for development and debugging only.

## Usage

This is a certificate-only major version. `SSH_USER_CA_KEYS` must be set to one or more Ed25519 SSH CA public keys, one per line. Put the key(s) literally in the compose file so they are covered by the measured app-compose; do not use environment substitution or encrypted env. The placeholder below is intentionally invalid and startup rejects it; replace it before deployment.

```yaml
services:
  dev-box:
    image: ghcr.io/dstack-tee/dstack-dev-box:sha-3dfef0b@sha256:2d181a490847be88f21fd83f7d6eea50236a3b2e572a00244ab5fa9a63da5d67
    restart: unless-stopped
    privileged: true
    pid: host
    network_mode: host
    uts: host
    environment:
      - SSH_USER_CA_KEYS=ssh-ed25519 AAAA... my-platform-ca
    volumes:
      - /:/host:rslave
      - /var/run/docker.sock:/var/run/docker.sock
      - /var/run/dstack.sock:/var/run/dstack.sock
      - /dev/pts:/dev/pts
      - ssh-host-keys:/etc/ssh/host-keys
      - home:/root

  your-app:
    image: ...

volumes:
  ssh-host-keys:
  home:
```

## Certificate policy

The dev box reads the app and instance IDs in one `/Info` response from the guest agent. IDs are 40 lowercase hexadecimal characters without a `0x` prefix. Startup requires a valid `app_id`. If `instance_id` is absent or an empty string (for example, with `no_instance_id`), startup logs `no instance ID; accepting app-scoped certificates only`. Any other invalid value stops startup.

`sshd` accepts only current OpenSSH user certificates signed by a configured CA. The certificate must list either the app ID or, when available, this CVM's instance ID. Prefer the instance ID to limit access to one CVM. An app-ID certificate works across all instances of that app that trust the signing CA.

The dev box does not consult raw public-key files or external key configuration. Password and keyboard-interactive authentication are disabled. The OpenSSH 10.6 default key exchange prefers `mlkem768x25519-sha256`. To migrate, replace the previous raw-key environment entry with the CA, mount the guest socket, and obtain a certificate before switching images. Rotating the CA changes the compose hash; list both keys during the overlap.

## Issue a certificate

The CA holder decides who gets in. Keep the private key `ca_key` off the CVM. To issue a short-lived certificate for a user's public key, set `INSTANCE_ID` to the target CVM's instance ID:

```bash
ssh-keygen -s ca_key -I alice -n "$INSTANCE_ID" -V +1h ~/.ssh/id_ed25519.pub
```

To intentionally allow the user across all instances of one app, set `APP_ID` and use it instead:

```bash
ssh-keygen -s ca_key -I alice -n "$APP_ID" -V +1h ~/.ssh/id_ed25519.pub
```

Both principals are lowercase hex without `0x`. This writes `~/.ssh/id_ed25519-cert.pub`, which `ssh` presents automatically alongside the key. A certificate stays valid until it expires; keep validity short. An SSH session already open is not closed when its certificate expires.

## Gateway setup

This version requires a dstack gateway that sends the PROXY protocol on TCP port 22. Set this in the measured **app-compose.json**, not in the service's Docker Compose YAML. Merge the port entry with any existing policy; preserve other ports and `restrict_mode`.

```json
{
  "port_policy": {
    "ports": [{ "port": 22, "pp": true }]
  }
}
```

The gateway opens a new TCP connection to the CVM. Without client address forwarding, OpenSSH's default `PerSourcePenalties` would group all users of that gateway together. On port 22, go-mmproxy accepts PROXY v1 or v2 from the gateway and passes the original client address to the loopback-only SSH server. OpenSSH can then apply the default penalties separately. The address is supplied by the gateway, not cryptographically bound to the certificate. A gateway or upstream load balancer that misreports addresses can still affect logging and rate limits. Certificates remain mandatory.

The dev box reads gateway peer IPv4 `/32` addresses from live `dstack-wgN` WireGuard interfaces on startup. It refuses to start without trusted peers. Restart the container after the gateway peer list changes. Plain SSH to port 22 without a PROXY header is not supported, nor is a direct connection from outside the gateway tunnel.

## Connect

Reach the service through the dstack gateway by adding this to `~/.ssh/config`:

```
Host my-app
    User root
    ProxyCommand openssl s_client -quiet -connect <id>-22.<gateway-domain>:443 -servername <id>-22.<gateway-domain> -verify_hostname <id>-22.<gateway-domain> -verify_return_error
```

Use the target instance ID for `<id>` when connecting to one specific CVM. To reach a dev box that has no instance ID, route with the app ID instead: replace every `<id>` with the literal app ID, and issue a certificate with the app ID as its principal (as shown above). App-ID routing can select a sibling instance, so an instance-scoped certificate may be rejected there. Replace `<gateway-domain>` with the gateway base domain of the node the CVM runs on, for example `dstack-pha-prod15.phala.network`. Change `443` if your gateway uses a different port.

> [!NOTE]
> On macOS the system `openssl` is LibreSSL, which can time out with this `ProxyCommand`. Install OpenSSL with `brew install openssl` and make sure it's first on your `PATH`.

### Troubleshooting

From a local console or an existing dev-box session, use `host-shell ss -ltn` to check the gateway listener on port 22 and the SSH backend on `127.0.0.1:2222`. From the host network namespace the loopback backend accepts ordinary SSH with a valid certificate; it is not a public port. Check the container log for the certificate ID and the client address. If a connection closes before the SSH banner, check the port policy and WireGuard peer list first.

The container shares the guest network namespace. It reserves policy rule priority and table 10222 for TCP replies from `127.0.0.1:2222` on loopback, and filters port 22 at INPUT. Inspect with `host-shell ip -4 rule show`, `host-shell ip -4 route show table 10222` and `host-shell iptables -S INPUT`. It does not change the main routing table.

**IPv6 client addresses are not supported; Phala Cloud ingress is IPv4-only.** An IPv6 source in the PROXY header is rejected before an SSH banner, not forwarded to another service. Startup logs `ssh gateway: IPv6 client addresses unsupported; rejecting IPv6 PROXY sources via [ff02::1]:0`. A rejected connection logs `failed to establish upstream connection` with `targetAddr` set to `[ff02::1]:0` (an invalid TCP destination).

## What you get

You land in the dev box: a Debian trixie container, the same base as the dstack 0.6 guest OS, that shares the host's PID, network, and UTS namespaces.

| Need | How |
|------|-----|
| Host processes, network, hostname | Visible directly: `ps`, `htop`, `ip`, `ss`, `tcpdump`, `strace -p` |
| Host files | `/host`, for example `/host/dstack/app-compose.json` |
| Containers | `docker` and `docker compose` talk to the host daemon |
| systemd, journald, anything else on the host | `host-shell` opens a shell in the host OS; `host-shell CMD` runs one command there, for example `host-shell journalctl -u docker` |
| File transfer | `scp`, `sftp`, and `rsync`, for example `rsync my-app:/host/tmp/dump ./` |
| Port forwarding | `ssh -N -L 8080:127.0.0.1:8080 my-app` reaches any port on the CVM |

Also installed: `vim`, `tmux`, `git`, `curl`, `jq`, `dig`, `gdb`, `lsof`, and `python3`. Run `apt-get install` for anything else. Installed packages last until the container is recreated. `/root` is a volume, so dotfiles and history persist across restarts and updates, as does the SSH host key.

## How it works

The host rootfs is a read-only, dm-verity-protected image, so tools can't be installed on the host itself. The dev box brings its own userland and borrows the host's namespaces instead, the same design as Bottlerocket's admin container and `kubectl debug node`.

| Setting | Why |
|---------|-----|
| `privileged: true` | Full device access and capabilities for `tcpdump`, `strace`, `gdb`, and the `setns()` calls in `host-shell`. |
| `pid: host`, `network_mode: host`, `uts: host` | The box sees the host's processes, network stack, and hostname. |
| `/:/host:rslave` | The host filesystem, including mounts made after the box starts. |
| `/var/run/docker.sock` | `docker` drives the host daemon. |
| `/var/run/dstack.sock` | Guest-agent socket for the app and instance IDs. |
| `/dev/pts:/dev/pts` | PTYs come from the host's devpts instance, so a terminal still works after `host-shell` switches to the host mount namespace. |

[`host-shell`](./host-shell) runs `nsenter --target 1 --all --root`, joining every namespace of host PID 1 and its root directory. Its shell is the host's own `/bin/bash`, with no dev box tools.

## Build and pin the image

[`build-dev-box.yml`](../.github/workflows/build-dev-box.yml) builds the image twice on separate runners and publishes only if both OCI manifest digests match. The build uses BuildKit `v0.35.2` (pinned by index digest), a pinned base image, one Debian snapshot, and exact package versions for OpenSSH and go-mmproxy.

To rebuild and compare the digest, run from the repository root with Docker Buildx and Skopeo installed:

```bash
docker buildx create --name dev-box-builder --driver docker-container \
  --driver-opt image=moby/buildkit:v0.35.2@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c --use
docker buildx build --platform linux/amd64 --build-arg SOURCE_DATE_EPOCH=0 \
  --provenance=false --sbom=false --no-cache \
  --output type=oci,dest=dev-box-image.tar,rewrite-timestamp=true dev-box
skopeo inspect --raw oci-archive:dev-box-image.tar | skopeo manifest-digest /dev/stdin
```

After the branch build has published, obtain the published image digest from its verified OCI digest in the workflow log. Update the image reference in both [`docker-compose.yaml`](./docker-compose.yaml) and this README to `ghcr.io/dstack-tee/dstack-dev-box:sha-<commit>@sha256:<published-digest>`. Do not guess or copy a locally invented digest: the reference must use the digest of the published image. For a quick, non-attested test, [ttl.sh](https://ttl.sh) holds anonymous images for up to 24 hours:

```bash
docker buildx build --platform linux/amd64 -t ttl.sh/my-dev-box:24h --push dev-box
```
