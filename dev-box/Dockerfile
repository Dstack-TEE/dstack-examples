# Debian trixie matches the dstack 0.6 guest OS userland. Keep this digest
# aligned with dev-box/README.md; do not replace it with a mutable tag.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

# One immutable Debian snapshot supplies every suite, including security and
# backports. HTTP is used only for transport; APT still verifies signed Release
# metadata using the keyring already in the pinned base image.
ARG DEBIAN_SNAPSHOT=20261205T000000Z
ARG SOURCE_DATE_EPOCH=0
RUN rm -f /etc/apt/sources.list /etc/apt/sources.list.d/* && \
    printf '%s\n' \
      "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}/ trixie main" \
      "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}/ trixie-updates main" \
      "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}/ trixie-security main" \
      "deb [check-valid-until=no] http://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}/ trixie-backports main" \
      > /etc/apt/sources.list && \
    apt-get -o APT::Update::Error-Mode=any update && \
    apt-get install -y --no-install-recommends \
        openssh-server=1:10.6p2-1~bpo13+1 \
        openssh-sftp-server=1:10.6p2-1~bpo13+1 \
        openssh-client=1:10.6p2-1~bpo13+1 \
        openssh-common=1:10.6p2-1~bpo13+1 \
        go-mmproxy=2.2.1-2+b3 \
        systemd-standalone-sysusers \
        rsync bash-completion ca-certificates curl dnsutils file gdb git htop \
        iproute2 iptables iputils-ping jq less lsof procps psmisc python3 strace \
        tcpdump tmux util-linux vim wireguard-tools docker-cli docker-compose && \
    # Clamp newly created accounts' last-change day to the snapshot day.
    # Day zero would force a password change at the next login.
    snapshot_day=$(( $(date -ud "${DEBIAN_SNAPSHOT%%T*}" +%s) / 86400 )) && \
    awk -F: -v day="$snapshot_day" 'BEGIN { OFS=":" } $3 > day { $3=day } { print }' /etc/shadow > /tmp/shadow && \
    cat /tmp/shadow > /etc/shadow && \
    rm -f /etc/shadow- /etc/gshadow- /etc/passwd- /etc/group- && \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/* /var/cache/debconf/* \
      /var/cache/ldconfig/aux-cache /var/log/* /tmp/* /var/tmp/* \
      /root/.cache /etc/ssh/ssh_host_* && \
    : > /etc/machine-id
COPY sshd_config /etc/ssh/sshd_config
COPY motd /etc/motd
COPY --chmod=755 host-shell /usr/local/bin/host-shell
COPY --chmod=755 entrypoint.sh /usr/local/bin/entrypoint
COPY --chmod=755 run-ssh-gateway.sh /usr/local/sbin/run-ssh-gateway.sh
ENTRYPOINT ["/usr/local/bin/entrypoint"]
