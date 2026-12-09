#!/bin/bash
# Spike: (re)create the hardened sandbox container exactly as phase 2 will.
# Usage: run-container.sh [extra docker run args...]
set -euo pipefail
cd "$(dirname "$0")"; R=$PWD/run
docker rm -f ncsbox-spike >/dev/null 2>&1 || true
docker run -d --name ncsbox-spike --hostname spike --label ncsbox=1 --label ncsbox.name=spike \
  --user agent --security-opt no-new-privileges --cap-drop ALL --cap-add MKNOD --cap-add CHOWN \
  --device-cgroup-rule 'c 189:* rmw' --device-cgroup-rule 'c 166:* rmw' --device-cgroup-rule 'c 188:* rmw' \
  --cpus 4 --memory 8g --pids-limit 4096 --network ncsbox-spike \
  -e HTTPS_PROXY=http://ncsbox-spike-proxy:3128 -e HTTP_PROXY=http://ncsbox-spike-proxy:3128 \
  -e NO_PROXY=localhost,127.0.0.1 \
  -v "$R/workspace:/workspace" -v "$R/home:/home/agent" \
  -v "$HOME/ncs/v3.4.2:/opt/ncs/v3.4.2:ro" -v "$HOME/ncs/toolchains/197d1ad490:/opt/ncs/toolchains/197d1ad490:ro" \
  -v "$HOME/ncs/v3.4.1:/opt/ncs/v3.4.1:ro" -v "$HOME/ncs/toolchains/8285d8ad56:/opt/ncs/toolchains/8285d8ad56:ro" \
  "$@" ncsbox-agent:spike
