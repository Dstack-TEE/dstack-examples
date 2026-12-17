# Default Pre-launch script of Phala Cloud

This directory contains version-specific pre-launch scripts:

- [`prelaunch.sh`](prelaunch.sh) is frozen at **v0.0.23** for dstack 0.5.x. It retains the legacy root password and SSH-key handling required by existing 0.5.x CVMs.
- [`prelaunch-0.6.sh`](prelaunch-0.6.sh) is **v1.0.0** for dstack 0.6.x. It handles private image pulls and app/domain environment variables, but does not configure SSH or root passwords.

## What the 0.6.x script handles

- Pull private images from Docker Hub
- Pull private images from AWS ECR
- Expose App ID via `DSTACK_APP_ID` environment variable
- Resolve the gateway and app domains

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

The following environment variables are made available by the default pre-launch script from Phala Cloud:

- `DSTACK_APP_ID`: The unique identifier for the Dstack App.
- `DSTACK_GATEWAY_DOMAIN`: The gateway domain for accessing the Dstack App.
- `DSTACK_APP_DOMAIN`: The default domain of the Dstack App.

NOTE: `DSTACK_APP_DOMAIN` equals to `${DSTACK_APP_ID}.${DSTACK_GATEWAY_DOMAIN}`, which accesses port 80. It equals to `${DSTACK_APP_ID}-80.${DSTACK_GATEWAY_DOMAIN}`.

## SSH and root credentials

The v1.0.0 script for dstack 0.6.x does not set root passwords or install SSH keys. In particular, it does not consume `user_config.ssh_authorized_keys`, `DSTACK_AUTHORIZED_KEYS`, `DSTACK_ROOT_PUBLIC_KEY`, or `DSTACK_ROOT_PASSWORD`. Configure SSH through the mechanism supported by the image you run; this script does not provide SSH access.

The frozen v0.0.23 script for dstack 0.5.x retains its legacy handling of SSH keys and root passwords. Those inputs are not authenticated: a host can replace `user_config` or encrypted environment values. Do not rely on these inputs when the host is not trusted. Changing the script changes the compose hash; apps governed on chain must whitelist the new compose hash before upgrading. Phala Cloud separately registers the official pre-launch script hash.
