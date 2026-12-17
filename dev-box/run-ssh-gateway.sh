#!/bin/bash
# Runtime for PROXY protocol SSH. The build pins go-mmproxy 2.2.1-2+b3;
# dstack gateway peer addresses are derived from live WireGuard AllowedIPs.
set -Eeuo pipefail

readonly listen='0.0.0.0:22'
readonly sshd_target='127.0.0.1:2222'
readonly sshd_port=2222
readonly rule_priority=10222
readonly route_table=10222
readonly owner_proto=242
readonly run_dir=/run/ssh-gateway
readonly allow_file=$run_dir/gateway-peers.txt
readonly bin=/usr/bin/go-mmproxy

[[ $# == 2 ]] || { echo 'usage: run-ssh-gateway.sh CA_FILE PRINCIPALS_FILE' >&2; exit 2; }
ca_file=$1
principals_file=$2
fail() { echo "ssh gateway: $*" >&2; exit 1; }
for cmd in ip wg jq flock iptables; do command -v "$cmd" >/dev/null || fail "$cmd is required"; done
[[ -x $bin ]] || fail "missing pinned go-mmproxy at $bin"
mkdir -p "$run_dir"
exec 9>/etc/ssh/host-keys/.gateway.lock
flock -n 9 || fail 'another SSH gateway supervisor holds the runtime lock'

# Parse peer addresses from active dstack WireGuard state. Only exact IPv4 /32
# peer AllowedIPs are trusted; no private CIDR or environment override.
: > "$allow_file"
interfaces=$(wg show interfaces)
[[ -n $interfaces ]] || fail 'no active WireGuard interfaces; gateway peers are not trusted'
for iface in $interfaces; do
  [[ $iface =~ ^dstack-wg[0-9]+$ ]] || continue
  wg show "$iface" allowed-ips | awk '
    NF != 2 || $2 !~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+\/32$/ { exit 12 }
    { print $2 }
  ' >> "$allow_file" || fail "invalid/non-host gateway AllowedIPs on $iface"
done
[[ -s $allow_file ]] || fail 'no dstack gateway peer IPv4 /32 AllowedIPs found'
sort -u "$allow_file" -o "$allow_file"
chmod 600 "$allow_file"

mmproxy_pid=''
sshd_pid=''
cleaning=0
owned_firewall=0
# shellcheck disable=SC2329  # Invoked by the EXIT trap.
cleanup() {
  if (( cleaning )); then return 0; fi
  cleaning=1
  trap - EXIT HUP INT TERM
  [[ -z $sshd_pid ]] || { kill "$sshd_pid" 2>/dev/null || true; wait "$sshd_pid" 2>/dev/null || true; }
  [[ -z $mmproxy_pid ]] || { kill "$mmproxy_pid" 2>/dev/null || true; wait "$mmproxy_pid" 2>/dev/null || true; }
  ip -4 rule del priority "$rule_priority" protocol "$owner_proto" iif lo from 127.0.0.1/32 ipproto tcp sport "$sshd_port" lookup "$route_table" 2>/dev/null || true
  ip -4 route del local default dev lo table "$route_table" proto "$owner_proto" 2>/dev/null || true
  if (( owned_firewall )); then
    iptables -D INPUT -p tcp --dport 22 '!' -i 'dstack-wg+' -m comment --comment dstack-ssh-ppv2 -j DROP 2>/dev/null || true
  fi
  rm -f "$allow_file"
}
# Supervision and cleanup are installed before routing/firewall mutations.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
trap cleanup EXIT

# Recover only our exact stale state after SIGKILL, then refuse any foreign
# rule at the reserved priority or route in the private table.
ip -4 rule del priority "$rule_priority" protocol "$owner_proto" iif lo from 127.0.0.1/32 ipproto tcp sport "$sshd_port" lookup "$route_table" 2>/dev/null || true
ip -4 route del local default dev lo table "$route_table" proto "$owner_proto" 2>/dev/null || true
rules=$(ip -4 -j rule show)
jq -e --argjson p "$rule_priority" --arg t "$route_table" \
  'all(.[]; .priority != $p and (.table | tostring) != $t)' <<<"$rules" >/dev/null ||
  fail "conflicting IPv4 policy rule for priority or table $rule_priority"
ip -4 -N -j route show table all | jq -e --arg t "$route_table" \
  'all(.[]; (.table | tostring) != $t)' >/dev/null || fail "conflicting routes in IPv4 policy table $route_table"
ip -4 route add local default dev lo table "$route_table" proto "$owner_proto"
ip -4 rule add priority "$rule_priority" protocol "$owner_proto" iif lo from 127.0.0.1/32 ipproto tcp sport "$sshd_port" lookup "$route_table"

# The packaged proxy has no "disable IPv6" flag. TCP cannot connect to a
# multicast destination, and port zero cannot select a local service. Reject
# IPv6 immediately rather than using the proxy's default [::1]:443 backend.
readonly reject_v6='[ff02::1]:0'
echo "ssh gateway: IPv6 client addresses unsupported; rejecting IPv6 PROXY sources via $reject_v6" >&2

# Reject plain/non-WireGuard TCP SSH before it can reach go-mmproxy. The unique
# comment lets stale cleanup touch only this helper's exact firewall rule.
while iptables -C INPUT -p tcp --dport 22 '!' -i 'dstack-wg+' -m comment --comment dstack-ssh-ppv2 -j DROP 2>/dev/null; do
  iptables -D INPUT -p tcp --dport 22 '!' -i 'dstack-wg+' -m comment --comment dstack-ssh-ppv2 -j DROP
done
iptables -I INPUT 1 -p tcp --dport 22 '!' -i 'dstack-wg+' -m comment --comment dstack-ssh-ppv2 -j DROP
owned_firewall=1

"$bin" -l "$listen" -4 "$sshd_target" -6 "$reject_v6" -p tcp -v 1 -allowed-subnets "$allow_file" &
mmproxy_pid=$!
/usr/sbin/sshd -D -e \
  -o TrustedUserCAKeys="$ca_file" \
  -o AuthorizedPrincipalsFile="$principals_file" \
  -o AuthorizedKeysFile=none &
sshd_pid=$!
set +e
wait -n "$mmproxy_pid" "$sshd_pid"
status=$?
set -e
exit "$status"
