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
  -e "s|/usr/local/sbin/run-ssh-gateway.sh|$tmp/bin/sshd|g" \
  "$root/entrypoint.sh" > "$tmp/entrypoint.sh"
chmod +x "$tmp/entrypoint.sh"

cat > "$tmp/bin/curl" <<'STUB'
#!/bin/sh
if [ "$TEST_RESPONSE" = 'raw-nul' ]; then
  printf '{"app_id":"0123456789abcdef0123\000456789abcdef01234567","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}'
elif [ "$TEST_RESPONSE" = 'raw-nul-suffix' ]; then
  printf '%s\000%s' '{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' '{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}'
else
  printf '%s' "$TEST_RESPONSE"
fi
exit "$TEST_CURL_STATUS"
STUB
cat > "$tmp/bin/sshd" <<'STUB'
#!/bin/sh
printf '%s\n' "$@" > "$TEST_SSHD_ARGS"
STUB
chmod +x "$tmp/bin/"*

run_entrypoint() {
  env PATH="$tmp/bin:$PATH" \
  SSH_USER_CA_KEYS="${SSH_USER_CA_KEYS:-}" \
  TEST_RESPONSE="${TEST_RESPONSE:-$default_response}" \
  TEST_CURL_STATUS="${TEST_CURL_STATUS:-0}" \
  TEST_SSHD_ARGS="$tmp/sshd-args" \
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
expect_failure 'raw NUL inside app ID' "$ca_key" raw-nul 0
expect_failure 'raw NUL between valid JSON objects without trailing newline' "$ca_key" raw-nul-suffix 0
expect_failure 'missing app ID' "$ca_key" '{"instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -q 'app_id' "$tmp/failure.out"
expect_failure 'empty app ID' "$ca_key" '{"app_id":"","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -q 'app_id' "$tmp/failure.out"
expect_failure 'malformed app ID' "$ca_key" '{"app_id":"not-an-app-id","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -q 'app_id' "$tmp/failure.out"
expect_failure 'multiline app ID' "$ca_key" '{"app_id":"0123456789abcdef0123456789abcdef0123\n4567","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -q 'app_id' "$tmp/failure.out"
expect_failure 'valid app ID followed by escaped newline and second ID' "$ca_key" '{"app_id":"0123456789abcdef0123456789abcdef01234567\n1123456789abcdef0123456789abcdef01234567","instance_id":"abcdef0123456789abcdef0123456789abcdef01"}' 0
grep -q 'app_id' "$tmp/failure.out"
# Missing and empty instance IDs are supported app-only startup modes.
# Present malformed values (including null) remain fatal.
expect_failure 'null instance ID' "$ca_key" '{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":null}' 0
grep -q 'instance_id' "$tmp/failure.out"
expect_failure 'malformed instance ID' "$ca_key" '{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":"instance-id"}' 0
grep -q 'instance_id' "$tmp/failure.out"
expect_failure 'multiline instance ID' "$ca_key" '{"app_id":"0123456789abcdef0123456789abcdef01234567","instance_id":"abcdef0123456789abcdef0123456789abcd\n ef01"}' 0
grep -q 'instance_id' "$tmp/failure.out"
expect_failure 'multiple JSON records' "$ca_key" "$default_response $default_response" 0
expect_failure 'failed curl with partial valid response' "$ca_key" "$default_response" 22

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
printf '%s\n' "$tmp/ssh/user_ca_keys" "$tmp/ssh/auth_principals" | cmp - "$tmp/sshd-args"
grep -Fq 'AuthorizedKeysFile=none' "$root/run-ssh-gateway.sh"
grep -Fxq 'ListenAddress 127.0.0.1' "$root/sshd_config"
grep -Fxq 'PasswordAuthentication no' "$root/sshd_config"
if grep -q 'KexAlgorithms' "$root/sshd_config" "$tmp/sshd-args"; then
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

echo 'dev-box certificate-only startup checks passed'
