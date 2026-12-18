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

readonly ca_file=/etc/ssh/user_ca_keys
readonly principals_file=/etc/ssh/auth_principals
fail() { echo "ssh gateway: $*" >&2; exit 1; }
for cmd in ip wg jq flock iptables; do command -v "$cmd" >/dev/null || fail "$cmd is required"; done
[[ -x $bin ]] || fail "missing pinned go-mmproxy at $bin"
mkdir -p "$run_dir" /etc/ssh/host-keys
exec 9>/etc/ssh/host-keys/.gateway.lock
flock -n 9 || fail 'another SSH gateway supervisor holds the runtime lock'

# Use exactly the same selectors for setup and teardown. A previous container
# may have been killed before its EXIT trap ran. Recover only tagged state.
rule=(priority "$rule_priority" protocol "$owner_proto" iif lo from 127.0.0.1/32
      ipproto tcp sport "$sshd_port" lookup "$route_table")
route=(local default dev lo table "$route_table" proto "$owner_proto")
filter=(-p tcp --dport 22 '!' -i 'dstack-wg+' -m comment --comment dstack-ssh-ppv2 -j DROP)
# Missing entries are normal on a clean boot. Do not silently ignore
# permission, netlink or xtables errors when reconciling the host namespace.
delete_ip() {
  local message
  if message=$(LC_ALL=C ip -4 "$@" 2>&1); then return 0; fi
  case "$message" in
    *'No such file or directory'*|*'No such process'*|*'FIB table does not exist'*) return 0 ;;
  esac
  echo "ssh gateway: ip $* failed: $message" >&2
  return 1
}
remove_network() {
  local rc=0 check
  delete_ip rule del "${rule[@]}" || rc=1
  delete_ip route del "${route[@]}" || rc=1
  while :; do
    if iptables -w 5 -C INPUT "${filter[@]}" 2>/dev/null; then
      iptables -w 5 -D INPUT "${filter[@]}" || return 1
    else
      check=$?
      if (( check != 1 )); then
        echo "ssh gateway: firewall check failed (status $check)" >&2
        return 1
      fi
      break
    fi
  done
  return "$rc"
}
reconcile() {
  remove_network || remove_network
}
mmproxy_pid=''
sshd_pid=''
# shellcheck disable=SC2329  # Invoked by the EXIT trap.
cleanup() {
  trap - EXIT
  trap '' HUP INT TERM
  for pid in "$sshd_pid" "$mmproxy_pid"; do
    [[ -n $pid ]] || continue
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  done
  # Neither cleanup failure should prevent the other operation.
  local network_status=0
  reconcile || network_status=$?
  rm -f "$allow_file" || echo 'ssh gateway: could not remove peer list' >&2
  (( network_status == 0 )) || fail 'could not clean up gateway network state'
}
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
trap cleanup EXIT
# A failed CA or guest-agent check must not leave a previous run's rules.
reconcile || fail 'could not clean up gateway network state'
/usr/local/sbin/prepare-ssh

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

# A foreign lookup of our table would redirect unrelated traffic.
rules=$(ip -4 -N -j rule show)
jq -e --argjson p "$rule_priority" --arg t "$route_table" \
  'all(.[]; .priority != $p and (.table | tostring) != $t)' <<<"$rules" >/dev/null ||
  fail "conflicting IPv4 policy rule for priority or table $rule_priority"
ip -4 -N -j route show table all | jq -e --arg t "$route_table" \
  'all(.[]; (.table | tostring) != $t)' >/dev/null || fail "conflicting routes in IPv4 policy table $route_table"
ip -4 route add "${route[@]}"
ip -4 rule add "${rule[@]}"

# The packaged proxy has no "disable IPv6" flag. TCP cannot connect to a
# multicast destination, and port zero cannot select a local service. Reject
# IPv6 immediately rather than using the proxy's default [::1]:443 backend.
readonly reject_v6='[ff02::1]:0'
echo "ssh gateway: IPv6 client addresses unsupported; rejecting IPv6 PROXY sources via $reject_v6" >&2

# Enforce WireGuard ingress in addition to checking the sender IP.
iptables -w 5 -I INPUT 1 "${filter[@]}"

"$bin" -l "$listen" -4 "$sshd_target" -6 "$reject_v6" -p tcp -v 1 -allowed-subnets "$allow_file" &
mmproxy_pid=$!
/usr/sbin/sshd -D -e \
  -o TrustedUserCAKeys="$ca_file" \
  -o AuthorizedPrincipalsFile="$principals_file" \
  -o AuthorizedKeysFile=none &
sshd_pid=$!
# Even a zero exit (e.g. go-mmproxy 2.2.1 failing to bind) is unexpected.
status=0
wait -n -p exited "$mmproxy_pid" "$sshd_pid" || status=$?
if [[ ${exited:-} == "$mmproxy_pid" ]]; then mmproxy_pid=''; else sshd_pid=''; fi
echo "ssh gateway: listener exited unexpectedly (status $status)" >&2
if (( status == 0 )); then exit 1; fi
exit "$status"
