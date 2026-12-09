"""Build the agent base image and the proxy image from the data-root build contexts."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from .docker_backend import Backend
from .models import GlobalConfig
from .paths import DataRoot
from .templates import install_defaults
from .util import NcsboxError

AGENT_REPO = "ncsbox-agent"
PROXY_REPO = "ncsbox-proxy"


def date_tag(repo: str, now: datetime | None = None) -> str:
    return f"{repo}:{(now or datetime.now()).strftime('%Y%m%d-%H%M')}"


def find_host_jlink_deb() -> list[Path]:
    """Candidate J-Link .debs matching the host install (/opt/SEGGER/JLink -> JLink_V996a)."""
    target = Path("/opt/SEGGER/JLink")
    ver = target.resolve().name.removeprefix("JLink_") if target.exists() else ""
    cands = sorted(Path.home().glob("Downloads/JLink_Linux_*_x86_64.deb"), reverse=True)
    return sorted(cands, key=lambda p: ver.lower() not in p.name.lower()) if ver else cands


class ImageBuilder:
    def __init__(self, backend: Backend, data: DataRoot) -> None:
        self.b = backend
        self.data = data

    def build_agent(self, cfg: GlobalConfig, on_log: Callable[[str], None], tag: str | None = None) -> str:
        if cfg.jlink_deb is None or not cfg.jlink_deb.is_file():
            raise NcsboxError(
                "Set the path to the SEGGER J-Link .deb in settings first",
                details="The J-Link package can't be downloaded without accepting SEGGER's license. "
                f"Candidates found: {[str(p) for p in find_host_jlink_deb()] or 'none'}",
            )
        install_defaults(self.data)
        ctx = self.data.image
        for old in ctx.glob("*.deb"):
            old.unlink()
        shutil.copy2(cfg.jlink_deb, ctx / cfg.jlink_deb.name)
        tag = tag or date_tag(AGENT_REPO)
        self.b.build_image(
            ctx,
            tag,
            {
                "AGENT_UID": str(os.getuid()),
                "AGENT_GID": str(os.getgid()),
                "JLINK_DEB": cfg.jlink_deb.name,
                "CLAUDE_VERSION": cfg.claude_version,
            },
            on_log,
        )
        return tag

    def build_proxy(self, on_log: Callable[[str], None], tag: str | None = None) -> str:
        install_defaults(self.data)
        tag = tag or date_tag(PROXY_REPO)
        self.b.build_image(self.data.proxy_image, tag, {}, on_log)
        return tag


def context_path(data: DataRoot) -> Path:
    return data.image
