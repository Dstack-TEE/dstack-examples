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
principals=$(printf '%s' "$info" | jq -er '.app_id, (.instance_id // empty | select(. != ""))') || {
  echo "invalid app_id or instance_id in /Info response from $dstack_socket" >&2
  exit 1
}
if printf '%s\n' "$principals" | grep -qvE '^[0-9a-f]{40}$'; then
  echo "invalid app_id or instance_id in /Info response from $dstack_socket" >&2
  exit 1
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
exec /usr/sbin/sshd -D -e
