#!/usr/bin/env bash
# CI only: an isolated Docker network, a real WireGuard tunnel, and a fixture
# HAProxy that derives both PROXY versions from actual client connections.
# No published ports, host networking, host mounts or external credentials.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true ]]
network=$(docker network create --internal dev-box-ssh-"$GITHUB_RUN_ID"-"$GITHUB_RUN_ATTEMPT")
work=$(mktemp -d)
cleanup() {
  set +e
  if [[ -n ${guest:-} ]]; then docker exec "$guest" cat /tmp/sshd.log; fi
  if [[ -n ${proxy:-} ]]; then docker logs "$proxy"; docker rm -f "$proxy"; fi
  if [[ -n ${gateway:-} ]]; then docker rm -f "$gateway"; fi
  if [[ -n ${guest:-} ]]; then docker rm -f "$guest"; fi
  docker network rm "$network"
  rm -rf "$work"
}
trap cleanup EXIT
node() {
  docker run -dit --network "$network" --cap-add NET_ADMIN \
    --sysctl net.ipv6.conf.all.disable_ipv6=0 --sysctl net.ipv6.conf.lo.disable_ipv6=0 \
    --entrypoint /bin/bash check
}
guest=$(node)
gateway=$(node)
box() { docker exec -i "$guest" "$@"; }
gw() { docker exec -i "$gateway" "$@"; }

# Model a previous container killed before cleanup and a restart before the
# CA is configured. Even this failed start must reconcile state.
box bash -ec '
  mkdir -p /etc/ssh/host-keys /host/run
  ip -4 route add local default dev lo table 10222 proto 242
  ip -4 rule add priority 10222 protocol 242 iif lo from 127.0.0.1/32 ipproto tcp sport 2222 lookup 10222
  iptables -I INPUT -p tcp --dport 22 ! -i dstack-wg+ -m comment --comment dstack-ssh-ppv2 -j DROP
  iptables -I INPUT -p tcp --dport 22 -i lo -m comment --comment dstack-ssh-ppv2 -j ACCEPT
  if SSH_PROXY_PROTOCOL=true /usr/local/bin/entrypoint 2>/tmp/no-ca.log; then exit 1; fi
  grep -F "SSH_USER_CA_KEYS must contain" /tmp/no-ca.log
  if ip -4 rule show | grep "^10222:"; then exit 1; fi
  if ip -4 route show table all | grep "table 10222"; then exit 1; fi
  if iptables -S INPUT | grep dstack-ssh-ppv2; then exit 1; fi'

# Keep private tunnel keys inside their own network fixtures.
for node in box gw; do
  "$node" bash -ec '
    ip link add dstack-wg0 type wireguard
    wg genkey | wg set dstack-wg0 private-key /dev/stdin listen-port 51820
    ip link set dstack-wg0 up'
done
box ip addr add 10.88.0.2/32 dev dstack-wg0
gw ip addr add 10.88.0.1/32 dev dstack-wg0
box wg set dstack-wg0 peer "$(gw wg show dstack-wg0 public-key)" allowed-ips 10.88.0.1/32
gw wg set dstack-wg0 peer "$(box wg show dstack-wg0 public-key)" allowed-ips 10.88.0.2/32 \
  endpoint "$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$guest"):51820"
box ip route add 10.88.0.1/32 dev dstack-wg0
gw ip route add 10.88.0.2/32 dev dstack-wg0
gw ping -c 1 -W 5 10.88.0.2
for addr in 1 11 12; do gw ip addr add "192.0.2.$addr/32" dev lo; done
# Model an ordinary non-local client route. Only sshd's loopback replies
# may be redirected to the transparent socket.
box ip route add 192.0.2.0/24 dev eth0
box ip -4 route show table main >"$work/before"
# A separate workload shares the guest network namespace, just as it would
# on a CVM. Serve only a disposable marker, not the container filesystem.
box mkdir /tmp/application
box bash -c 'echo healthy > /tmp/application/health'
docker exec -d "$guest" python3 -m http.server 8080 --directory /tmp/application
check_app() {
  gw curl -fsS --retry 3 --retry-connrefused --max-time 4 http://10.88.0.2:8080/health | grep -Fx healthy
}
check_app

cat >"$work/haproxy.cfg" <<'CFG'
defaults
    mode tcp
    timeout connect 5s
    timeout client 15s
    timeout server 15s
listen version-one
    bind 192.0.2.1:3121
    server guest 10.88.0.2:22 send-proxy
listen version-two
    bind 192.0.2.1:3122
    bind [::1]:3126
    server guest 10.88.0.2:22 send-proxy-v2
CFG
proxy=$(docker create --network "container:$gateway" \
  haproxy@sha256:b9d0f5dda14e99796add7b0b0a25eefc0ae1e85e96fa98e8bc30eed33395fa19)
docker cp "$work/haproxy.cfg" "$proxy:/usr/local/etc/haproxy/haproxy.cfg"
docker start "$proxy"

app=0123456789abcdef0123456789abcdef01234567
# shellcheck disable=SC2016  # $1 is expanded in the gateway.
gw bash -ec '
  cd /tmp
  ssh-keygen -q -t ed25519 -N "" -f ca
  ssh-keygen -q -t ed25519 -N "" -f client
  ssh-keygen -q -s ca -I via-gateway -n "$1" -V -1m:+1h client.pub
  mv client-cert.pub valid.pub' _ "$app"
ca=$(gw cat /tmp/ca.pub)
box install -d -m 700 /etc/ssh/host-keys
box tee /tmp/guest.py >/dev/null <<'PY'
import json, socketserver, sys
from http.server import BaseHTTPRequestHandler

class Guest(BaseHTTPRequestHandler):
    def address_string(self):
        return 'test'

    def do_GET(self):
        assert self.path == '/Info'
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({'app_id': sys.argv[1]}).encode())

with socketserver.UnixStreamServer('/var/run/dstack.sock', Guest) as server:
    server.serve_forever()
PY
docker exec -d "$guest" python3 /tmp/guest.py "$app"
start_box() {
  docker exec -d -e "SSH_USER_CA_KEYS=$ca" -e SSH_PROXY_PROTOCOL=true "$guest" bash -ec '
    echo $$ >/tmp/dev-box.pid
    exec /usr/local/bin/entrypoint >>/tmp/sshd.log 2>&1'
  # Wait for sshd readiness without spending authentication attempts.
  docker exec "$guest" bash -ec '
    coproc LOG { exec tail -n +1 -F /tmp/sshd.log 2>/dev/null; }
    reader=$LOG_PID
    trap "kill $reader 2>/dev/null || :" EXIT
    timeout 25 grep -m1 "Server listening on 127.0.0.1" <&"${LOG[0]}"'
}
login() {
  gw ssh -F /dev/null -b "192.0.2.$1" -p "$2" -i /tmp/client -o "CertificateFile=$3" \
    -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=4 \
    -o StrictHostKeyChecking=accept-new root@192.0.2.1 true </dev/null
}
start_box
# An unframed SSH connection from the authorized gateway peer itself must
# not reach the backend. Require a connected transport but no SSH banner.
if gw ssh -v -F /dev/null -o BatchMode=yes -o ConnectTimeout=4 -o StrictHostKeyChecking=accept-new \
    -i /tmp/client -o CertificateFile=/tmp/valid.pub root@10.88.0.2 true </dev/null 2>"$work/plain"; then exit 1; fi
grep -F 'Connection established' "$work/plain"
if grep -F 'Remote protocol version' "$work/plain"; then exit 1; fi
box grep -F '"error":"PROXY header missing"' /tmp/sshd.log | grep -F '"dropConnection":true'
# The outer gateway transport is IPv4 even for an IPv6 client. Require
# prompt rejection by the proxy, not a timeout or an unrelated service.
if gw timeout 4 ssh -6 -v -p 3126 -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
    -i /tmp/client -o CertificateFile=/tmp/valid.pub root@::1 true </dev/null 2>"$work/v6"; then
  exit 1
else
  [[ $? == 255 ]]
fi
grep -F 'Connection established' "$work/v6"
if grep -F 'Remote protocol version' "$work/v6"; then exit 1; fi
box grep -Fx 'ssh gateway: IPv6 client addresses unsupported; rejecting IPv6 PROXY sources via [ff02::1]:0' /tmp/sshd.log
box grep -F '"msg":"failed to establish upstream connection"' /tmp/sshd.log | grep -F '"targetAddr":"[ff02::1]:0"'
login 11 3121 /tmp/valid.pub
box grep -F 'Accepted publickey for root from 192.0.2.11 ' /tmp/sshd.log
login 12 3122 /tmp/valid.pub
box grep -F 'Accepted publickey for root from 192.0.2.12 ' /tmp/sshd.log
box ip -4 route show table main | diff -u "$work/before" -
box ip route get 192.0.2.11 | grep -F 'dev eth0'
check_app

# Four intentional raw-key denials trigger the OpenSSH default penalty.
# Check the actual server log rather than counting transport errors as denials.
for _ in 1 2 3 4; do
  if login 11 3122 none 2>"$work/denial"; then exit 1; fi
  grep -F 'Permission denied (publickey)' "$work/denial"
done
if login 11 3122 /tmp/valid.pub; then exit 1; fi
box grep -E 'drop connection .*192[.]0[.]2[.]11.*penalty' /tmp/sshd.log
login 12 3122 /tmp/valid.pub

# A second dev-box in the same network namespace must be refused by the host
# lock before it reconciles. The first one's rule, route and filter, and its
# logins, must be untouched.
if box env SSH_USER_CA_KEYS="$ca" SSH_PROXY_PROTOCOL=true /usr/local/bin/entrypoint 2>"$work/second"; then exit 1; fi
grep -F 'already runs SSH_PROXY_PROTOCOL mode' "$work/second"
box ip -4 rule show | grep '^10222:'
box ip -4 route show table 10222 | grep -F 'local default dev lo'
box iptables -S INPUT | grep dstack-ssh-ppv2
# Loopback is accepted ahead of the drop, which covers every other interface.
rules=$(box iptables -S INPUT | grep dstack-ssh-ppv2)
[ "$(printf '%s\n' "$rules" | sed -n 1p | grep -c -E -- ' -i lo .*-j ACCEPT$')" -eq 1 ] &&
  [ "$(printf '%s\n' "$rules" | sed -n 2p | grep -c -E -- '! -i dstack-wg\+ .*-j DROP$')" -eq 1 ] || {
  box iptables -S INPUT >&2; exit 1; }
login 12 3122 /tmp/valid.pub
box grep -F 'Accepted publickey for root from 192.0.2.12 ' /tmp/sshd.log
box ip -4 route show table main | diff -u "$work/before" -
box ip route get 192.0.2.11 | grep -F 'dev eth0'
check_app

# Four intentional raw-key denials trigger the OpenSSH default penalty.
# Check the actual server log rather than counting transport errors as denials.
for _ in 1 2 3 4; do
  if login 11 3122 none 2>"$work/denial"; then exit 1; fi
  grep -F 'Permission denied (publickey)' "$work/denial"
done
if login 11 3122 /tmp/valid.pub; then exit 1; fi
box grep -E 'drop connection .*192[.]0[.]2[.]11.*penalty' /tmp/sshd.log
login 12 3122 /tmp/valid.pub

# A second dev-box in the same network namespace must be refused by the host
# lock before it reconciles. The first one's rule, route and filter, and its
# logins, must be untouched.
if box env SSH_USER_CA_KEYS="$ca" SSH_PROXY_PROTOCOL=true /usr/local/bin/entrypoint 2>"$work/second"; then exit 1; fi
grep -F 'already runs SSH_PROXY_PROTOCOL mode' "$work/second"
box ip -4 rule show | grep '^10222:'
box ip -4 route show table 10222 | grep -F 'local default dev lo'
box iptables -S INPUT | grep dstack-ssh-ppv2
# Loopback is accepted ahead of the drop, which covers every other interface.
[ "$(box iptables -S INPUT | grep dstack-ssh-ppv2 | cut -d' ' -f6-)" = "$(printf '%s\n%s' \
  '-i lo -p tcp -m tcp --dport 22 -m comment --comment dstack-ssh-ppv2 -j ACCEPT' \
  '! -i dstack-wg+ -p tcp -m tcp --dport 22 -m comment --comment dstack-ssh-ppv2 -j DROP')" ] || {
  box iptables -S INPUT >&2; exit 1; }
login 12 3122 /tmp/valid.pub

# Stopping the supervisor removes every piece of network state.
pid=$(box cat /tmp/dev-box.pid)
box kill -TERM "$pid"
box timeout 10 tail --pid="$pid" -f /dev/null
if box ip -4 rule show | grep '^10222:'; then exit 1; fi
if box ip -4 route show table all | grep 'table 10222'; then exit 1; fi
if box iptables -S INPUT | grep dstack-ssh-ppv2; then exit 1; fi
box mv /tmp/sshd.log /tmp/first.log
# An unrelated routing policy must not be changed or adopted on restart.
box ip -4 rule add priority 10222 from 198.51.100.1/32 lookup main
if box env SSH_USER_CA_KEYS="$ca" SSH_PROXY_PROTOCOL=true /usr/local/bin/entrypoint 2>"$work/conflict"; then exit 1; fi
grep -F 'conflicting IPv4 policy rule' "$work/conflict"
box ip -4 rule show | grep -F 'from 198.51.100.1 lookup main'
box ip -4 rule del priority 10222 from 198.51.100.1/32 lookup main
check_app
start_box
check_app
login 12 3122 /tmp/valid.pub
box ip -4 route show table main | diff -u "$work/before" -
box cat /tmp/first.log
echo 'Gateway PROXY v1/v2 and per-client SSH penalty checks passed'
