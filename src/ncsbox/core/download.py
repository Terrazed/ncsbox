"""Download a new NCS version into the library, inside a temporary container with internet access.

The container runs the agent image (which has nrfutil + toolchain-manager) as the host user with a
staging folder mounted at /dl:
    nrfutil toolchain-manager install --ncs-version V --install-dir /dl     → /dl/toolchains/<id>
    nrfutil toolchain-manager launch ... -- west init -m sdk-nrf --mr V; west update   → /dl/V
On success the results are *moved* (same filesystem, no second copy) into sdks/ncs/V and
sdks/toolchains/<id>. Nothing on the host outside the data root is touched.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
from pathlib import Path

from .docker_backend import Backend, ContainerSpec, Mount
from .models import SdkVersion, ToolchainEntry
from .paths import LABEL, LABEL_NAME, LABEL_ROLE
from .sdk import SdkLibrary, du_bytes, read_toolchains
from .util import CancelToken, NcsboxError, Progress, ProgressFn, no_progress

SDK_NRF = "https://github.com/nrfconnect/sdk-nrf"
VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+(-[A-Za-z0-9.]+)?$")
_PCT = re.compile(r"(\d{1,3})(?:\.\d+)?\s?%")


def _container_name(version: str) -> str:
    return "ncsbox-download-" + re.sub(r"[^a-z0-9-]", "-", version.lower())


def available_versions(backend: Backend, image: str) -> list[str]:
    """NCS versions the toolchain index offers (newest first), via a throwaway container."""
    name = "ncsbox-download-search"
    backend.remove(name)
    backend.create_container(
        ContainerSpec(
            name=name,
            image=image,
            hostname="ncsbox-download",
            network="bridge",
            user="agent",
            labels={LABEL: "1", LABEL_NAME: "-", LABEL_ROLE: "download"},
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            command=["nrfutil", "toolchain-manager", "search", "--json"],
        )
    )
    try:
        backend.start(name)
        out = "\n".join(backend.follow_logs(name))
        backend.wait(name)
    finally:
        backend.remove(name)
    versions: list[str] = []
    for line in out.splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        data = obj.get("data", obj) if isinstance(obj, dict) else obj
        # observed (toolchain-manager 0.15.0): {"type":"info","data":{"ncs_versions":["v3.4.2", ...]}}
        items = (data.get("ncs_versions") or data.get("toolchains") or []) if isinstance(data, dict) else data
        for t in items if isinstance(items, list) else []:
            v = t if isinstance(t, str) else (t.get("ncs_version") if isinstance(t, dict) else None)
            if isinstance(v, str) and VERSION_RE.match(v):
                versions.append(v)
    if not versions:  # fall back to the human-readable table
        versions = [m.group(0) for m in re.finditer(r"^v\d+\.\d+\.\d+\S*", out, re.M)]
    return list(dict.fromkeys(versions))


def download_script(version: str, shallow: bool) -> str:
    v = shlex.quote(version)
    update = "west update --narrow -o=--depth=1" if shallow else "west update"
    inner = (
        f"set -e; cd /dl; rm -rf {v}; west init -m {SDK_NRF} --mr {v} {v}; cd {v}; {update}; "
        "west zephyr-export >/dev/null 2>&1 || true"
    )
    return (
        "set -eu\n"
        f"echo '[ncsbox] installing toolchain for {version}'\n"
        f"nrfutil toolchain-manager install --ncs-version {v} --install-dir /dl --skip-cmake-registration\n"
        f"echo '[ncsbox] fetching the west workspace'\n"
        f"nrfutil toolchain-manager launch --ncs-version {v} --install-dir /dl -- bash -c {shlex.quote(inner)}\n"
        "echo '[ncsbox] done'\n"
    )


def download_ncs(
    sb_library: SdkLibrary,
    backend: Backend,
    image: str,
    version: str,
    shallow: bool = False,
    progress: ProgressFn = no_progress,
    cancel: CancelToken | None = None,
) -> SdkVersion:
    cancel = cancel or CancelToken()
    if not VERSION_RE.match(version):
        raise NcsboxError(f"Not an NCS version: {version!r}")
    idx = sb_library.index()
    if version in idx.versions:
        raise NcsboxError(f"NCS {version} is already in the library")
    data = sb_library.data
    staging = data.sdks / f".download-{version}"
    staging.mkdir(parents=True, exist_ok=True)
    name = _container_name(version)
    backend.remove(name)
    backend.create_container(
        ContainerSpec(
            name=name,
            image=image,
            hostname="ncsbox-download",
            network="bridge",
            user="agent",
            labels={LABEL: "1", LABEL_NAME: "-", LABEL_ROLE: "download"},
            mounts=[Mount(staging, "/dl")],
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            command=["bash", "-c", download_script(version, shallow)],
        )
    )
    phase, frac = "Installing toolchain", 0.0
    tail: list[str] = []
    try:
        backend.start(name)
        for line in backend.follow_logs(name):
            tail = [*tail, line][-40:]
            if "[ncsbox] fetching" in line:
                phase, frac = "Fetching west workspace", 0.35
            elif "=== updating" in line:  # west update prints one header per project
                frac = min(0.95, frac + 0.005)
            elif phase.startswith("Installing") and (m := _PCT.search(line)):
                frac = min(0.34, int(m.group(1)) / 100 * 0.34)
            progress(Progress(f"{phase} ({version})", frac, line[-120:]))
            if cancel.cancelled:
                backend.remove(name)
                cancel.check()
        rc = backend.wait(name)
        if rc != 0:
            raise NcsboxError(f"Downloading NCS {version} failed (exit {rc})", details="\n".join(tail))
        progress(Progress("Adding to the library", 0.97))
        ws = staging / version
        if not (ws / ".west" / "config").exists():
            raise NcsboxError(f"Download of {version} produced no west workspace", details="\n".join(tail))
        tcs = [t for t in read_toolchains(staging) if version in t.ncs_versions] or read_toolchains(staging)
        if not tcs:
            raise NcsboxError(f"No toolchain found after installing {version}", details="\n".join(tail))
        tc = tcs[0]
        idx = sb_library.index()
        if tc.id not in idx.toolchains:
            dst_tc = sb_library.toolchain_path(tc.id)
            shutil.rmtree(dst_tc, ignore_errors=True)
            tc.path.rename(dst_tc)
            idx.toolchains[tc.id] = ToolchainEntry(
                id=tc.id, source_path=Path(f"download:{version}"), size_bytes=du_bytes(dst_tc)
            )
        dst = sb_library.ncs_path(version)
        shutil.rmtree(dst, ignore_errors=True)
        ws.rename(dst)
        v = SdkVersion(
            version=version,
            toolchain_id=tc.id,
            source_path=Path(f"download:{SDK_NRF}@{version}"),
            size_bytes=du_bytes(dst),
        )
        idx.versions[version] = v
        from .util import save_model

        save_model(data.library_index, idx)
        progress(Progress("Done", 1.0))
        return v
    finally:
        backend.remove(name)
        if not cancel.cancelled:
            shutil.rmtree(staging, ignore_errors=True)  # on cancel keep it: a retry reuses the toolchain
