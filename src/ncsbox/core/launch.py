"""Launch host programs: terminal emulators, file manager, VS Code."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .paths import DockerNames
from .util import NcsboxError

TERMINALS: dict[str, list[str]] = {
    # prefix before the command argv
    "gnome-terminal": ["gnome-terminal", "--"],
    "ptyxis": ["ptyxis", "--new-window", "--"],
    "konsole": ["konsole", "-e"],
    "xterm": ["xterm", "-e"],
    "kitty": ["kitty"],
    "alacritty": ["alacritty", "-e"],
}


def available_terminals() -> list[str]:
    return [t for t in TERMINALS if shutil.which(t)]


def terminal_argv(terminal: str, argv: list[str], title: str = "") -> list[str]:
    if terminal not in TERMINALS:
        raise NcsboxError(f"Unsupported terminal emulator {terminal!r}", details=f"Supported: {', '.join(TERMINALS)}")
    prefix = list(TERMINALS[terminal])
    if title and terminal == "gnome-terminal":
        prefix[1:1] = ["--title", title]
    return [*prefix, *argv]


def sandbox_shell_argv(name: str, mode: str) -> list[str]:
    """mode: watch (agent tmux) | shell (bash as agent) | root (bash as root)."""
    c = DockerNames(name).container
    if mode == "watch":
        return ["docker", "exec", "-it", "-u", "agent", c, "tmux", "-L", "ncsbox", "attach", "-t", "agent"]
    user = "root" if mode == "root" else "agent"
    return ["docker", "exec", "-it", "-u", user, "-w", "/workspace", c, "bash", "-l"]


def picocom_argv(name: str, port: str, baud: int = 115200) -> list[str]:
    return ["docker", "exec", "-it", "-u", "agent", DockerNames(name).container, "picocom", "-b", str(baud), port]


def spawn(argv: list[str]) -> None:
    if not shutil.which(argv[0]):
        raise NcsboxError(f"{argv[0]} is not installed")
    subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_terminal(terminal: str, argv: list[str], title: str = "") -> None:
    spawn(terminal_argv(terminal, argv, title))


def open_folder(path: Path) -> None:
    spawn(["xdg-open", str(path)])


def open_vscode(path: Path) -> None:
    spawn(["code", str(path)])


def mcp_login_argv(name: str, servers: list[str]) -> list[str]:
    """Interactive MCP OAuth login inside the sandbox (no browser in the container): Claude Code prints the
    authorize URL; the user signs in on the desktop and pastes the redirect URL back (docs/spikes.md, round 2)."""
    import shlex

    steps = " ; ".join(f"echo; echo '=== {s} ==='; claude mcp login {shlex.quote(s)} --no-browser" for s in servers)
    help_text = (
        "Sign in for each MCP server: open the URL in your browser and log in. The browser then fails to "
        "load a localhost page; that is expected. Copy that page's full URL from the address bar and paste "
        "it here."
    )
    script = (
        f"echo {shlex.quote(help_text)}; {steps}; echo; claude mcp list 2>&1 | tail -n +2; echo; "
        "read -r -p 'Done. A waiting agent starts by itself once every server is connected. If the agent was "
        "already running, restart it in ncsbox so it reconnects. Press Enter to close. ' _"
    )
    return [
        "docker",
        "exec",
        "-it",
        "-u",
        "agent",
        "-w",
        "/workspace",
        DockerNames(name).container,
        "bash",
        "-lc",
        script,
    ]
