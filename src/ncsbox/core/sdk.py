"""SDK library: discover existing NCS installs, copy them (never modify the source), index them.

Source layout (nRF Connect for Desktop / nrfutil toolchain-manager):
    <root>/vX.Y.Z/.west/config      west workspaces (also custom names like `main`, `v3.2.99-DECT`)
    <root>/vX.Y.Z/nrf/VERSION       "VERSION_MAJOR = 3" ... lines
    <root>/toolchains/toolchains.json
        [ {"schema": 1, "toolchains": [ {"identifier": {"bundle_id": "197d1ad490"} | {"ncs_version": "v2.9.1"},
                                          "ncs_versions": ["v3.4.2"]}, ... ]} ]
    <root>/toolchains/<bundle_id | ncs_version>/   bundle dir with environment.json
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .models import ContainerMeta, LibraryIndex, SdkVersion, ToolchainEntry
from .paths import DataRoot
from .util import CancelToken, NcsboxError, Progress, ProgressFn, load_model, no_progress, save_model

_VER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")


def parse_version(s: str) -> tuple[int, int, int] | None:
    m = _VER_RE.match(s)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def read_nrf_version(ws: Path) -> str | None:
    """Read nrf/VERSION → 'v3.4.99'."""
    p = ws / "nrf" / "VERSION"
    try:
        kv = dict(
            (k.strip(), v.strip())
            for k, _, v in (line.partition("=") for line in p.read_text().splitlines())
            if k.strip()
        )
        return f"v{kv['VERSION_MAJOR']}.{kv['VERSION_MINOR']}.{kv['PATCHLEVEL']}"
    except (OSError, KeyError):
        return None


@dataclass
class ToolchainInfo:
    id: str
    path: Path
    ncs_versions: list[str]


@dataclass
class DetectedSdk:
    name: str  # workspace directory name (= library version key)
    path: Path
    nrf_version: str | None
    toolchain: ToolchainInfo | None
    toolchain_exact: bool  # True: listed in toolchains.json; False: suggested, user must confirm
    in_library: bool = False


def read_toolchains(root: Path) -> list[ToolchainInfo]:
    tdir = root / "toolchains"
    idx = tdir / "toolchains.json"
    if not idx.exists():
        return []
    data = json.loads(idx.read_text())
    blocks = data if isinstance(data, list) else [data]
    out = []
    for block in blocks:
        for t in block.get("toolchains", []):
            ident = t.get("identifier", {})
            tid = ident.get("bundle_id") or ident.get("ncs_version")
            if tid and (tdir / tid / "environment.json").exists():
                out.append(ToolchainInfo(tid, tdir / tid, list(t.get("ncs_versions", []))))
    return out


def suggest_toolchain(version: str | None, toolchains: list[ToolchainInfo]) -> ToolchainInfo | None:
    """Closest toolchain not newer than `version` (same major.minor preferred), else the newest."""
    v = parse_version(version or "")
    if not toolchains:
        return None
    cands = [(pv, t) for t in toolchains for s in t.ncs_versions if (pv := parse_version(s))]
    if v is None or not cands:
        return max(cands, key=lambda c: c[0])[1] if cands else toolchains[-1]
    older = [c for c in cands if c[0] <= v]
    if not older:  # older than every toolchain: the closest one is the oldest
        return min(cands, key=lambda c: c[0])[1]
    same_minor = [c for c in older if c[0][:2] == v[:2]]
    return max(same_minor or older, key=lambda c: c[0])[1]


def scan_install(root: Path) -> list[DetectedSdk]:
    toolchains = read_toolchains(root)
    by_version = {v: t for t in toolchains for v in t.ncs_versions}
    out = []
    for ws in sorted(p for p in root.iterdir() if (p / ".west" / "config").exists()):
        nrfv = read_nrf_version(ws)
        tc = by_version.get(ws.name)
        exact = tc is not None
        if tc is None:
            tc = suggest_toolchain(nrfv, toolchains)
        out.append(DetectedSdk(ws.name, ws, nrfv, tc, exact))
    return out


def du_bytes(path: Path) -> int:
    r = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True)
    return int(r.stdout.split()[0]) if r.returncode == 0 and r.stdout else 0


_PROGRESS2 = re.compile(r"^\s*([\d,]+)\s+(\d+)%")


def rsync_copy(src: Path, dst: Path, progress: ProgressFn, cancel: CancelToken, label: str) -> None:
    """Copy src/ → dst/ via a `.partial` dir (resumable), then rename. Never writes to src."""
    partial = dst.with_name(dst.name + ".partial")
    partial.mkdir(parents=True, exist_ok=True)
    cmd = ["rsync", "-a", "--delete", "--info=progress2", "--no-inc-recursive", f"{src}/", f"{partial}/"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    assert proc.stdout is not None
    buf = ""
    while True:
        ch = proc.stdout.read(1)
        if not ch:
            break
        if ch in "\r\n":
            if m := _PROGRESS2.match(buf):
                progress(Progress(label, int(m.group(2)) / 100, buf.strip()))
            buf = ""
        else:
            buf += ch
        if cancel.cancelled:
            proc.terminate()
            proc.wait()
            cancel.check()
    rc = proc.wait()
    if rc != 0:
        raise NcsboxError(f"Copy failed: {src}", details=proc.stderr.read() if proc.stderr else "")
    if dst.exists():
        shutil.rmtree(dst)
    partial.rename(dst)


class SdkLibrary:
    def __init__(self, data: DataRoot) -> None:
        self.data = data

    def index(self) -> LibraryIndex:
        p = self.data.library_index
        return load_model(p, LibraryIndex) if p.exists() else LibraryIndex()

    def _save(self, idx: LibraryIndex) -> None:
        save_model(self.data.library_index, idx)

    def scan(self, roots: list[Path]) -> list[DetectedSdk]:
        idx = self.index()
        out = []
        for r in roots:
            if r.is_dir():
                for d in scan_install(r):
                    d.in_library = d.name in idx.versions
                    out.append(d)
        return out

    def ncs_path(self, version: str) -> Path:
        return self.data.ncs / version

    def toolchain_path(self, tid: str) -> Path:
        return self.data.toolchains / tid

    def import_sdk(
        self,
        sdk: DetectedSdk,
        toolchain: ToolchainInfo,
        confirmed: bool,
        progress: ProgressFn = no_progress,
        cancel: CancelToken | None = None,
    ) -> SdkVersion:
        """Copy workspace + toolchain (toolchain once, shared by versions)."""
        cancel = cancel or CancelToken()
        if not sdk.toolchain_exact and not confirmed:
            raise NcsboxError(f"Toolchain for {sdk.name} was guessed ({toolchain.id}); confirm it before importing")
        idx = self.index()
        if toolchain.id not in idx.toolchains:
            rsync_copy(toolchain.path, self.toolchain_path(toolchain.id), progress, cancel, f"toolchain {toolchain.id}")
            idx.toolchains[toolchain.id] = ToolchainEntry(
                id=toolchain.id, source_path=toolchain.path, size_bytes=du_bytes(self.toolchain_path(toolchain.id))
            )
            self._save(idx)
        rsync_copy(sdk.path, self.ncs_path(sdk.name), progress, cancel, f"NCS {sdk.name}")
        v = SdkVersion(
            version=sdk.name,
            toolchain_id=toolchain.id,
            source_path=sdk.path,
            size_bytes=du_bytes(self.ncs_path(sdk.name)),
            toolchain_confirmed=True,
        )
        idx = self.index()
        idx.versions[sdk.name] = v
        self._save(idx)
        return v

    def usage(self, metas: list[ContainerMeta]) -> dict[str, list[str]]:
        """version → container names using it."""
        out: dict[str, list[str]] = {v: [] for v in self.index().versions}
        for m in metas:
            for v in m.sdk_versions:
                out.setdefault(v, []).append(m.name)
        return out

    def delete(self, version: str, metas: list[ContainerMeta]) -> None:
        users = self.usage(metas).get(version, [])
        if users:
            raise NcsboxError(f"NCS {version} is used by: {', '.join(users)}")
        idx = self.index()
        v = idx.versions.pop(version, None)
        if v is None:
            raise NcsboxError(f"NCS {version} is not in the library")
        shutil.rmtree(self.ncs_path(version), ignore_errors=True)
        if not any(o.toolchain_id == v.toolchain_id for o in idx.versions.values()):
            idx.toolchains.pop(v.toolchain_id, None)
            shutil.rmtree(self.toolchain_path(v.toolchain_id), ignore_errors=True)
        self._save(idx)

    def require(self, versions: list[str]) -> dict[str, SdkVersion]:
        idx = self.index()
        missing = [v for v in versions if v not in idx.versions]
        if missing:
            raise NcsboxError(f"NCS version(s) not in the library: {', '.join(missing)}")
        return {v: idx.versions[v] for v in versions}
