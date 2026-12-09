from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from ncsbox.core.models import (
    AppSource,
    AttachedDevice,
    ContainerMeta,
    DeviceType,
    NetworkMode,
    PpkConfig,
    PpkModePolicy,
    PpkSourceSettings,
)


def meta(**kw: object) -> ContainerMeta:
    base: dict[str, object] = dict(
        name="demo", image_tag="img", app_source=AppSource(kind="empty"), sdk_active="v3.4.2", sdk_versions=["v3.4.2"]
    )
    base.update(kw)
    return ContainerMeta.model_validate(base)


@pytest.mark.parametrize("name", ["demo", "a", "my-app-2", "x" * 42])
def test_valid_names(name: str) -> None:
    assert meta(name=name).name == name


@pytest.mark.parametrize("name", ["Demo", "-x", "x-", "a_b", "a b", "", "x" * 43, "../evil"])
def test_invalid_names(name: str) -> None:
    with pytest.raises(ValidationError):
        meta(name=name)


def test_active_sdk_must_be_mounted() -> None:
    with pytest.raises(ValidationError, match="active NCS"):
        meta(sdk_active="v3.4.1")


def test_reserved_env_rejected() -> None:
    with pytest.raises(ValidationError, match="managed by ncsbox"):
        meta(extra_env={"CLAUDE_CODE_OAUTH_TOKEN": "x"})
    with pytest.raises(ValidationError, match="invalid env"):
        meta(extra_env={"1BAD": "x"})
    assert meta(extra_env={"MY_VAR": "1"}).extra_env == {"MY_VAR": "1"}


def test_allow_list_by_mode() -> None:
    assert meta(network_mode=NetworkMode.ANTHROPIC_ONLY, allow_list=["github.com"]).effective_allow_list() == [
        "api.anthropic.com"
    ]
    assert meta(network_mode=NetworkMode.RESTRICTED, allow_list=["github.com"]).effective_allow_list() == [
        "api.anthropic.com",
        "github.com",
    ]
    full = meta(network_mode=NetworkMode.FULL, allow_list=["github.com"])
    assert full.proxy_mode() == "all" and meta().proxy_mode() == "allowlist"
    assert full.effective_allow_list() == ["api.anthropic.com"]  # unused in full mode, but never empty


def test_mcp_hosts_allowed_in_every_mode() -> None:
    from ncsbox.core.models import default_mcp_servers

    for mode in NetworkMode:
        hosts = meta(network_mode=mode, mcp_servers=default_mcp_servers()).effective_allow_list()
        assert {"aidev.nordicsemi.com", "nordicsemi.mcp.kapa.ai", "mcp.kapa.ai"} <= set(hosts), mode


def test_mcp_server_validation() -> None:
    from ncsbox.core.models import McpServer

    with pytest.raises(ValidationError):
        McpServer(name="bad name", url="https://x.org")
    with pytest.raises(ValidationError):
        McpServer(name="x", url="http://insecure.org/mcp")
    assert McpServer(name="x", url="https://A.example.org:8443/mcp", hosts=["Auth.example.org"]).all_hosts == [
        "a.example.org",
        "auth.example.org",
    ]


def test_app_source_validation() -> None:
    with pytest.raises(ValidationError):
        AppSource(kind="folder")
    with pytest.raises(ValidationError):
        AppSource(kind="git")
    assert AppSource(kind="folder", path=Path("/x")).path == Path("/x")


# --------------------------------------------------------------------------- PPK config


def ppk(**kw: object) -> PpkConfig:
    base: dict[str, object] = dict(ampere_vdd_mv=1800, measurement_setup="nRF54L15 DK, P6 VDD")
    base.update(kw)
    return PpkConfig.model_validate(base)


def test_ppk_requires_vdd_and_setup() -> None:
    with pytest.raises(ValidationError):
        PpkConfig.model_validate({"measurement_setup": "x"})
    with pytest.raises(ValidationError):
        PpkConfig.model_validate({"ampere_vdd_mv": 1800, "measurement_setup": ""})
    assert ppk().mode_policy is PpkModePolicy.AMPERE_ONLY
    assert not ppk().source_allowed


@pytest.mark.parametrize("mv", [799, 5001])
def test_ppk_vdd_bounds(mv: int) -> None:
    with pytest.raises(ValidationError):
        ppk(ampere_vdd_mv=mv)


def test_source_settings_have_no_defaults_and_need_confirmation() -> None:
    with pytest.raises(ValidationError):
        PpkSourceSettings.model_validate({"voltage_mv": 1800, "wiring_confirmed": True})
    with pytest.raises(ValidationError, match="confirming"):
        PpkSourceSettings(voltage_min_mv=1700, voltage_max_mv=1900, voltage_mv=1800, wiring_confirmed=False)
    with pytest.raises(ValidationError, match="min <= value <= max"):
        PpkSourceSettings(voltage_min_mv=1700, voltage_max_mv=1900, voltage_mv=2000, wiring_confirmed=True)
    with pytest.raises(ValidationError):
        PpkSourceSettings(voltage_min_mv=700, voltage_max_mv=1900, voltage_mv=1800, wiring_confirmed=True)


def test_policy_and_source_must_agree() -> None:
    src = PpkSourceSettings(voltage_min_mv=1700, voltage_max_mv=1900, voltage_mv=1800, wiring_confirmed=True)
    with pytest.raises(ValidationError, match="requires source"):
        ppk(mode_policy=PpkModePolicy.AMPERE_SOURCE)
    with pytest.raises(ValidationError, match="only allowed"):
        ppk(source=src)
    assert ppk(mode_policy=PpkModePolicy.AMPERE_SOURCE, source=src).source_allowed


def test_device_ppk_consistency() -> None:
    with pytest.raises(ValidationError):
        AttachedDevice(type=DeviceType.PPK2, serial="S", vid="1915", pid="c00a")
    with pytest.raises(ValidationError):
        AttachedDevice(type=DeviceType.DK, serial="S", vid="1366", pid="1069", ppk=ppk())


def test_duplicate_device_serials_rejected() -> None:
    d = AttachedDevice(type=DeviceType.DK, serial="S", vid="1366", pid="1069")
    with pytest.raises(ValidationError, match="duplicate"):
        meta(devices=[d, d])


def test_meta_roundtrip() -> None:
    m = meta(devices=[AttachedDevice(type=DeviceType.PPK2, serial="P", vid="1915", pid="c00a", ppk=ppk())])
    assert ContainerMeta.model_validate_json(m.model_dump_json()) == m
