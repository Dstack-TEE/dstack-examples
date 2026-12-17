#!/bin/bash
# Run only in the disposable CI image with networking disabled. Use the built
# entrypoint, sshd config and client. The guest agent and all keys are fixtures.
set -euo pipefail
[[ -f /.dockerenv && ${DEV_BOX_TEST:-} == isolated && ! -e /var/run/dstack.sock ]] || exit 1
work=$(mktemp -d)
cd "$work"
cleanup() {
  if [[ -n ${server_pid:-} ]]; then kill "$server_pid" 2>/dev/null || :; fi
  if [[ -n ${agent_pid:-} ]]; then kill "$agent_pid" 2>/dev/null || :; fi
  if [[ -f sshd.log ]]; then cat sshd.log; fi
}
trap cleanup EXIT
app=0123456789abcdef0123456789abcdef01234567
instance=abcdef0123456789abcdef0123456789abcdef01
sibling=abcdef0123456789abcdef0123456789abcdef02
for name in ca next-ca user unrelated injected; do
  ssh-keygen -q -t ed25519 -N '' -f "$name"
done

# The previous key sources and a persistent root volume must not grant access.
install -d -m 700 /root/.ssh /host/dstack /etc/ssh/host-keys
cp injected.pub /root/.ssh/authorized_keys
SSH_AUTHORIZED_KEYS=$(cat injected.pub)
export SSH_AUTHORIZED_KEYS
jq -n --arg key "$SSH_AUTHORIZED_KEYS" '{ssh_authorized_keys:$key}' >/host/dstack/user_config
if /usr/local/bin/entrypoint 2>missing.log; then exit 1; fi
grep -F 'SSH_USER_CA_KEYS' missing.log

case $1 in
  dual) guest_instance=$instance; valid_cert=current.pub ;;
  app-only) guest_instance=''; valid_cert='app-wide.pub' ;;
  *) exit 1 ;;
esac
python3 - "$app" "$guest_instance" <<'PY' &
import http.server, json, socketserver, sys

class Guest(http.server.BaseHTTPRequestHandler):
    def address_string(self):
        return 'fixture'

    def do_GET(self):
        assert self.path == '/Info'
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(dict(app_id=sys.argv[1], instance_id=sys.argv[2])).encode())

with socketserver.UnixStreamServer('/var/run/dstack.sock', Guest) as server:
    server.serve_forever()
PY
agent_pid=$!
SSH_USER_CA_KEYS=$(cat ca.pub next-ca.pub)
export SSH_USER_CA_KEYS
if /usr/local/bin/entrypoint 2>no-peer.log; then exit 1; fi
grep -F 'no active WireGuard interfaces' no-peer.log

# Supply a disposable WireGuard peer. These authorization tests connect to
# the loopback backend; test-gateway.sh separately tests the full tunnel.
ip link add dstack-wg0 type wireguard
wg set dstack-wg0 peer "$(wg genkey | wg pubkey)" allowed-ips 10.88.0.1/32
ip link set dstack-wg0 up
# Repeated negative cases share one loopback address. Disable rate penalties
# in this disposable test container only, not in the published configuration.
printf '\nPerSourcePenalties no\n' >> /etc/ssh/sshd_config
/usr/local/bin/entrypoint >sshd.log 2>&1 &
server_pid=$!

# Keep certs separate from identity files so raw-key tests never auto-load one.
issue() {
  local id=$1 signer=$2 principal=$3 validity=${4:--1m:+1h}
  ssh-keygen -q -s "$signer" -I "$id" -n "$principal" -V "$validity" user.pub
  mv user-cert.pub "$id.pub"
}
issue current ca "$instance"
issue app-wide next-ca "$app"
issue sibling ca "$sibling"
issue other-app ca 1123456789abcdef0123456789abcdef01234567
issue root ca root
issue expired ca "$instance" -2h:-1h
issue wrong-ca unrelated "$instance"
ssh-keygen -q -s injected -I self-signed -n "$instance" -V -1m:+1h injected.pub
mv injected-cert.pub self-signed.pub

connect() {
  local identity=$1 cert=${2:-none}
  ssh -F /dev/null -p 2222 -i "$identity" -o CertificateFile="$cert" -o IdentitiesOnly=yes \
    -o BatchMode=yes -o ConnectTimeout=3 -o ConnectionAttempts=8 \
    -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$work/known_hosts" \
    root@127.0.0.1 true </dev/null
}
reject() {
  # A connection error or PerSourcePenalties is not an authentication rejection.
  connect user "$valid_cert"
  if connect "$@" 2>denied.log; then echo "Unexpected acceptance: $*" >&2; exit 1; fi
  grep -F 'Permission denied (publickey)' denied.log
  echo "Rejected: $*"
}
connect user app-wide.pub
if [[ $1 == app-only ]]; then
  printf '%s\n' "$app" | cmp - /etc/ssh/auth_principals
  grep -Fx 'no instance ID; accepting app-scoped certificates only' sshd.log
  reject user current.pub
  echo 'App-only SSH checks passed'
  exit 0
fi
connect user current.pub
printf '%s\n%s\n' "$app" "$instance" | cmp - /etc/ssh/auth_principals
reject injected
reject user
reject injected self-signed.pub
for cert in sibling other-app root expired wrong-ca; do
  reject user "$cert.pub"
done
connect user current.pub
echo 'Certificate-only SSH checks passed'
