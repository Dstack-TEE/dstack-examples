#!/bin/sh
# SSH access is certificate-only. The CA public key(s) must be written
# literally in app-compose so they are covered by the compose hash.
set -eu

ssh_config_dir=/etc/ssh
host_keys_dir=/etc/ssh/host-keys
run_dir=/run/sshd
dstack_socket=/var/run/dstack.sock

if [ -z "${SSH_USER_CA_KEYS:-}" ] || ! printf '%s' "$SSH_USER_CA_KEYS" | grep -q '[^[:space:]]'; then
  echo "SSH_USER_CA_KEYS must contain at least one SSH CA public key" >&2
  exit 1
fi

# Capture the complete response first. A failed curl may still have emitted a
# partial body; never parse or trust that output. Validate both IDs together
# from exactly one JSON object returned by this single /Info request.
# A shell variable would silently discard NULs from malformed JSON.
info_response=$(mktemp)
trap 'rm -f "$info_response"' EXIT
curl -sf --retry 30 --retry-all-errors --retry-delay 1 \
  --unix-socket "$dstack_socket" http://localhost/Info >"$info_response" || {
  echo "cannot read app_id and instance_id from $dstack_socket" >&2
  exit 1
}
# jq 1.7.1 can ignore a raw NUL and a JSON suffix after it. Reject NULs
# byte-for-byte before parsing so the single-object check covers the full body.
# Both tr and cmp only read the response.
# shellcheck disable=SC2094
if ! LC_ALL=C tr -d '\000' < "$info_response" | cmp -s - "$info_response"; then
  echo "could not validate IDs in /Info response from $dstack_socket" >&2
  exit 1
fi

principals=$(
  jq -ers '
      def id($name):
        .[$name] |
        if type == "string" and length == 40 and test("^[0-9a-f]{40}$")
        then . else error("missing or invalid " + $name + " (expected 40 lowercase hex characters)") end;
      if length != 1 or (.[0] | type) != "object"
      then error("expected one /Info JSON object")
      else
        .[0] | id("app_id"),
        (if has("instance_id") and .instance_id != "" then id("instance_id") else empty end)
      end' "$info_response"
) || {
  echo "could not validate IDs in /Info response from $dstack_socket" >&2
  exit 1
}

rm -f "$info_response"
trap - EXIT

ca_file=$ssh_config_dir/user_ca_keys
ca_count=0
# Fingerprinting a whole line can treat a malformed first field as options.
# Only validate the declared key type and its immediately following blob.
while read -r key_type blob _; do
  [ -n "$key_type" ] || continue
  if [ "$key_type" != ssh-ed25519 ] ||
     ! printf '%s %s\n' "$key_type" "$blob" | ssh-keygen -l -f - >/dev/null 2>&1; then
    echo "SSH_USER_CA_KEYS entries must be usable ed25519 public keys" >&2
    exit 1
  fi
  ca_count=$((ca_count + 1))
done <<EOF
$SSH_USER_CA_KEYS
EOF
if [ "$ca_count" -eq 0 ]; then
  echo "SSH_USER_CA_KEYS must contain at least one SSH CA public key" >&2
  exit 1
fi

printf '%s\n' "$SSH_USER_CA_KEYS" > "$ca_file"
printf '%s\n' "$principals" > "$ssh_config_dir/auth_principals"
instance_principal=$(printf '%s\n' "$principals" | sed -n '2p')
if [ -z "$instance_principal" ]; then
  echo 'no instance ID; accepting app-scoped certificates only' >&2
else
  echo "SSH: accepting app and instance certificates from $ca_count CA key(s)" >&2
fi

key=$host_keys_dir/ssh_host_ed25519_key
[ -f "$key" ] || ssh-keygen -q -t ed25519 -N '' -f "$key"
install -d -m 755 "$run_dir"
exec /usr/sbin/sshd -D -e \
  -o TrustedUserCAKeys="$ca_file" \
  -o AuthorizedPrincipalsFile="$ssh_config_dir/auth_principals" \
  -o AuthorizedKeysFile=none
