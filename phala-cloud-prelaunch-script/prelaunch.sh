#!/bin/bash
echo "----------------------------------------------"
echo "Running Phala Cloud Pre-Launch Script v0.0.23"
echo "----------------------------------------------"
set -e

# Function: notify host

notify_host() {
    if command -v dstack-util >/dev/null 2>&1; then
        dstack-util notify-host -e "$1" -d "$2"
    else
        tdxctl notify-host -e "$1" -d "$2"
    fi
}

notify_boot_progress() {
    # Progress reporting must not abort the sourced pre-launch script.
    notify_host "boot.progress" "$1" || true
}

registry_warning() {
    echo "WARNING: $1; continuing startup" >&2
    notify_boot_progress "$1; continuing startup"
}

ensure_aws_cli() {
    if [[ -x ./aws/dist/aws ]]; then
        return 0
    fi

    echo "AWS CLI not installed, installing..."
    if ! curl -f "https://awscli.amazonaws.com/awscli-exe-linux-x86_64-2.24.14.zip" -o awscliv2.zip; then
        registry_warning "AWS CLI download failed"
        return 1
    fi
    if ! echo "6ff031a26df7daebbfa3ccddc9af1450 awscliv2.zip" | md5sum -c; then
        registry_warning "AWS CLI checksum verification failed"
        return 1
    fi

    if command -v unzip >/dev/null 2>&1 && unzip -o awscliv2.zip >/dev/null 2>&1; then
        return 0
    fi
    if command -v busybox >/dev/null 2>&1 && busybox unzip -o awscliv2.zip >/dev/null 2>&1; then
        return 0
    fi
    registry_warning "AWS CLI archive could not be extracted"
    return 1
}

# True when every image in the current compose is already on disk.
# `config --images` failing is treated as "unknown, do not abort here".
compose_required_images_cached() {
    local images="" img=""
    images=$(docker compose -f /dstack/docker-compose.yaml config --images 2>/dev/null) || return 0
    for img in $images; do
        if ! docker image inspect "$img" >/dev/null 2>&1; then
            return 1
        fi
    done
    return 0
}

# Function: print the SHA256 fingerprint of every authorized key
#
# Output matches `ssh-keygen -lf` and the fingerprints GitHub and Phala Cloud
# display, so an operator can match the boot log against the account's key list.
# The guest image ships neither ssh-keygen nor a base64 applet (BusyBox has
# base32 only), so openssl does both the decode and the digest.
print_authorized_key_fingerprints() {
    local file="$1"
    if ! command -v openssl >/dev/null 2>&1; then
        echo "openssl not available; skipping SSH key fingerprints"
        return 0
    fi

    # Locals start unset under bash; initialize so set -u (inherited from
    # dstack app-compose.sh source) does not trip the read loop guard.
    local key_type="" blob="" comment="" decoded_bytes="" fingerprint=""
    # `|| [[ -n "$key_type" ]]` keeps the final line when the file does not end
    # with a newline; read returns non-zero there but still fills the variables.
    while read -r key_type blob comment || [[ -n "$key_type" ]]; do
        if [[ -z "$blob" ]]; then
            continue
        fi
        # openssl exits 0 on undecodable input and emits nothing, which would
        # otherwise print the SHA256 of the empty string as a real fingerprint.
        decoded_bytes=$(printf '%s' "$blob" | openssl base64 -d -A 2>/dev/null | wc -c || true)
        if [[ "$decoded_bytes" -eq 0 ]]; then
            echo "  $key_type <unreadable key>"
            continue
        fi
        fingerprint=$(printf '%s' "$blob" | openssl base64 -d -A 2>/dev/null | openssl dgst -sha256 -binary 2>/dev/null | openssl base64 -A 2>/dev/null | tr -d '=' || true)
        echo "  $key_type SHA256:$fingerprint"
    done < "$file"
}

# Optional env vars use ${VAR-} / ${VAR:-} because dstack sources this script
# with nounset. Login failure must not prune or pull; cached images start the
# current compose. Login success pulls once (layer reuse). Missing images after
# a failed login mean the compose update could not complete: abort and notify.
echo "Starting login process..."
registry_login_failed=false

# dstack-0.6.1 Debian rootfs is read-only. docker login would create
# $HOME/.docker (/root/.docker), which is not in the writable overlay.
export DOCKER_CONFIG=/tmp/.docker
if ! mkdir -p "$DOCKER_CONFIG" || ! chmod 700 "$DOCKER_CONFIG"; then
    registry_warning "Docker credential directory setup failed; skipping registry login"
    if [[ -n "${DSTACK_DOCKER_USERNAME-}" && -n "${DSTACK_DOCKER_PASSWORD-}" ]]; then
        registry_login_failed=true
    elif [[ -n "${DSTACK_AWS_ACCESS_KEY_ID-}" && -n "${DSTACK_AWS_SECRET_ACCESS_KEY-}" && -n "${DSTACK_AWS_REGION-}" && -n "${DSTACK_AWS_ECR_REGISTRY-}" ]]; then
        registry_login_failed=true
    fi
elif [[ -n "${DSTACK_DOCKER_USERNAME-}" && -n "${DSTACK_DOCKER_PASSWORD-}" ]]; then
    docker_registry_args=()
    if [[ -n "${DSTACK_DOCKER_REGISTRY-}" ]]; then
        docker_registry_args+=("$DSTACK_DOCKER_REGISTRY")
    fi
    if printf '%s' "$DSTACK_DOCKER_PASSWORD" | docker login -u "$DSTACK_DOCKER_USERNAME" --password-stdin "${docker_registry_args[@]}"; then
        echo "Docker login successful: ${DSTACK_DOCKER_REGISTRY:-docker.io}"
    else
        registry_warning "Docker login failed for ${DSTACK_DOCKER_REGISTRY:-docker.io}"
        registry_login_failed=true
    fi
elif [[ -n "${DSTACK_AWS_ACCESS_KEY_ID-}" && -n "${DSTACK_AWS_SECRET_ACCESS_KEY-}" && -n "${DSTACK_AWS_REGION-}" && -n "${DSTACK_AWS_ECR_REGISTRY-}" ]]; then
    if ensure_aws_cli; then
        export AWS_ACCESS_KEY_ID="$DSTACK_AWS_ACCESS_KEY_ID"
        export AWS_SECRET_ACCESS_KEY="$DSTACK_AWS_SECRET_ACCESS_KEY"
        export AWS_DEFAULT_REGION="$DSTACK_AWS_REGION"
        if [[ -n "${DSTACK_AWS_SESSION_TOKEN-}" ]]; then
            export AWS_SESSION_TOKEN="$DSTACK_AWS_SESSION_TOKEN"
        fi

        if ./aws/dist/aws ecr get-login-password --region "$DSTACK_AWS_REGION" | docker login --username AWS --password-stdin "$DSTACK_AWS_ECR_REGISTRY"; then
            echo "AWS ECR login successful"
            notify_boot_progress "AWS ECR login successful"
        else
            registry_warning "AWS ECR login failed"
            registry_login_failed=true
        fi
    else
        registry_login_failed=true
    fi
fi

# Do not prune here. dstack 0.4.2+ runs docker image/volume prune after a
# successful compose up. Pruning before pull would discard cache on a failed login.

echo "Images before pull:"
docker images --format '{{.Repository}}:{{.Tag}} {{.ID}} ({{.CreatedSince}})' || true

if [[ "$registry_login_failed" == true ]]; then
    echo "Skipping docker compose pull because registry login failed"
    notify_boot_progress "registry login failed; skipping pull"
    if ! compose_required_images_cached; then
        echo "ERROR: registry login failed; required images are not cached" >&2
        notify_host "boot.error" "registry login failed; required images are not cached" || true
        exit 1
    fi
else
    echo "Pulling latest images from /dstack/docker-compose.yaml..."
    if docker compose -f /dstack/docker-compose.yaml pull; then
        echo "docker compose pull completed"
        notify_boot_progress "docker compose pull completed"
    else
        echo "WARNING: docker compose pull failed; continuing startup" >&2
        notify_boot_progress "docker compose pull failed; continuing startup"
    fi
fi

echo "Images after pull:"
docker images --format '{{.Repository}}:{{.Tag}} {{.ID}} ({{.CreatedSince}})' || true

#
# Set root password.
#
echo "Setting root password.."

# Check if password files are writable
PASSWD_WRITABLE=true
if [ ! -w /etc/passwd ]; then
    echo "Warning: /etc/passwd is read-only"
    PASSWD_WRITABLE=false
fi
if [ ! -w /etc/shadow ]; then
    echo "Warning: /etc/shadow is read-only"
    PASSWD_WRITABLE=false
fi

if [ "$PASSWD_WRITABLE" = "false" ]; then
    echo "Skipping password setup due to read-only file system"
else
    # Check if chpasswd is available
    if command -v chpasswd >/dev/null 2>&1; then
        echo "Using chpasswd method"

        if [ -n "${DSTACK_ROOT_PASSWORD-}" ]; then
            echo "Setting root password from user.."
            echo "root:$DSTACK_ROOT_PASSWORD" | chpasswd
            unset DSTACK_ROOT_PASSWORD
            echo "Root password set/updated from DSTACK_ROOT_PASSWORD"
        elif [ -z "$(grep '^root:' /etc/shadow 2>/dev/null | cut -d: -f2)" ]; then
            echo "Setting random root password.."
            # dstack guest busybox lacks head -c (FANCY_HEAD off); dd is the
            # last pipeline command, so its 0 status masks tr's SIGPIPE exit.
            DSTACK_ROOT_PASSWORD=$(LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | dd bs=1 count=32 2>/dev/null)
            echo "root:$DSTACK_ROOT_PASSWORD" | chpasswd
            unset DSTACK_ROOT_PASSWORD
            echo "Root password set (random auto-init)"
        else
            echo "Root password already set; no changes."
        fi
    else
        # No chpasswd: do not pipe into interactive passwd(1). It often reads
        # /dev/tty and fails with "password for root is unchanged" during boot.
        echo "Using passwd method"

        if [ -n "${DSTACK_ROOT_PASSWORD-}" ]; then
            echo "Setting root password from user.."
            if command -v passwd >/dev/null 2>&1 && passwd --help 2>&1 | grep -q -- '--stdin'; then
                echo "$DSTACK_ROOT_PASSWORD" | passwd --stdin root
            elif command -v openssl >/dev/null 2>&1; then
                # busybox passwd has no --stdin; write the SHA-512 crypt hash
                # into /etc/shadow directly instead of driving interactive passwd.
                HASHED_ROOT_PASSWORD=$(openssl passwd -6 "$DSTACK_ROOT_PASSWORD")
                sed -i "s|^root:[^:]*:|root:${HASHED_ROOT_PASSWORD}:|" /etc/shadow
                unset HASHED_ROOT_PASSWORD
            else
                echo "Error: cannot set DSTACK_ROOT_PASSWORD non-interactively"
                echo "Need chpasswd, passwd --stdin, or openssl"
                exit 1
            fi
            unset DSTACK_ROOT_PASSWORD
            echo "Root password set/updated from DSTACK_ROOT_PASSWORD"
        elif [ -z "$(grep '^root:' /etc/shadow 2>/dev/null | cut -d: -f2)" ]; then
            # Never lock the account here: sshd built without PAM (dstack dev
            # images) treats a locked account as "deny all authentication",
            # which breaks public-key SSH too. Set a discarded random password
            # by writing its crypt hash into /etc/shadow directly.
            if command -v openssl >/dev/null 2>&1; then
                echo "Setting random root password.."
                DSTACK_ROOT_PASSWORD=$(LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | dd bs=1 count=32 2>/dev/null)
                HASHED_ROOT_PASSWORD=$(openssl passwd -6 "$DSTACK_ROOT_PASSWORD")
                sed -i "s|^root:[^:]*:|root:${HASHED_ROOT_PASSWORD}:|" /etc/shadow
                unset DSTACK_ROOT_PASSWORD HASHED_ROOT_PASSWORD
                echo "Root password set (random auto-init)"
            else
                echo "Warning: no openssl to hash a random password; leaving root password empty"
            fi
        else
            echo "Root password already set; no changes."
        fi
    fi
fi

#
# Set SSH authorized keys
#
if mkdir -p /home/root/.ssh 2>/dev/null; then
    if [[ -n "${DSTACK_ROOT_PUBLIC_KEY-}" ]]; then
        echo "$DSTACK_ROOT_PUBLIC_KEY" > /home/root/.ssh/authorized_keys
        unset DSTACK_ROOT_PUBLIC_KEY
        echo "Root public key set"
    fi
    if [[ -n "${DSTACK_AUTHORIZED_KEYS-}" ]]; then
        echo "$DSTACK_AUTHORIZED_KEYS" > /home/root/.ssh/authorized_keys
        unset DSTACK_AUTHORIZED_KEYS
        echo "Root authorized_keys set"
    fi

    if [[ -f /dstack/user_config ]] && jq empty /dstack/user_config 2>/dev/null; then
        if [[ $(jq 'has("ssh_authorized_keys")' /dstack/user_config 2>/dev/null) == "true" ]]; then
            # jq -r terminates the value with a newline; jq -j does not, which
            # both concatenated the next appended key onto the same line and
            # made line-based counting report one key fewer than the file holds.
            jq -r '.ssh_authorized_keys' /dstack/user_config >> /home/root/.ssh/authorized_keys
            # Drop duplicates and the blank line an empty key list produces.
            sort -u /home/root/.ssh/authorized_keys > /home/root/.ssh/authorized_keys.tmp
            mv /home/root/.ssh/authorized_keys.tmp /home/root/.ssh/authorized_keys
            KEY_COUNT=$(grep -c '^[^[:space:]]' /home/root/.ssh/authorized_keys || true)
            echo "Set root authorized_keys from user preferences, total $KEY_COUNT keys"
            print_authorized_key_fingerprints /home/root/.ssh/authorized_keys
        fi
    fi
else
    echo "Warning: Cannot create /home/root/.ssh directory (read-only file system?)"
    echo "Skipping SSH key setup"
fi

if [[ -S /var/run/dstack.sock ]]; then
    export DSTACK_APP_ID=$(curl -s --unix-socket /var/run/dstack.sock http://dstack/Info | jq -j .app_id)
elif [[ -S /var/run/tappd.sock ]]; then
    export DSTACK_APP_ID=$(curl -s --unix-socket /var/run/tappd.sock http://dstack/prpc/Tappd.Info | jq -j .app_id)
fi
# Check if DSTACK_GATEWAY_DOMAIN is not set, try to get it from user_config or app-compose.json
# Priority: user_config > app-compose.json
if [[ -z "${DSTACK_GATEWAY_DOMAIN-}" ]]; then
    # First try to get from /dstack/user_config if it exists and is valid JSON
    if [[ -f /dstack/user_config ]] && jq empty /dstack/user_config 2>/dev/null; then
        if [[ $(jq 'has("default_gateway_domain")' /dstack/user_config 2>/dev/null) == "true" ]]; then
            export DSTACK_GATEWAY_DOMAIN=$(jq -j '.default_gateway_domain' /dstack/user_config)
        fi
    fi

    # If still not set, try to get from app-compose.json
    if [[ -z "${DSTACK_GATEWAY_DOMAIN-}" ]] && [[ -f app-compose.json ]] && [[ $(jq 'has("default_gateway_domain")' app-compose.json) == "true" ]]; then
        export DSTACK_GATEWAY_DOMAIN=$(jq -j '.default_gateway_domain' app-compose.json)
    fi
fi
if [[ -n "${DSTACK_GATEWAY_DOMAIN-}" && -n "${DSTACK_APP_ID-}" ]]; then
    export DSTACK_APP_DOMAIN=$DSTACK_APP_ID"."$DSTACK_GATEWAY_DOMAIN
fi

echo "----------------------------------------------"
echo "Script execution completed"
echo "----------------------------------------------"
