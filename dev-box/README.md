# dstack Dev Box

dstack v0.6 no longer ships a dev OS image with SSH and debugging tools. Add this one container to your compose file to get them back: root SSH into the CVM, a full Debian toolset, the host filesystem, the host Docker daemon, and a shell in the host OS itself.

> [!WARNING]
> This gives anyone holding an authorized key full root on the CVM: every container, the decrypted disk, and every secret in memory. It breaks the confidentiality guarantee your users rely on. The dev box is part of the attested `app-compose`, so verifiers can see it's there. Use it for development and debugging only.

## Usage

Add the `dev-box` service from [`docker-compose.yaml`](./docker-compose.yaml) next to your workload:

```yaml
services:
  dev-box:
    image: ghcr.io/dstack-tee/dstack-dev-box:sha-7725235@sha256:0dc661ea51fcbd70007d117b9e60883d9a96bac510a80683f5bdd6b7947b0291
    restart: unless-stopped
    privileged: true
    pid: host
    network_mode: host
    uts: host
    environment:
      - SSH_AUTHORIZED_KEYS=${SSH_AUTHORIZED_KEYS}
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

## SSH certificates

Both key channels below are supplied by the host side and are not authenticated: the encrypted environment protects `SSH_AUTHORIZED_KEYS` from being read, not from being replaced, and `user_config` is plain host input. Anyone who controls the host can put their own key in either.

Certificate mode closes that gap. Set `SSH_USER_CA_KEYS` to the public keys of the CAs allowed to issue access, one per line, and write them literally in the compose file:

```yaml
    environment:
      - SSH_USER_CA_KEYS=ssh-ed25519 AAAA... my-ca
```

The compose file is part of the measured `app-compose`, so the host cannot change the CA without changing the app's identity. Do not pass the CA through `${...}` substitution: that value comes from the environment, which is exactly what the host can replace.

In this mode `sshd` accepts only a certificate that is signed by one of these CAs, lists the app ID as a principal, and is within its validity period. `SSH_AUTHORIZED_KEYS`, `user_config`, and any `authorized_keys` file are ignored. The dev box reads the app ID from the guest agent, so mount `/var/run/dstack.sock` as in the example.

The CA holder decides who gets in. On Phala Cloud the CA can be the platform's, which then issues certificates to workspace members; set your own CA to take the platform out of that decision. Issue a short-lived certificate for a user key with:

```bash
ssh-keygen -s ca_key -I alice -n <app-id> -V +1h ~/.ssh/id_ed25519.pub
```

This writes `~/.ssh/id_ed25519-cert.pub`, which `ssh` presents automatically alongside the key. Adding and removing users needs no change to the CVM. A certificate stays valid until it expires, so keep the validity short; an SSH session already open is not closed when its certificate expires.

## SSH keys

Without `SSH_USER_CA_KEYS`, two channels feed `/root/.ssh/authorized_keys`. They are merged and de-duplicated when the container starts, so a key in either channel gets you in, a key in both is listed once, and a key the platform manages never displaces the one you deployed with.

| Channel | Source | Use it for |
|---------|--------|------------|
| `SSH_AUTHORIZED_KEYS` | Environment variable in the compose file | A key you paste at deploy time |
| `user_config` | The `ssh_authorized_keys` field of the `user_config` Phala Cloud pushes into the guest; the host root is mounted at `/host`, so it reads `/host/dstack/user_config` | Workspace keys the platform keeps in sync |

Both channels grant root. Setting `SSH_AUTHORIZED_KEYS` and changing this app's workspace SSH keys both hand over the CVM, and the dev box trusts every key the platform delivers through `user_config`; use certificate mode to take both channels out of the trust path. Which workspace members and roles may change an app's SSH keys is decided by Phala Cloud's key management, not by this example.

Deploy with your public key or keys in `SSH_AUTHORIZED_KEYS`, in `authorized_keys` format with one key per line:

```bash
phala deploy -n my-app -c docker-compose.yaml \
  --image dstack-0.6.1 \
  -e SSH_AUTHORIZED_KEYS="$(cat ~/.ssh/id_ed25519.pub)"
```

On a plain dstack deployment, set `SSH_AUTHORIZED_KEYS` as an encrypted environment variable. If your keys live in the Phala Cloud workspace instead, drop the `environment:` entry from the service: the dev box still picks them up from `user_config`.

`user_config` is optional and read defensively: a missing file, invalid JSON, a missing field, or an empty value all mean "this channel has no keys". The container exits with an error only when both channels turn up empty.

Keys added to your Phala Cloud workspace reach the guest's `user_config` only at CVM boot, so a workspace key change works on the next start of the VM, not immediately.

## Connect

`sshd` listens on port `22`, the same as the 0.5.x dev image. Reach it through the dstack-gateway by adding this to `~/.ssh/config`:

```
Host my-app
    User root
    ProxyCommand openssl s_client -quiet -connect <app-id>-22.<gateway-domain>:443 -servername <app-id>-22.<gateway-domain> -verify_hostname <app-id>-22.<gateway-domain> -verify_return_error
```

Replace `<app-id>` with your app ID and `<gateway-domain>` with the gateway base domain of the node the CVM runs on, for example `dstack-pha-prod15.phala.network`. Change `443` if your gateway uses a different port.

> [!NOTE]
> On macOS the system `openssl` is LibreSSL, which can time out with this `ProxyCommand`. Install OpenSSL with `brew install openssl` and make sure it's first on your `PATH`.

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
| `/dev/pts:/dev/pts` | PTYs come from the host's devpts instance, so a terminal still works after `host-shell` switches to the host mount namespace. |

[`host-shell`](./host-shell) runs `nsenter --target 1 --all --root`, joining every namespace of host PID 1 and its root directory. Its shell is the host's own `/bin/bash`, with no dev box tools.

## Build and pin the image

The image is built from this directory by [`build-dev-box.yml`](../.github/workflows/build-dev-box.yml). It uses the immutable base `debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0`, one Debian snapshot (`20261205T000000Z`) for trixie, updates, security, and backports, and exact OpenSSH `1:10.6p2-1~bpo13+1` package versions.

To reproduce locally on a machine with Docker Buildx and Skopeo installed, run from the repository root:

```bash
set -euo pipefail
docker buildx build --platform linux/amd64 --build-arg SOURCE_DATE_EPOCH=0 \
  --provenance=false --sbom=false --no-cache \
  --output type=oci,dest=dev-box-image.tar,rewrite-timestamp=true dev-box
skopeo inspect --raw oci-archive:dev-box-image.tar \
  | skopeo manifest-digest /dev/stdin
```

The workflow uses a two-runner build matrix and compares the OCI manifest digests before publishing. Pull requests build and test without registry writes. `workflow_dispatch` publishes a `sha-<commit>` tag for the selected branch (for approval before merge); a build on `main` also moves `latest`. Only digest files are uploaded from the two builds; the first runner's OCI archive is uploaded only for publishable events. The publish job verifies the registry manifest digest against the independently checked build digest. No dynamic revision labels, provenance, SBOM, or source-control metadata are injected into the image, so changes to this README or the compose example do not change the build output. Package logs and caches and any build-time SSH host keys are removed; host keys are generated randomly at first container start and persisted in the `ssh-host-keys` volume, outside the reproducible image. The output exporter rewrites image timestamps from `SOURCE_DATE_EPOCH`; the Dockerfile does not persist that variable in the runtime image.

After the branch build has published, obtain the published image digest from its verified OCI digest in the workflow log. Update the image reference in both [`docker-compose.yaml`](./docker-compose.yaml) and this README to `ghcr.io/dstack-tee/dstack-dev-box:sha-<commit>@sha256:<published-digest>`. Do not guess or copy a locally invented digest: the reference must use the digest of the published image. For a quick, non-attested test, [ttl.sh](https://ttl.sh) holds anonymous images for up to 24 hours:

```bash
docker buildx build --platform linux/amd64 -t ttl.sh/my-dev-box:24h --push dev-box
```
