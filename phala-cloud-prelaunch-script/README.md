# Default Pre-launch script of Phala Cloud

## Overview

This pre-launch script for Phala Cloud handles:

- Pull private images from Docker Hub
- Pull private images from AWS ECR  
- Remove unused images and containers from local disk
- Expose App ID via `DSTACK_APP_ID` environment variable
- Install root SSH keys and the root password from encrypted environment variables

## Private registry support

### Docker Hub Authentication

Set these encrypted environment variables:

- `DSTACK_DOCKER_USERNAME` - Your Docker Hub username
- `DSTACK_DOCKER_PASSWORD` - Your Docker Hub password or access token

### AWS ECR Authentication

Set these encrypted environment variables:

- `DSTACK_AWS_ACCESS_KEY_ID` - Your AWS access key ID
- `DSTACK_AWS_SECRET_ACCESS_KEY` - Your AWS secret access key
- `DSTACK_AWS_REGION` - AWS region for your ECR repository
- `DSTACK_AWS_ECR_REGISTRY` - Your AWS ECR registry URL
- `DSTACK_AWS_SESSION_TOKEN` - Only needed for temporary AWS credentials

## Dstack App Related

The following three environment variables will be automatically added by the default pre-launch script from Phala Cloud:

- `DSTACK_APP_ID`: The unique identifier for the Dstack App.
- `DSTACK_GATEWAY_DOMAIN`: The gateway domain for accessing the Dstack App.
- `DSTACK_APP_DOMAIN`: The default domain of the Dstack App.

NOTE: `DSTACK_APP_DOMAIN` equals to `${DSTACK_APP_ID}.${DSTACK_GATEWAY_DOMAIN}`, which acccessing port 80. It equals to `${DSTACK_APP_ID}-80.${DSTACK_GATEWAY_DOMAIN}`.

## SSH access

On images that ship `sshd`, which are the dstack 0.5.x dev images, the script sets up root access from these encrypted environment variables:

- `DSTACK_AUTHORIZED_KEYS` / `DSTACK_ROOT_PUBLIC_KEY`: written to root's `authorized_keys`
- `DSTACK_ROOT_PASSWORD`: root password

The boot log prints the SHA256 fingerprint of every installed key. Compare these fingerprints with your own keys.

**Encrypted env is not authenticated.** It is sealed to the app's public encryption key, so anyone can produce a valid ciphertext, including whoever runs the host. A host that relaunches your app with its own encrypted env can therefore set these variables and log in as root. Use them only with a development image, and only on a host you trust. Production images ship no `sshd`. To detect a replaced env, use the checks in dstack's [security best practices](https://github.com/Dstack-TEE/dstack/blob/next/docs/security/security-best-practices.md#authenticated-envs-and-user_config), such as `APP_LAUNCH_TOKEN` or KMS launch tickets.

### `user_config.ssh_authorized_keys` is ignored on dstack 0.6.x (v1.0.0)

The 0.5.x script (`prelaunch.sh`, frozen at v0.0.23) also appends `ssh_authorized_keys` from `/dstack/user_config` to root's `authorized_keys`. The host supplies `user_config`. That file is not measured, not authenticated, and not filtered by `allowed_envs`. Any host could therefore give itself root SSH on every image with `sshd`. The new 0.6.x script (`prelaunch-0.6.sh`) ignores that key and logs that it did so.

Migration: to keep SSH access through the pre-launch script, put your public keys in the `DSTACK_AUTHORIZED_KEYS` encrypted environment variable. The risk described above applies. Changing the pre-launch script changes the compose hash, so for apps governed on chain the new hash must be whitelisted before the upgrade. `/home` is not persistent, so keys installed by an older version are gone after the first boot with v1.0.0.
