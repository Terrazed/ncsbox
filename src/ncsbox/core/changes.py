"""Changes made in workspace/app relative to the imported baseline (git tag ncsbox-baseline).

Read-only: untracked files are included via intent-to-add on a *throwaway copy* of the
index, so the agent's own git state is never touched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

BASELINE = "ncsbox-baseline"
BUILD_PATTERNS = ("build", "build-*", "build_*", "__pycache__", ".cache")


def exclude_pathspecs(patterns: tuple[str, ...] | list[str] = BUILD_PATTERNS) -> list[str]:
    """Pathspecs that keep build output out of diffs (top level and nested)."""
    out = []
    for p in patterns:
        out += [f":(exclude,glob){p}/**", f":(exclude,glob)**/{p}/**"]
    return out


GIT_ID = ["-c", "user.name=ncsbox", "-c", "user.email=ncsbox@localhost", "-c", "core.quotepath=off"]


@dataclass
class ChangedFile:
    status: str  # A, M, D, R, ...
    path: str
    added: int | None = None  # None for binary
    removed: int | None = None


@contextmanager
def _scratch_index(app: Path) -> Iterator[dict[str, str]]:
    with tempfile.TemporaryDirectory() as td:
        idx = Path(td) / "index"
        real = app / ".git" / "index"
        if real.exists():
            shutil.copy2(real, idx)
        env = {**os.environ, "GIT_INDEX_FILE": str(idx)}
        subprocess.run(
            ["git", *GIT_ID, "add", "-N", "--", ".", *exclude_pathspecs()], cwd=app, env=env, capture_output=True
        )
        yield env


def _git(app: Path, env: dict[str, str], *args: str) -> str:
    r = subprocess.run(["git", *GIT_ID, *args], cwd=app, env=env, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def has_baseline(app: Path) -> bool:
    return (app / ".git").exists() and subprocess.run(
        ["git", "rev-parse", "-q", "--verify", f"{BASELINE}^{{commit}}"], cwd=app, capture_output=True
    ).returncode == 0


def changed_files(app: Path) -> list[ChangedFile]:
    if not has_baseline(app):
        return []
    with _scratch_index(app) as env:
        names = _git(app, env, "diff", "--name-status", "-M", BASELINE, "--", ".", *exclude_pathspecs())
        nums = _git(app, env, "diff", "--numstat", "-M", BASELINE, "--", ".", *exclude_pathspecs())
    stats: dict[str, tuple[int | None, int | None]] = {}
    for line in nums.splitlines():
        add_s, rem_s, *rest = line.split("\t")
        stats[rest[-1]] = (int(add_s) if add_s.isdigit() else None, int(rem_s) if rem_s.isdigit() else None)
    out = []
    for line in names.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status, path = parts[0][0], parts[-1]
        added, removed = stats.get(path, (None, None))
        out.append(ChangedFile(status, path, added, removed))
    return out


def file_diff(app: Path, path: str) -> str:
    with _scratch_index(app) as env:
        return _git(app, env, "diff", "-M", BASELINE, "--", path)


def commits_since_baseline(app: Path) -> list[str]:
    if not has_baseline(app):
        return []
    out = subprocess.run(
        ["git", "log", "--oneline", "--all", f"^{BASELINE}"], cwd=app, capture_output=True, text=True
    ).stdout
    return out.splitlines()
