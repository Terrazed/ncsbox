"""Export a sandbox's artifacts to exports/<name>-<timestamp>/ (they survive deletion)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .container import BASELINE_TAG, GIT_ID
from .paths import ContainerDir
from .util import NcsboxError, Progress, ProgressFn, no_progress

BUILD_DIR_PATTERNS = ("build", "build-*", "build_*", "__pycache__")

# Phase 3 plugs the transcript renderers in here: (transcripts_dir, out_dir, full_outputs) -> written files
TranscriptExporter = Callable[[Path, Path, bool], list[Path]]


@dataclass
class ExportOptions:
    reports: bool = True
    reports_pdf: bool = False
    patch: bool = True
    source: bool = False
    transcript: bool = True
    transcript_full_outputs: bool = False
    raw_logs: bool = True
    meta: bool = True
    measurements: bool = True
    measurements_raw: bool = False
    destination: Path | None = None


@dataclass
class ExportResult:
    path: Path
    files: list[Path] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def measurements_raw_size(cdir: ContainerDir) -> int:
    return sum(p.stat().st_size for p in cdir.measurements.rglob("raw.npz")) if cdir.measurements.exists() else 0


def _git(app: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *GIT_ID, *args], cwd=app, capture_output=True, text=True)


def export_patches(app: Path, out: Path) -> list[Path]:
    """git format-patch baseline..agent/work, plus the uncommitted diff (vs HEAD) if any."""
    files: list[Path] = []
    if not (app / ".git").exists():
        return files
    pdir = out / "patches"
    pdir.mkdir(parents=True, exist_ok=True)
    has_work = _git(app, "rev-parse", "--verify", "-q", "agent/work").returncode == 0
    if has_work:
        r = _git(app, "format-patch", "-o", str(pdir), f"{BASELINE_TAG}..agent/work")
        if r.returncode != 0:
            raise NcsboxError("git format-patch failed", details=r.stderr)
        files += [pdir / line.split("/")[-1] for line in r.stdout.split() if line.endswith(".patch")]
        stat = _git(app, "diff", "--stat", f"{BASELINE_TAG}..agent/work").stdout
        (pdir / "diffstat.txt").write_text(stat)
        files.append(pdir / "diffstat.txt")
    # Include untracked files without touching the agent's index: intent-to-add on a throwaway index copy.
    with tempfile.TemporaryDirectory() as td:
        idx = Path(td) / "index"
        real = app / ".git" / "index"
        if real.exists():
            shutil.copy2(real, idx)
        env = {**os.environ, "GIT_INDEX_FILE": str(idx)}

        def g(*args: str) -> str:
            return subprocess.run(["git", *GIT_ID, *args], cwd=app, capture_output=True, text=True, env=env).stdout

        from .changes import exclude_pathspecs

        ex = exclude_pathspecs()
        g("add", "-N", "--", ".", *ex)
        unc = g("diff", "HEAD", "--binary", "--", ".", *ex)
        full = g("diff", BASELINE_TAG, "--binary", "--", ".", *ex)
    if unc.strip():
        (pdir / "uncommitted.diff").write_text(unc)
        files.append(pdir / "uncommitted.diff")
    if full.strip():
        (pdir / "all-changes-vs-baseline.diff").write_text(full)
        files.append(pdir / "all-changes-vs-baseline.diff")
    return files


def export_source(app: Path, out: Path, name: str) -> Path:
    tgz = out / f"{name}-source.tar.gz"

    def flt(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = Path(ti.name).parts
        if any(Path(p).match(pat) for p in parts for pat in BUILD_DIR_PATTERNS):
            return None
        return ti

    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(app, arcname=f"{name}-app", filter=flt)
    return tgz


def export_container(
    cdir: ContainerDir,
    opts: ExportOptions,
    exports_root: Path,
    transcript_exporter: TranscriptExporter | None = None,
    progress: ProgressFn = no_progress,
) -> ExportResult:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = (opts.destination or exports_root) / f"{cdir.name}-{stamp}"
    out.mkdir(parents=True)
    res = ExportResult(out)

    if opts.reports and cdir.reports.exists():
        progress(Progress("Reports", 0.1))
        rdir = out / "reports"
        shutil.copytree(cdir.reports, rdir, dirs_exist_ok=True)
        res.files += sorted(rdir.rglob("*.md"))
        if opts.reports_pdf:
            if shutil.which("pandoc"):
                for md in sorted(rdir.glob("*.md")):
                    pdf = md.with_suffix(".pdf")
                    r = subprocess.run(
                        ["pandoc", str(md), "-o", str(pdf), "--resource-path", f"{cdir.reports}:{cdir.workspace}"],
                        capture_output=True,
                        text=True,
                    )
                    (
                        res.files.append(pdf)
                        if r.returncode == 0
                        else res.skipped.append(f"PDF {md.name}: {r.stderr[:200]}")
                    )
            else:
                res.skipped.append("PDF: pandoc not installed")
    if opts.patch:
        progress(Progress("Patches", 0.3))
        res.files += export_patches(cdir.app, out)
    if opts.source:
        progress(Progress("Source archive", 0.45))
        res.files.append(export_source(cdir.app, out, cdir.name))
    if opts.transcript:
        progress(Progress("Transcript", 0.6))
        if transcript_exporter is None:
            res.skipped.append("Transcript Markdown/HTML: renderer not available (phase 3)")
        elif cdir.transcripts.exists():
            res.files += transcript_exporter(cdir.transcripts, out / "transcript", opts.transcript_full_outputs)
    if opts.measurements and cdir.measurements.exists():
        progress(Progress("Measurements", 0.75))
        mdir = out / "measurements"
        ignore = None if opts.measurements_raw else shutil.ignore_patterns("raw.npz")
        shutil.copytree(cdir.measurements, mdir, dirs_exist_ok=True, ignore=ignore)
        res.files += [p for p in mdir.rglob("*") if p.is_file()]
    if opts.raw_logs:
        progress(Progress("Raw logs", 0.9))
        z = out / f"{cdir.name}-raw-logs.zip"
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(cdir.transcripts.rglob("*.jsonl")) if cdir.transcripts.exists() else []:
                zf.write(p, f"transcripts/{p.relative_to(cdir.transcripts)}")
            for p, arc in (
                (cdir.events, "events.jsonl"),
                (cdir.audit_log, "audit.log"),
                (cdir.notes / "journal.md", "journal.md"),
            ):
                if p.exists():
                    zf.write(p, arc)
        res.files.append(z)
    if opts.meta and cdir.meta.exists():
        shutil.copy2(cdir.meta, out / "meta.json")
        res.files.append(out / "meta.json")
    progress(Progress("Done", 1.0))
    return res
