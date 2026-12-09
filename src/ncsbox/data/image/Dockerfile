# ncsbox agent base image.
#
# Build args:
#   AGENT_UID / AGENT_GID  host user's ids (files in bind mounts stay owned by the host user)
#   JLINK_DEB              file name of the SEGGER J-Link .deb placed in the build context
#   CLAUDE_VERSION         "stable", "latest" or an exact version like 2.3.4
#
# Note: /home/agent is bind-mounted at runtime, so NOTHING may be installed
# there at build time — tools live under /opt and /usr/local.
FROM ubuntu:24.04

ARG AGENT_UID=1000
ARG AGENT_GID=1000
ARG JLINK_DEB=JLink.deb
ARG CLAUDE_VERSION=stable

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    NRFUTIL_HOME=/opt/nrfutil

RUN apt-get update && apt-get install -y --no-install-recommends \
        git python3 python3-venv python3-pip tmux curl ca-certificates \
        minicom picocom python3-serial usbutils libudev1 libusb-1.0-0 \
        jq ripgrep less nano tini psmisc lsof file xz-utils zstd \
    && rm -rf /var/lib/apt/lists/*

# SEGGER J-Link. Its postinst calls udevadm and fails without it; we don't
# want udev in the image, so shim udevadm for the duration of the install.
COPY ${JLINK_DEB} /tmp/jlink.deb
RUN printf '#!/bin/sh\nexit 0\n' > /usr/bin/udevadm && chmod +x /usr/bin/udevadm \
    && apt-get update && apt-get install -y --no-install-recommends /tmp/jlink.deb \
    && rm -f /usr/bin/udevadm /tmp/jlink.deb && rm -rf /var/lib/apt/lists/*

# nrfutil + device / toolchain-manager commands, installed system-wide.
RUN curl -fsSL -o /usr/local/bin/nrfutil \
        https://files.nordicsemi.com/artifactory/swtools/external/nrfutil/executables/x86_64-unknown-linux-gnu/nrfutil \
    && chmod 0755 /usr/local/bin/nrfutil \
    && nrfutil install device toolchain-manager \
    && nrfutil --version && nrfutil list \
    && rm -rf /opt/nrfutil/logs/* /opt/nrfutil/tmp/* && chmod 1777 /opt/nrfutil/logs /opt/nrfutil/tmp

# Claude Code native binary, checksum-verified, outside $HOME.
RUN set -eu; base=https://downloads.claude.ai/claude-code-releases; \
    v="${CLAUDE_VERSION}"; case "$v" in stable|latest) v=$(curl -fsSL "$base/$v");; esac; \
    sum=$(curl -fsSL "$base/$v/manifest.json" | jq -r '.platforms["linux-x64"].checksum'); \
    mkdir -p /opt/claude && curl -fsSL -o /opt/claude/claude "$base/$v/linux-x64/claude"; \
    echo "$sum  /opt/claude/claude" | sha256sum -c -; chmod 0755 /opt/claude/claude; \
    ln -s /opt/claude/claude /usr/local/bin/claude; echo "$v" > /opt/claude/VERSION; claude --version

# Tools venv (separate from the NCS toolchain python).
RUN python3 -m venv /opt/ncsbox-tools \
    && /opt/ncsbox-tools/bin/pip install --no-cache-dir ppk2-api pyserial numpy pandas matplotlib scipy \
    && printf '#!/bin/sh\nexec /opt/ncsbox-tools/bin/python "$@"\n' > /usr/local/bin/python-tools
# (a symlink would not work: python locates pyvenv.cfg relative to argv[0])

# ppk CLI (this repo's ppk/ package) into the tools venv; only `ppk` goes on PATH.
COPY ppk /tmp/ppk
RUN /opt/ncsbox-tools/bin/pip install --no-cache-dir /tmp/ppk && rm -rf /tmp/ppk \
    && ln -s /opt/ncsbox-tools/bin/ppk /usr/local/bin/ppk

# Agent user with host uid/gid. -l: no lastlog/faillog entry (huge sparse file with big UIDs).
RUN (getent group "${AGENT_GID}" >/dev/null || groupadd -g "${AGENT_GID}" agent) \
    && useradd -l -m -u "${AGENT_UID}" -g "${AGENT_GID}" -s /bin/bash agent \
    && mkdir -p /workspace /opt/ncs/toolchains /dev/dk /dev/ppk /dev/serial-dev \
    && chown agent:"${AGENT_GID}" /workspace

COPY rootfs/ /
RUN chmod 0755 /usr/local/bin/* && chmod 0644 /etc/profile.d/ncs.sh

ENV BASH_ENV=/etc/profile.d/ncs.sh \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    PYTHONDONTWRITEBYTECODE=1

USER agent
WORKDIR /workspace
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["sleep", "infinity"]
