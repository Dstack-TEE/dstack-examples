#!/bin/sh
# Offline startup/config regression test. Uses generated keys, temporary
# fixtures, and command stubs only; it never starts a container or contacts a
# guest/system. Production path constants are rewritten only in this temp copy.
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
command -v jq >/dev/null || { echo 'jq is required for this test' >&2; exit 1; }
command -v ssh-keygen >/dev/null || { echo 'ssh-keygen is required for this test' >&2; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT HUP INT TERM
mkdir -p "$tmp/bin" "$tmp/ssh" "$tmp/host-keys" "$tmp/run"

ssh-keygen -q -t ed25519 -N '' -f "$tmp/ca"
ssh-keygen -q -t rsa -b 2048 -N '' -f "$tmp/rsa-ca"
ca_key=$(cat "$tmp/ca.pub")
rsa_key=$(cat "$tmp/rsa-ca.pub")
app_id=0123456789abcdef0123456789abcdef01234567
instance_id=abcdef0123456789abcdef0123456789abcdef01
sibling_instance_id=abcdef0123456789abcdef0123456789abcdef02
default_response='{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}'

# Keep the deployed entrypoint's paths fixed. Redirect them in this disposable
# copy, never through production environment variables.
sed \
  -e "s|/etc/ssh/host-keys|$tmp/host-keys|g" \
  -e "s|/etc/ssh|$tmp/ssh|g" \
  -e "s|/run/sshd|$tmp/run|g" \
  -e "s|/var/run/dstack.sock|$tmp/dstack.sock|g" \
  "$root/prepare-ssh.sh" > "$tmp/entrypoint.sh"
chmod +x "$tmp/entrypoint.sh"

cat > "$tmp/bin/curl" <<'STUB'
#!/bin/sh
printf '%s' "$TEST_RESPONSE"
exit "$TEST_CURL_STATUS"
STUB
chmod +x "$tmp/bin/"*

run_entrypoint() {
  env PATH="$tmp/bin:$PATH" \
  SSH_USER_CA_KEYS="${SSH_USER_CA_KEYS:-}" \
  TEST_RESPONSE="${TEST_RESPONSE:-$default_response}" \
  TEST_CURL_STATUS="${TEST_CURL_STATUS:-0}" \
  "$tmp/entrypoint.sh"
}
expect_failure() {
  description=$1
  ca=$2
  response=$3
  curl_status=$4
  if (
    SSH_USER_CA_KEYS=$ca
    TEST_RESPONSE=$response
    TEST_CURL_STATUS=$curl_status
    export SSH_USER_CA_KEYS TEST_RESPONSE TEST_CURL_STATUS
    run_entrypoint
  ) >"$tmp/failure.out" 2>&1; then
    echo "expected startup failure: $description" >&2
    exit 1
  fi
  [ ! -e "$tmp/ssh/user_ca_keys" ] || {
    echo "CA trust file was written after failure: $description" >&2
    exit 1
  }
  [ ! -e "$tmp/ssh/auth_principals" ] || {
    echo "principal file was written after failure: $description" >&2
    exit 1
  }
}

expect_failure 'missing CA' '' "$default_response" 0
expect_failure 'whitespace-only CA' '   ' "$default_response" 0
expect_failure 'invalid CA encoding' 'ssh-ed25519 not-a-key fixture' "$default_response" 0
expect_failure 'compose placeholder CA' 'ssh-ed25519 AAAA... my-platform-ca' "$default_response" 0
expect_failure 'non-ed25519 CA' "$rsa_key" "$default_response" 0
expect_failure 'duplicate key type' "ssh-ed25519 $ca_key" "$default_response" 0
expect_failure 'prefixed RSA key' "ssh-ed25519 $rsa_key" "$default_response" 0
expect_failure 'missing app ID' "$ca_key" '{"instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -Fq 'app_id is missing or empty' "$tmp/failure.out"
expect_failure 'empty app ID' "$ca_key" '{"app_id":"","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -Fq 'app_id is missing or empty' "$tmp/failure.out"
expect_failure 'malformed app ID' "$ca_key" '{"app_id":"not-an-app-id","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -Fq 'app_id in the /Info response' "$tmp/failure.out"
expect_failure 'multiline app ID' "$ca_key" '{"app_id":"0123456789abcdef0123456789abcdef0123\n4567","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -Fq 'app_id in the /Info response' "$tmp/failure.out"
# Missing and empty instance IDs are supported app-only startup modes.
# Present malformed values remain fatal.
expect_failure 'malformed instance ID' "$ca_key" '{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":"instance-id"}' 0
grep -Fq 'instance_id in the /Info response' "$tmp/failure.out"
expect_failure 'multiline instance ID' "$ca_key" '{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":"abcdef0123456789abcdef0123456789abcd\n ef01"}' 0
grep -Fq 'instance_id in the /Info response' "$tmp/failure.out"
expect_failure 'failed curl with partial valid response' "$ca_key" "$default_response" 22
grep -Fq 'cannot read app_id and instance_id' "$tmp/failure.out"
expect_failure 'non-JSON response' "$ca_key" 'not json' 0
grep -Fq 'cannot parse the /Info response' "$tmp/failure.out"

# Startup writes both supported scopes. The sibling ID is deliberately not
# written; actual sshd certificate acceptance is tested by test-certificate-principals.sh.
SSH_USER_CA_KEYS="$ca_key" run_entrypoint
[ "$(cat "$tmp/ssh/user_ca_keys")" = "$ca_key" ]
[ "$(cat "$tmp/ssh/auth_principals")" = "$(printf '%s\n%s' "$app_id" "$instance_id")" ]
grep -Fxq "$app_id" "$tmp/ssh/auth_principals"
grep -Fxq "$instance_id" "$tmp/ssh/auth_principals"
if grep -Fxq "$sibling_instance_id" "$tmp/ssh/auth_principals"; then
  echo 'sibling instance ID must not be an authorized principal' >&2
  exit 1
fi
grep -Fxq 'TrustedUserCAKeys /etc/ssh/user_ca_keys' "$root/sshd_config"
grep -Fxq 'AuthorizedPrincipalsFile /etc/ssh/auth_principals' "$root/sshd_config"
grep -Fxq 'AuthorizedKeysFile none' "$root/sshd_config"
grep -Fxq 'Port 22' "$root/sshd_config"
grep -Fxq 'PasswordAuthentication no' "$root/sshd_config"
if grep -qi 'KexAlgorithms' "$root/sshd_config" "$root/entrypoint.sh"; then
  echo 'OpenSSH default key exchange must remain enabled' >&2
  exit 1
fi
# Subsequent app-only starts must overwrite (not retain) the prior instance
# principal, and emit the exact fallback notice once for both response shapes.
for instance_response in missing empty; do
  if [ "$instance_response" = missing ]; then
    response='{"app_id":"0123456789abcdef0123456789abcdef01234567"}'
  else
    response='{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":""}'
  fi
  SSH_USER_CA_KEYS="$ca_key" TEST_RESPONSE="$response" run_entrypoint >"$tmp/$instance_response.out" 2>&1
  [ "$(cat "$tmp/ssh/auth_principals")" = "$app_id" ] || {
    echo "app-only startup retained an unexpected principal ($instance_response instance_id)" >&2
    exit 1
  }
  [ "$(grep -Fxc 'no instance ID; accepting app-scoped certificates only' "$tmp/$instance_response.out")" -eq 1 ] || {
    echo "app-only startup did not emit the exact fallback notice once ($instance_response instance_id)" >&2
    exit 1
  }
done
[ ! -e "$tmp/ssh/authorized_keys" ]
[ -f "$tmp/host-keys/ssh_host_ed25519_key" ]
[ -d "$tmp/run" ]

# Mode selection in the real entrypoint, with every command stubbed. Paths are
# rewritten in a disposable copy; it never touches the host network or sshd.
mkdir -p "$tmp/mode/bin" "$tmp/mode/host/run"
mode=$tmp/mode
sed \
  -e "s|/usr/local/sbin/prepare-ssh|$mode/prepare-ssh|g" \
  -e "s|/usr/sbin/sshd|$mode/bin/sshd|g" \
  -e "s|/usr/bin/go-mmproxy|$mode/bin/go-mmproxy|g" \
  -e "s|/host/run|$mode/host/run|g" \
  "$root/entrypoint.sh" > "$mode/entrypoint.sh"
chmod +x "$mode/entrypoint.sh"
cat > "$mode/prepare-ssh" <<'STUB'
#!/bin/sh
echo prepare-ssh >> "$TEST_CALLS"
STUB
for name in sshd go-mmproxy ip iptables flock; do
  cat > "$mode/bin/$name" <<STUB
#!/bin/sh
{ printf '%s' '$name'; printf ' %s' "\$@"; echo; } >> "\$TEST_CALLS"
case "$name:\$*" in
  ip:*'-j rule show'*|ip:*'-j route show'*) echo '[]' ;;
  iptables:*' -C '*) exit 1 ;;
esac
STUB
done
cat > "$mode/bin/wg" <<'STUB'
#!/bin/sh
echo wg >> "$TEST_CALLS"
echo "$TEST_WG_INTERFACES"
STUB
# In proxy mode sshd outlives the proxy stub, so both are logged before the
# supervisor reports the first exit and tears the other down.
cat >> "$mode/bin/sshd" <<'STUB'
case "$*" in *2222*) sleep 1 ;; esac
STUB
chmod +x "$mode/prepare-ssh" "$mode/bin/"*
# Bash 5.1+ (wait -p) runs the real script; pick it from PATH, not /bin/bash.
run_mode() {
  : > "$mode/calls"
  env PATH="$mode/bin:$PATH" TEST_CALLS="$mode/calls" TEST_WG_INTERFACES="${TEST_WG_INTERFACES:-}" \
    SSH_PROXY_PROTOCOL="$1" bash "$mode/entrypoint.sh" >"$mode/out" 2>&1
}

# Default: exactly plain sshd on port 22 and no network commands.
for value in '' false; do
  run_mode "$value"
  [ "$(cat "$mode/calls")" = "$(printf 'prepare-ssh\nsshd -D -e')" ] || {
    echo "default mode (SSH_PROXY_PROTOCOL='$value') must only run prepare-ssh and sshd -D -e" >&2
        exit 1
  }
done
if run_mode yes; then
  echo 'invalid SSH_PROXY_PROTOCOL value was accepted' >&2
  exit 1
fi
[ ! -s "$mode/calls" ] || { echo 'invalid SSH_PROXY_PROTOCOL value ran commands' >&2; exit 1; }

# Opt-in without a dstack WireGuard interface fails clearly before any change.
if TEST_WG_INTERFACES=eth0 run_mode true; then
  echo 'proxy mode started without a dstack-wg interface' >&2
  exit 1
fi
grep -Fq 'needs a dstack WireGuard interface' "$mode/out"
if grep -Eq '^(ip -4 (route|rule) add|iptables .* -I |sshd|go-mmproxy)' "$mode/calls"; then
  echo 'proxy mode changed state without a dstack-wg interface' >&2
  exit 1
fi

# Opt-in with an interface: backend on loopback only, proxy on port 22, the
# firewall filter installed, and a host-side lock file. The stubs exit at
# once, which the supervisor reports as a failure; only the calls matter.
TEST_WG_INTERFACES='dstack-wg0' run_mode true || true
grep -Fxq 'sshd -D -e -p 2222 -o ListenAddress=127.0.0.1' "$mode/calls"
grep -Eq '^go-mmproxy -l 0\.0\.0\.0:22 -4 127\.0\.0\.1:2222 ' "$mode/calls"
grep -Eq '^iptables .* -I INPUT 1 .*dstack-wg\+.* -j DROP$' "$mode/calls"
grep -Eq '^iptables .* -I INPUT 1 .* -i lo .* -j ACCEPT$' "$mode/calls"
# The loopback accept is inserted last, so it sits ahead of the drop.
[ "$(grep -n '^iptables .* -I INPUT 1' "$mode/calls" | tail -1 | grep -c ' -i lo ')" -eq 1 ]
if grep -q 'allowed-subnets' "$mode/calls"; then
  echo 'proxy mode must not restrict peers in go-mmproxy' >&2
  exit 1
fi
[ -e "$mode/host/run/dev-box-ssh-gateway.lock" ]

echo 'dev-box certificate-only startup checks passed'
