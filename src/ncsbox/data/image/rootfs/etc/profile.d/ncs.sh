# ncsbox: select the active NCS version + toolchain environment.
# Sourced by login shells (profile.d) and by every non-interactive bash via
# BASH_ENV, so `ncs-use` takes effect on the next command an agent runs.
_ncsbox_state="${HOME:-/home/agent}/.ncsbox"
# Zephyr falls back to the (read-only) $ZEPHYR_BASE/.cache if ~/.cache is missing.
[ -d "${HOME:-/home/agent}/.cache" ] || mkdir -p "${HOME:-/home/agent}/.cache" 2>/dev/null
_ncsbox_v=""
[ -r "$_ncsbox_state/active_ncs" ] && read -r _ncsbox_v < "$_ncsbox_state/active_ncs"
if [ -n "$_ncsbox_v" ] && [ "${NCSBOX_ENV_ACTIVE:-}" != "$_ncsbox_v" ]; then
    # Restore the pre-NCS baseline before applying a different version.
    if [ -n "${NCSBOX_BASE_PATH:-}" ]; then
        export PATH="$NCSBOX_BASE_PATH"
    else
        export NCSBOX_BASE_PATH="$PATH"
    fi
    _ncsbox_tc=""
    [ -r "$_ncsbox_state/toolchains/$_ncsbox_v" ] && read -r _ncsbox_tc < "$_ncsbox_state/toolchains/$_ncsbox_v"
    _ncsbox_env="$_ncsbox_state/env/$_ncsbox_v"
    if [ -n "$_ncsbox_tc" ] && [ -d "/opt/ncs/toolchains/$_ncsbox_tc" ]; then
        if [ ! -s "$_ncsbox_env/env.sh" ]; then
            mkdir -p "$_ncsbox_state/env"
            /usr/local/bin/ncsbox-gen-env "/opt/ncs/toolchains/$_ncsbox_tc" "/opt/ncs/$_ncsbox_v" "$_ncsbox_env" >/dev/null
        fi
        . "$_ncsbox_env/env.sh"
        export NCSBOX_ENV_ACTIVE="$_ncsbox_v"
    else
        echo "ncsbox: no toolchain mounted for NCS $_ncsbox_v" >&2
    fi
fi
unset _ncsbox_state _ncsbox_v _ncsbox_tc _ncsbox_env
