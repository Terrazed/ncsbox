from __future__ import annotations

import json
import tarfile
import zipfile
from pathlib import Path

import pytest
from conftest import git

from ncsbox.core.container import CreateRequest, Sandbox
from ncsbox.core.export import ExportOptions, export_container, measurements_raw_size
from ncsbox.core.models import AppSource, PermissionMode
from ncsbox.core.templates import TaskTemplate, _frontmatter, claude_state, get_task, list_tasks
from ncsbox.core.util import NcsboxError


@pytest.fixture
def worked(sandbox: Sandbox, app_dir: Path) -> Sandbox:
    """A sandbox where the 'agent' committed on agent/work, left uncommitted + untracked changes."""
    sandbox.create(
        CreateRequest(
            name="demo", app_source=AppSource(kind="folder", path=app_dir), sdk_versions=["v3.4.2"], sdk_active="v3.4.2"
        )
    )
    c = sandbox.cdir("demo")
    git(c.app, "checkout", "-q", "-b", "agent/work")
    (c.app / "src" / "main.c").write_text("int main(void) { return 2; }\n")
    git(c.app, "commit", "-qam", "fix: return code")
    (c.app / "src" / "extra.c").write_text("void extra(void) {}\n")  # untracked
    (c.app / "CMakeLists.txt").write_text("# changed\n")  # uncommitted
    (c.app / "build").mkdir()
    (c.app / "build" / "big.bin").write_text("x")
    (c.reports / "report-20261127-1200.md").write_text("# Report\n")
    (c.transcripts / "-workspace").mkdir(parents=True)
    (c.transcripts / "-workspace" / "s1.jsonl").write_text('{"type":"user"}\n')
    c.events.write_text('{"event":"Stop"}\n')
    m = c.measurements / "20261127-120000-baseline"
    m.mkdir(parents=True)
    (m / "summary.json").write_text("{}")
    (m / "plot.png").write_bytes(b"png")
    (m / "raw.npz").write_bytes(b"0" * 1000)
    return sandbox


def test_export_everything(worked: Sandbox, tmp_path: Path) -> None:
    c = worked.cdir("demo")
    index_before = (c.app / ".git" / "index").read_bytes()
    res = export_container(c, ExportOptions(source=True), tmp_path / "exports")
    names = {p.name for p in res.files}
    assert {
        "report-20261127-1200.md",
        "0001-fix-return-code.patch",
        "diffstat.txt",
        "uncommitted.diff",
        "all-changes-vs-baseline.diff",
        "demo-source.tar.gz",
        "demo-raw-logs.zip",
        "meta.json",
        "summary.json",
        "plot.png",
    } <= names
    assert "raw.npz" not in names  # raw measurements are opt-in
    unc = (res.path / "patches" / "uncommitted.diff").read_text()
    assert "src/extra.c" in unc and "CMakeLists.txt" in unc  # untracked files included
    assert "build/big.bin" not in unc  # build output never ends up in patches
    assert "build/" not in (res.path / "patches" / "all-changes-vs-baseline.diff").read_text()
    assert (c.app / ".git" / "index").read_bytes() == index_before  # agent's index untouched
    with tarfile.open(res.path / "demo-source.tar.gz") as tf:
        members = tf.getnames()
    assert "demo-app/src/main.c" in members and not any("/build" in m for m in members)
    with zipfile.ZipFile(res.path / "demo-raw-logs.zip") as zf:
        assert set(zf.namelist()) >= {"transcripts/-workspace/s1.jsonl", "events.jsonl", "audit.log"}
    assert any("phase 3" in s for s in res.skipped)
    assert measurements_raw_size(c) == 1000


def test_export_raw_measurements_opt_in(worked: Sandbox, tmp_path: Path) -> None:
    res = export_container(worked.cdir("demo"), ExportOptions(measurements_raw=True, patch=False), tmp_path)
    assert "raw.npz" in {p.name for p in res.files}


def test_export_without_agent_branch(sandbox: Sandbox, tmp_path: Path) -> None:
    sandbox.create(
        CreateRequest(name="e", app_source=AppSource(kind="empty"), sdk_versions=["v3.4.2"], sdk_active="v3.4.2")
    )
    res = export_container(sandbox.cdir("e"), ExportOptions(), tmp_path)
    assert not any(p.suffix == ".patch" for p in res.files)


def test_tasks_and_frontmatter(sandbox: Sandbox) -> None:
    names = {t.name for t in list_tasks(sandbox.data)}
    assert {"full-analysis", "find-crash", "power-analysis", "low-power-check"} <= names
    t = get_task(sandbox.data, "low-power-check")
    assert t.variables == {"target_sleep_ua": "Target sleep current in µA"}
    with pytest.raises(NcsboxError, match="needs: target_sleep_ua"):
        t.render()
    assert "**3.5 µA**" in t.render({"target_sleep_ua": "3.5"})
    meta, body = _frontmatter('---\ntitle: X\nvariables:\n  a: "A var"\n---\nbody {{ a }}')
    assert meta == {"title": "X", "variables": {"a": "A var"}} and body == "body {{ a }}"
    assert TaskTemplate("n", "t", "plain").render() == "plain"


def test_claude_state_preserves_existing() -> None:
    st = claude_state({"numStartups": 5, "projects": {"/workspace": {"allowedTools": ["x"]}}}, PermissionMode.DEFAULT)
    assert st["numStartups"] == 5 and st["projects"]["/workspace"]["allowedTools"] == ["x"]
    assert st["projects"]["/workspace"]["hasTrustDialogAccepted"] and "bypassPermissionsModeAccepted" not in st


def test_user_template_edits_survive(sandbox: Sandbox) -> None:
    from ncsbox.core.templates import install_defaults

    p = sandbox.data.templates / "report_prompt.md"
    p.write_text("my own prompt")
    install_defaults(sandbox.data)
    assert p.read_text() == "my own prompt"
    assert (sandbox.data.image / "ppk" / "pyproject.toml").exists()  # ppk CLI in build context
    assert not (sandbox.data.image / "ppk" / "tests").exists()
    assert json.loads((sandbox.data.device_types).read_text())["rules"][0]["pid"] == "c00a"


def test_changes_exclude_build_output(worked: Sandbox) -> None:
    from ncsbox.core.changes import changed_files, commits_since_baseline, file_diff

    app = worked.cdir("demo").app
    (app / "sub" / "build" / "zephyr").mkdir(parents=True)
    (app / "sub" / "build" / "zephyr" / "x.o").write_text("obj")
    files = {f.path: f for f in changed_files(app)}
    assert set(files) == {"src/main.c", "src/extra.c", "CMakeLists.txt"}
    assert files["src/extra.c"].status == "A" and files["src/main.c"].added == 1
    assert "return 2" in file_diff(app, "src/main.c")
    assert len(commits_since_baseline(app)) == 1


def test_defaults_upgrade_like_conffiles(tmp_path: Path) -> None:
    from ncsbox.core.templates import NEW_SUFFIX, DefaultsReport, _sync_tree

    src, dst = tmp_path / "pkg", tmp_path / "root"
    src.mkdir()
    (src / "a.txt").write_text("v1")
    (src / "b.txt").write_text("v1")
    rep = DefaultsReport()
    _sync_tree(src, dst, rep)
    assert len(rep.installed) == 2
    (dst / "b.txt").write_text("user edit")  # the user customizes b
    (src / "a.txt").write_text("v2")  # new package version changes both
    (src / "b.txt").write_text("v2")
    (src / "c.txt").write_text("new file")
    rep = DefaultsReport()
    _sync_tree(src, dst, rep)
    assert (dst / "a.txt").read_text() == "v2"  # untouched → upgraded
    assert (dst / "b.txt").read_text() == "user edit"  # edited → kept
    assert (dst / ("b.txt" + NEW_SUFFIX)).read_text() == "v2"  # new default offered next to it
    assert (dst / "c.txt").exists()
    assert [p.name for p in rep.updated] == ["a.txt"] and [p.name for p in rep.kept_modified] == ["b.txt"]
    rep = DefaultsReport()
    _sync_tree(src, dst, rep)  # idempotent
    assert rep.updated == [] and rep.installed == []
