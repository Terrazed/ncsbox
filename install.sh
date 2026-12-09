#!/usr/bin/env bash
# Install ncsbox for the current user (no root):
#   venv      ${XDG_DATA_HOME:-~/.local/share}/ncsbox/venv
#   commands  ~/.local/bin/ncsbox, ~/.local/bin/ncsbox-gui
#   desktop   ~/.local/share/applications/ncsbox.desktop + icon
#
# Usage: ./install.sh [--no-gui] [--uninstall]
# Uses uv if available, else python3 -m venv + pip. Re-running upgrades in place.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
PREFIX="$DATA_HOME/ncsbox"
VENV="$PREFIX/venv"
BIN="$HOME/.local/bin"
APPS="$DATA_HOME/applications"
ICONS="$DATA_HOME/icons/hicolor/scalable/apps"
WITH_GUI=1

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

uninstall() {
    say "Removing ncsbox program files (your data in ~/NcsSandbox is NOT touched)"
    rm -f "$BIN/ncsbox" "$BIN/ncsbox-gui" "$APPS/ncsbox.desktop" "$ICONS/ncsbox.svg"
    rm -rf "$VENV"
    rmdir "$PREFIX" 2>/dev/null || true
    command -v update-desktop-database >/dev/null && update-desktop-database -q "$APPS" 2>/dev/null || true
    say "Done. Docker images (ncsbox-agent:*, ncsbox-proxy:*) and the keyring entry are left in place;"
    say "remove them with: docker image rm \$(docker images -q 'ncsbox-*')   and   keyring del ncsbox <name>"
    exit 0
}

for arg in "$@"; do
    case "$arg" in
        --uninstall) uninstall ;;
        --no-gui) WITH_GUI=0 ;;
        -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
        *) die "unknown option: $arg" ;;
    esac
done

[ -f "$SRC/pyproject.toml" ] || die "run this script from the ncsbox source tree"
command -v docker >/dev/null || say "warning: docker is not installed (ncsbox needs Docker Engine)"
command -v rsync >/dev/null || say "warning: rsync is not installed (needed to import SDKs)"
command -v git >/dev/null || die "git is required"

EXTRA=""
[ "$WITH_GUI" = 1 ] && EXTRA="[gui]"
mkdir -p "$PREFIX" "$BIN"

if command -v uv >/dev/null; then
    say "Creating venv with uv: $VENV"
    uv venv -q --allow-existing --python ">=3.12" "$VENV"
    say "Installing ncsbox$EXTRA"
    uv pip install -q --python "$VENV/bin/python" --reinstall-package ncsbox "$SRC$EXTRA"
else
    PY="$(command -v python3.12 || command -v python3 || true)"
    [ -n "$PY" ] || die "python3 (>= 3.12) is required"
    "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || die "python >= 3.12 is required ($PY is older)"
    say "Creating venv with $PY: $VENV"
    "$PY" -m venv "$VENV"
    say "Installing ncsbox$EXTRA"
    "$VENV/bin/pip" install -q --upgrade pip
    "$VENV/bin/pip" install -q --force-reinstall --no-deps "$SRC" && "$VENV/bin/pip" install -q "$SRC$EXTRA"
fi

ln -sfn "$VENV/bin/ncsbox" "$BIN/ncsbox"
if [ "$WITH_GUI" = 1 ]; then
    ln -sfn "$VENV/bin/ncsbox-gui" "$BIN/ncsbox-gui"
    DATA="$("$VENV/bin/python" -c 'from ncsbox.core.templates import package_data; print(package_data())')"
    mkdir -p "$APPS" "$ICONS"
    install -m 0644 "$DATA/ncsbox.svg" "$ICONS/ncsbox.svg"
    sed "s|@EXEC@|$BIN/ncsbox-gui|" "$DATA/ncsbox.desktop" > "$APPS/ncsbox.desktop"
    chmod 0644 "$APPS/ncsbox.desktop"
    command -v desktop-file-validate >/dev/null && desktop-file-validate "$APPS/ncsbox.desktop" || true
    command -v update-desktop-database >/dev/null && update-desktop-database -q "$APPS" 2>/dev/null || true
    command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t "$DATA_HOME/icons/hicolor" 2>/dev/null || true
    say "Desktop entry: $APPS/ncsbox.desktop"
fi

case ":$PATH:" in *":$BIN:"*) ;; *) say "note: add $BIN to your PATH";; esac
say "Installed: $("$VENV/bin/ncsbox" --help >/dev/null && echo "ncsbox $("$VENV/bin/python" -c 'import ncsbox; print(ncsbox.__version__)')")"
say "Next: ncsbox doctor"
