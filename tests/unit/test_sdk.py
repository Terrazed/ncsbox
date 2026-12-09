from __future__ import annotations

import json
from pathlib import Path

import pytest

from ncsbox.core.models import AppSource, ContainerMeta
from ncsbox.core.paths import DataRoot
from ncsbox.core.sdk import (
    SdkLibrary,
    ToolchainInfo,
    parse_version,
    read_nrf_version,
    read_toolchains,
    scan_install,
    suggest_toolchain,
)
from ncsbox.core.util import CancelToken, NcsboxError


def ws(root: Path, name: str, ver: tuple[int, int, int]) -> Path:
    w = root / name
    (w / ".west").mkdir(parents=True)
    (w / ".west" / "config").write_text("[manifest]\npath = nrf\n")
    (w / "nrf").mkdir()
    (w / "nrf" / "VERSION").write_text(
        f"VERSION_MAJOR = {ver[0]}\nVERSION_MINOR = {ver[1]}\nPATCHLEVEL = {ver[2]}\n"
        "VERSION_TWEAK = 0\nEXTRAVERSION =\n"
    )
    (w / "zephyr").mkdir()
    (w / "zephyr" / "README").write_text("zephyr")
    return w


@pytest.fixture
def install(tmp_path: Path) -> Path:
    """Mimics ~/ncs: list-of-blocks toolchains.json with both identifier kinds."""
    root = tmp_path / "ncs"
    ws(root, "v3.4.2", (3, 4, 2))
    ws(root, "v2.9.1", (2, 9, 1))
    ws(root, "main", (3, 4, 99))
    ws(root, "v3.2.99-DECT", (3, 2, 99))
    (root / "app").mkdir()  # not a workspace
    tdir = root / "toolchains"
    for tid in ("197d1ad490", "v2.9.1", "43683a87ea"):
        (tdir / tid).mkdir(parents=True)
        (tdir / tid / "environment.json").write_text('{"env_vars": []}')
        (tdir / tid / "bin").mkdir()
    (tdir / "toolchains.json").write_text(
        json.dumps(
            [
                {
                    "schema": 1,
                    "default_toolchain": {"ncs_version": "v3.4.2"},
                    "toolchains": [
                        {"identifier": {"bundle_id": "197d1ad490"}, "ncs_versions": ["v3.4.2"]},
                        {"identifier": {"ncs_version": "v2.9.1"}, "ncs_versions": ["v2.9.1"]},
                        {"identifier": {"bundle_id": "43683a87ea"}, "ncs_versions": ["v3.2.0", "v3.2.1"]},
                        {
                            "identifier": {"bundle_id": "deadbeef00"},
                            "ncs_versions": ["v9.9.9"],
                        },  # dir missing → ignored
                    ],
                }
            ]
        )
    )
    return root


def test_parse_version() -> None:
    assert parse_version("v3.4.2") == (3, 4, 2)
    assert parse_version("3.2.99-DECT") == (3, 2, 99)
    assert parse_version("main") is None


def test_read_nrf_version(install: Path) -> None:
    assert read_nrf_version(install / "main") == "v3.4.99"
    assert read_nrf_version(install / "app") is None


def test_read_toolchains_both_identifier_forms(install: Path) -> None:
    ids = {t.id: t.ncs_versions for t in read_toolchains(install)}
    assert ids == {"197d1ad490": ["v3.4.2"], "v2.9.1": ["v2.9.1"], "43683a87ea": ["v3.2.0", "v3.2.1"]}


def test_suggest_toolchain() -> None:
    tcs = [
        ToolchainInfo("a", Path(), ["v3.2.0", "v3.2.1"]),
        ToolchainInfo("b", Path(), ["v3.4.2"]),
        ToolchainInfo("c", Path(), ["v2.9.1"]),
    ]
    assert suggest_toolchain("v3.4.99", tcs).id == "b"  # type: ignore[union-attr]
    assert suggest_toolchain("v3.2.99", tcs).id == "a"  # type: ignore[union-attr]
    assert suggest_toolchain("v3.3.0", tcs).id == "a"  # type: ignore[union-attr]  # nearest older
    assert suggest_toolchain("v1.0.0", tcs).id == "c"  # type: ignore[union-attr]  # nothing older: closest
    assert suggest_toolchain(None, tcs).id == "b"  # type: ignore[union-attr]
    assert suggest_toolchain("v3.4.2", []) is None


def test_scan_install(install: Path) -> None:
    found = {d.name: d for d in scan_install(install)}
    assert set(found) == {"v3.4.2", "v2.9.1", "main", "v3.2.99-DECT"}
    assert found["v3.4.2"].toolchain_exact and found["v3.4.2"].toolchain.id == "197d1ad490"  # type: ignore[union-attr]
    assert found["v2.9.1"].toolchain.id == "v2.9.1"  # type: ignore[union-attr]
    assert not found["main"].toolchain_exact and found["main"].toolchain.id == "197d1ad490"  # type: ignore[union-attr]
    assert found["v3.2.99-DECT"].toolchain.id == "43683a87ea"  # type: ignore[union-attr]


def test_import_copies_and_never_touches_source(install: Path, tmp_path: Path) -> None:
    lib = SdkLibrary(DataRoot(tmp_path / "root"))
    before = sorted(p.relative_to(install) for p in install.rglob("*"))
    sdk = next(d for d in lib.scan([install]) if d.name == "v3.4.2")
    seen = []
    v = lib.import_sdk(sdk, sdk.toolchain, confirmed=False, progress=seen.append)  # type: ignore[arg-type]
    assert v.toolchain_id == "197d1ad490"
    assert (lib.ncs_path("v3.4.2") / "zephyr" / "README").read_text() == "zephyr"
    assert (lib.toolchain_path("197d1ad490") / "environment.json").exists()
    assert not lib.ncs_path("v3.4.2").with_name("v3.4.2.partial").exists()
    assert sorted(p.relative_to(install) for p in install.rglob("*")) == before
    assert any(p.fraction == 1.0 for p in seen)
    assert next(d for d in lib.scan([install]) if d.name == "v3.4.2").in_library


def test_import_guess_requires_confirmation(install: Path, tmp_path: Path) -> None:
    lib = SdkLibrary(DataRoot(tmp_path / "root"))
    main = next(d for d in lib.scan([install]) if d.name == "main")
    with pytest.raises(NcsboxError, match="confirm"):
        lib.import_sdk(main, main.toolchain, confirmed=False)  # type: ignore[arg-type]
    assert lib.import_sdk(main, main.toolchain, confirmed=True).version == "main"  # type: ignore[arg-type]


def test_import_cancel(install: Path, tmp_path: Path) -> None:
    lib = SdkLibrary(DataRoot(tmp_path / "root"))
    sdk = next(d for d in lib.scan([install]) if d.name == "v3.4.2")
    tok = CancelToken()
    tok.cancel()
    with pytest.raises(NcsboxError, match="cancelled"):
        lib.import_sdk(sdk, sdk.toolchain, True, cancel=tok)  # type: ignore[arg-type]
    assert "v3.4.2" not in lib.index().versions


def test_shared_toolchain_and_delete(install: Path, tmp_path: Path) -> None:
    lib = SdkLibrary(DataRoot(tmp_path / "root"))
    sdks = {d.name: d for d in lib.scan([install])}
    lib.import_sdk(sdks["v3.4.2"], sdks["v3.4.2"].toolchain, True)  # type: ignore[arg-type]
    lib.import_sdk(sdks["main"], sdks["main"].toolchain, True)  # type: ignore[arg-type]
    assert list(lib.index().toolchains) == ["197d1ad490"]  # copied once
    user = ContainerMeta(
        name="c1", image_tag="i", app_source=AppSource(kind="empty"), sdk_active="main", sdk_versions=["main"]
    )
    with pytest.raises(NcsboxError, match="used by: c1"):
        lib.delete("main", [user])
    lib.delete("v3.4.2", [user])
    assert lib.toolchain_path("197d1ad490").exists()  # still needed by main
    lib.delete("main", [])
    assert not lib.toolchain_path("197d1ad490").exists()
    assert lib.usage([user]) == {"main": ["c1"]}
