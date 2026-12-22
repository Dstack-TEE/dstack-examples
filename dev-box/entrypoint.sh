#!/bin/bash
# Default: certificate-only sshd on port 22, nothing else.
# SSH_PROXY_PROTOCOL=true: sshd moves to loopback and go-mmproxy listens on
# port 22 for PROXY protocol from the dstack gateway, so sshd sees the real
# client address (source-address certificates, Match Address, per-client
# penalties). The go-mmproxy build is pinned (2.2.1-2+b3).
set -Eeuo pipefail

case ${SSH_PROXY_PROTOCOL:-false} in
  true) ;;
  false|'')
    /usr/local/sbin/prepare-ssh
    exec /usr/sbin/sshd -D -e ;;
  *)
    echo "SSH_PROXY_PROTOCOL must be 'true' or 'false'" >&2
    exit 1 ;;
esac

readonly listen='0.0.0.0:22'
readonly sshd_target='127.0.0.1:2222'
readonly sshd_port=2222
readonly rule_priority=10222
readonly route_table=10222
readonly owner_proto=242
readonly bin=/usr/bin/go-mmproxy
# dev-box instances share the host network namespace, so the lock that guards
# the rule, route and filter below must live on the host, not in a per-project
# volume. /host/run is the host's /run, mounted by the compose file's /:/host.
readonly lock_file=/host/run/dev-box-ssh-gateway.lock

fail() { echo "ssh gateway: $*" >&2; exit 1; }
for cmd in ip wg jq flock iptables; do command -v "$cmd" >/dev/null || fail "$cmd is required"; done
[[ -x $bin ]] || fail "missing pinned go-mmproxy at $bin"
[[ -d ${lock_file%/*} ]] || fail "${lock_file%/*} is missing; mount the host root at /host"
# Held until this process exits (fd 9 is closed for the children below). The
# lock is taken before anything is reconciled or trapped, so a second
# instance exits here without touching the first one's network state.
exec 9>"$lock_file"
flock -n 9 || fail 'another dev-box on this host already runs SSH_PROXY_PROTOCOL mode'

# Setup and teardown use the same selectors, and every one of them carries
# this feature's tag (policy-rule protocol and route proto 242, the iptables
# comment). Holding the lock means no live owner exists, so tagged state
# found at startup was left by a killed run and is safe to remove. Untagged
# state is never deleted: a foreign rule or route on our priority or table
# fails the startup check below.
rule=(priority "$rule_priority" protocol "$owner_proto" iif lo from 127.0.0.1/32
      ipproto tcp sport "$sshd_port" lookup "$route_table")
route=(local default dev lo table "$route_table" proto "$owner_proto")
# iptables accepts one -i per rule, so "not wg and not lo" takes two rules:
# loopback is accepted first, then every other non-wg interface is dropped.
tag=(-m comment --comment dstack-ssh-ppv2)
filter_lo=(-p tcp --dport 22 -i lo "${tag[@]}" -j ACCEPT)
filter_drop=(-p tcp --dport 22 '!' -i 'dstack-wg+' "${tag[@]}" -j DROP)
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
delete_filter() {
  local check
  while :; do
    if iptables -w 5 -C INPUT "$@" 2>/dev/null; then
      iptables -w 5 -D INPUT "$@" || return 1
    else
      check=$?
      if (( check != 1 )); then
        echo "ssh gateway: firewall check failed (status $check)" >&2
        return 1
      fi
      return 0
    fi
  done
}
remove_network() {
  local rc=0
  delete_ip rule del "${rule[@]}" || rc=1
  delete_ip route del "${route[@]}" || rc=1
  delete_filter "${filter_lo[@]}" || rc=1
  delete_filter "${filter_drop[@]}" || rc=1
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
  local network_status=0
  reconcile || network_status=$?
  (( network_status == 0 )) || fail 'could not clean up gateway network state'
}
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
trap cleanup EXIT
# A failed CA or guest-agent check must not leave a previous run's rules.
reconcile || fail 'could not clean up gateway network state'
/usr/local/sbin/prepare-ssh

# The firewall rules below drop port 22 from every interface but dstack-wg* and lo.
# WireGuard only delivers a packet whose source is inside the sending peer's
# AllowedIPs, so that rule already proves the sender is a gateway peer, even
# as dstack refreshes the peer list at runtime.
[[ " $(wg show interfaces) " == *' dstack-wg'* ]] ||
  fail 'SSH_PROXY_PROTOCOL=true needs a dstack WireGuard interface (dstack-wg*), but none is up; unset it to serve plain sshd on port 22'

# A foreign lookup of our table would redirect unrelated traffic.
rules=$(ip -4 -N -j rule show)
jq -e --argjson p "$rule_priority" --arg t "$route_table" \
  'all(.[]; .priority != $p and (.table | tostring) != $t)' <<<"$rules" >/dev/null ||
  fail "conflicting IPv4 policy rule for priority or table $rule_priority"
ip -4 -N -j route show table all | jq -e --arg t "$route_table" \
  'all(.[]; (.table | tostring) != $t)' >/dev/null || fail "conflicting routes in IPv4 policy table $route_table"
ip -4 route add "${route[@]}"
ip -4 rule add "${rule[@]}"

# go-mmproxy has no "disable IPv6" flag and defaults its IPv6 backend to
# [::1]:443. Point it at a destination that cannot connect (TCP port 0 on a
# multicast address) so an IPv6 client address in a PROXY header is dropped
# instead of reaching another local service. The gateway is IPv4-only.
readonly reject_v6='[ff02::1]:0'
echo "ssh gateway: IPv6 client addresses unsupported; rejecting IPv6 PROXY sources via $reject_v6" >&2

iptables -w 5 -I INPUT 1 "${filter_drop[@]}"
iptables -w 5 -I INPUT 1 "${filter_lo[@]}"

"$bin" -l "$listen" -4 "$sshd_target" -6 "$reject_v6" -p tcp -v 1 9>&- &
mmproxy_pid=$!
/usr/sbin/sshd -D -e -p "$sshd_port" -o ListenAddress=127.0.0.1 9>&- &
sshd_pid=$!
# Even a zero exit (e.g. go-mmproxy 2.2.1 failing to bind) is unexpected.
status=0
wait -n -p exited "$mmproxy_pid" "$sshd_pid" || status=$?
if [[ ${exited:-} == "$mmproxy_pid" ]]; then mmproxy_pid=''; else sshd_pid=''; fi
echo "ssh gateway: listener exited unexpectedly (status $status)" >&2
if (( status == 0 )); then exit 1; fi
exit "$status"
