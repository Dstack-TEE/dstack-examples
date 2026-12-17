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

# /Info comes from the guest agent inside the same TEE, which is trusted.
info=$(curl -sf --retry 30 --retry-all-errors --retry-delay 1 \
  --unix-socket "$dstack_socket" http://localhost/Info) || {
  echo "cannot read app_id and instance_id from $dstack_socket" >&2
  exit 1
}
# The app ID is required; an absent or empty instance ID means app-only access.
# Each field fails with its own message so operators can tell which is wrong.
parse_error="cannot parse the /Info response from $dstack_socket as JSON"
app_id=$(printf '%s' "$info" | jq -r '.app_id // ""') || { echo "$parse_error" >&2; exit 1; }
instance_id=$(printf '%s' "$info" | jq -r '.instance_id // ""') || { echo "$parse_error" >&2; exit 1; }
is_id() {
  [ "${#1}" -eq 40 ] && case $1 in *[!0-9a-f]*) return 1 ;; esac
}
if [ -z "$app_id" ]; then
  echo "app_id is missing or empty in the /Info response from $dstack_socket" >&2
  exit 1
fi
if ! is_id "$app_id"; then
  echo "app_id in the /Info response from $dstack_socket is not a 40-character lowercase hex string" >&2
  exit 1
fi
principals=$app_id
if [ -n "$instance_id" ]; then
  if ! is_id "$instance_id"; then
    echo "instance_id in the /Info response from $dstack_socket is not a 40-character lowercase hex string" >&2
    exit 1
  fi
  principals=$(printf '%s\n%s' "$app_id" "$instance_id")
fi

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
exec /usr/local/sbin/run-ssh-gateway.sh "$ca_file" "$ssh_config_dir/auth_principals"
