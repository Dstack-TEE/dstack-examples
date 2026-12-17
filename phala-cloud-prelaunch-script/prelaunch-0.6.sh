#!/bin/bash
echo "----------------------------------------------"
echo "Running Phala Cloud Pre-Launch Script v1.0.0"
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
