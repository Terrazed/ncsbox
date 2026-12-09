"""Templates (CLAUDE.md, report prompt, task prompts) and Claude Code config files for a sandbox."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import jinja2

from .models import ContainerMeta, DeviceType, McpServer, PermissionMode
from .paths import ContainerDir, DataRoot
from .util import NcsboxError, atomic_write_text, write_json

log = logging.getLogger("ncsbox.templates")
HOOK_CMD = "/usr/local/bin/ncsbox-hook"
HOOK_EVENTS_TOOL = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest")
HOOK_EVENTS_PLAIN = (
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "Stop",
    "StopFailure",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "PreCompact",
)


def package_data() -> Path:
    return Path(str(resources.files("ncsbox") / "data"))


MANIFEST = ".ncsbox-defaults.json"
NEW_SUFFIX = ".ncsbox-new"


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@dataclass
class DefaultsReport:
    installed: list[Path] = field(default_factory=list)
    updated: list[Path] = field(default_factory=list)
    kept_modified: list[Path] = field(default_factory=list)  # user-edited; new default written as *.ncsbox-new


def _sync_tree(src: Path, dst: Path, rep: DefaultsReport) -> None:
    """Install/upgrade packaged defaults like dpkg conffiles: files whose content still matches what
    ncsbox installed last time are upgraded; files the user edited are kept and the new default is
    written next to them as <name>.ncsbox-new."""
    mpath = dst / MANIFEST
    try:
        manifest: dict[str, str] = json.loads(mpath.read_text())
    except (OSError, json.JSONDecodeError):
        manifest = {}
    for f in sorted(src.rglob("*")):
        if not f.is_file() or f.suffix == ".deb" or "__pycache__" in f.parts:
            continue
        rel = str(f.relative_to(src))
        target = dst / rel
        new_hash = _sha(f)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)
            rep.installed.append(target)
        else:
            cur = _sha(target)
            if cur != new_hash:
                if manifest.get(rel) == cur:  # untouched since we installed it: safe to upgrade
                    shutil.copy2(f, target)
                    rep.updated.append(target)
                else:  # edited by the user (or installed before manifests existed): keep, offer the new one
                    shutil.copy2(f, target.with_name(target.name + NEW_SUFFIX))
                    rep.kept_modified.append(target)
                    continue
        manifest[rel] = new_hash
    atomic_write_text(mpath, json.dumps(manifest, indent=1, sort_keys=True) + "\n")


def install_defaults(data: DataRoot) -> DefaultsReport:
    """Install or upgrade the packaged templates and image/proxy build contexts in the data root."""
    src = package_data()
    rep = DefaultsReport()
    for sub, dst in (("templates", data.templates), ("image", data.image), ("proxy", data.proxy_image)):
        _sync_tree(src / sub, dst, rep)
    ppk_src = src / "ppk"
    if not ppk_src.exists():  # running from a source checkout
        ppk_src = Path(__file__).resolve().parents[3] / "ppk"
    if ppk_src.exists():  # the ppk CLI is part of the image build context and not user-editable: mirror it
        shutil.rmtree(data.image / "ppk", ignore_errors=True)
        shutil.copytree(
            ppk_src, data.image / "ppk", ignore=shutil.ignore_patterns("tests", "__pycache__", "*.egg-info", ".venv")
        )
    for p in rep.kept_modified:
        log.warning("kept your modified %s; the new default is in %s%s", p, p.name, NEW_SUFFIX)
    return rep


@dataclass
class TaskTemplate:
    name: str
    title: str
    body: str
    variables: dict[str, str] = field(default_factory=dict)

    def render(self, values: dict[str, str] | None = None) -> str:
        values = values or {}
        missing = [k for k in self.variables if k not in values]
        if missing:
            raise NcsboxError(f"Task '{self.title}' needs: {', '.join(missing)}")
        return jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(self.body).render(**values)


def _frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Minimal YAML-ish front matter: `key: value` and one nested `variables:` map."""
    if not text.startswith("---\n"):
        return {}, text
    head, _, body = text[4:].partition("\n---\n")
    meta: dict[str, Any] = {}
    current: dict[str, str] | None = None
    for line in head.splitlines():
        if not line.strip():
            continue
        if line.startswith("  ") and current is not None:
            k, _, v = line.strip().partition(":")
            current[k.strip()] = v.strip().strip('"')
        else:
            k, _, v = line.partition(":")
            if v.strip():
                meta[k.strip()] = v.strip().strip('"')
                current = None
            else:
                current = meta.setdefault(k.strip(), {})
    return meta, body.lstrip("\n")


def list_tasks(data: DataRoot) -> list[TaskTemplate]:
    out = []
    for f in sorted((data.templates / "tasks").glob("*.md")):
        meta, body = _frontmatter(f.read_text())
        out.append(TaskTemplate(f.stem, str(meta.get("title", f.stem)), body, dict(meta.get("variables", {}))))
    return out


def get_task(data: DataRoot, name: str) -> TaskTemplate:
    for t in list_tasks(data):
        if t.name == name:
            return t
    raise NcsboxError(f"No task template named {name!r}")


def report_prompt(data: DataRoot) -> str:
    return (data.templates / "report_prompt.md").read_text()


MANAGED_DIR = "/etc/claude-code"  # Claude Code's managed (system-wide) memory on Linux; mounted read-only
GENERATED_HEADING = "# Sandbox instructions (ncsbox)"
APP_MARKER = "<!-- ncsbox-generated -->\n"


def render_claude_md(data: DataRoot, meta: ContainerMeta) -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(data.templates)),
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=False,
        lstrip_blocks=False,
    )
    tpl = env.get_template("CLAUDE.md.j2")
    devices = [d.model_dump(mode="json") for d in meta.devices]
    # The ticket URL is deliberately not passed: the agent must work from the pasted text only.
    ticket = meta.ticket.model_dump(mode="json", exclude={"url"}) if meta.ticket else None
    return tpl.render(
        name=meta.name,
        description=meta.description,
        sdk_versions=meta.sdk_versions,
        sdk_active=meta.sdk_active,
        sdk_mode=meta.sdk_mode.value,
        devices=devices,
        ppk_devices=[d for d in devices if d["type"] == DeviceType.PPK2.value],
        network_mode=meta.network_mode.value,
        allow_list=meta.effective_allow_list(),
        allow_destructive_hw=meta.agent.allow_destructive_hw,
        mode=meta.mode.value,
        ticket=ticket,
        mcp_servers=[m.model_dump(mode="json") for m in meta.mcp_servers],
        proxy_full=meta.proxy_mode() == "all",
        instructions_path=f"{MANAGED_DIR}/CLAUDE.md" if meta.instructions_managed else "/workspace/CLAUDE.md",
        report_prompt_path=(
            f"{MANAGED_DIR}/report_prompt.md" if meta.instructions_managed else "/workspace/.ncsbox/report_prompt.md"
        ),
    )


def write_instructions(data: DataRoot, meta: ContainerMeta, cdir: ContainerDir) -> Path:
    """Managed sandboxes: <sandbox>/instructions/{CLAUDE.md,report_prompt.md}, read-only for the agent.

    Older sandboxes: workspace/CLAUDE.md, plus app/CLAUDE.md unless the app ships its own (then it is untouched).
    """
    text = render_claude_md(data, meta)
    app_md = cdir.app / "CLAUDE.md"
    if meta.instructions_managed:
        cdir.instructions.mkdir(parents=True, exist_ok=True)
        atomic_write_text(cdir.instructions / "CLAUDE.md", text)
        atomic_write_text(cdir.instructions / "report_prompt.md", report_prompt(data))
        # Remove writable copies left from before the sandbox was recreated (never the agent's or app's own files).
        ws_md = cdir.workspace / "CLAUDE.md"
        if ws_md.exists() and ws_md.read_text().startswith(GENERATED_HEADING):
            ws_md.unlink()
        if app_md.exists() and app_md.read_text().startswith(APP_MARKER):
            app_md.unlink()
        (cdir.workspace / ".ncsbox" / "report_prompt.md").unlink(missing_ok=True)
        return cdir.instructions / "CLAUDE.md"
    atomic_write_text(cdir.workspace / "CLAUDE.md", text)
    if not app_md.exists() or app_md.read_text().startswith(APP_MARKER):
        atomic_write_text(app_md, APP_MARKER + text)
    atomic_write_text(cdir.workspace / ".ncsbox" / "report_prompt.md", report_prompt(data))
    return cdir.workspace / "CLAUDE.md"


def claude_settings(meta: ContainerMeta) -> dict[str, Any]:
    tool_hook = [{"matcher": "*", "hooks": [{"type": "command", "command": HOOK_CMD, "timeout": 5}]}]
    plain_hook = [{"hooks": [{"type": "command", "command": HOOK_CMD, "timeout": 5}]}]
    hooks: dict[str, Any] = {e: tool_hook for e in HOOK_EVENTS_TOOL}
    hooks.update({e: plain_hook for e in HOOK_EVENTS_PLAIN})
    return {
        "model": meta.agent.model,
        "alwaysThinkingEnabled": meta.agent.thinking,
        "env": {
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
        },
        "hooks": hooks,
    }


def claude_state(
    existing: dict[str, Any] | None,
    permission: PermissionMode,
    mcp: list[McpServer] | None = None,
    previous_mcp: list[str] | None = None,
) -> dict[str, Any]:
    """~/.claude.json keys that skip the first-run wizard (verified with Claude Code 2.1.326), plus the
    user-scope `mcpServers` (top-level key, verified round 2). Servers ncsbox manages are replaced; servers it
    managed before but no longer does are removed; anything else (e.g. added by the agent) is kept."""
    st = dict(existing or {})
    servers = dict(st.get("mcpServers") or {})
    for name in previous_mcp or []:
        servers.pop(name, None)
    for m in mcp or []:
        servers[m.name] = {"type": "http", "url": m.url}
    if servers or "mcpServers" in st:
        st["mcpServers"] = servers
    st["hasCompletedOnboarding"] = True
    st.setdefault("theme", "dark")
    if permission is PermissionMode.BYPASS:
        st["bypassPermissionsModeAccepted"] = True
    projects = st.setdefault("projects", {})
    for p in ("/workspace", "/workspace/app"):
        projects.setdefault(p, {}).update({"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True})
    return st


def write_claude_config(meta: ContainerMeta, cdir: ContainerDir, previous_mcp: list[str] | None = None) -> None:
    write_json(cdir.claude_dir / "settings.json", claude_settings(meta))
    state_path = cdir.home / ".claude.json"
    existing = json.loads(state_path.read_text()) if state_path.exists() else None
    write_json(state_path, claude_state(existing, meta.agent.permission_mode, meta.mcp_servers, previous_mcp))


def write_ncs_state(meta: ContainerMeta, cdir: ContainerDir, toolchains: dict[str, str]) -> None:
    """home/.ncsbox/active_ncs + toolchains/<ver> (read by /etc/profile.d/ncs.sh). Clears the env cache."""
    st = cdir.state
    (st / "toolchains").mkdir(parents=True, exist_ok=True)
    atomic_write_text(st / "active_ncs", meta.sdk_active + "\n")
    for f in (st / "toolchains").iterdir():
        f.unlink()
    for v, tid in toolchains.items():
        atomic_write_text(st / "toolchains" / v, tid + "\n")
    shutil.rmtree(st / "env", ignore_errors=True)  # regenerate shims (toolchain set may have changed)
    (cdir.home / ".cache").mkdir(parents=True, exist_ok=True)  # Zephyr falls back to $ZEPHYR_BASE/.cache otherwise
