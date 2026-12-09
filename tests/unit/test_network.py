from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeBackend

from ncsbox.core.models import AppSource, ContainerMeta, NetworkMode
from ncsbox.core.network import NetworkManager, parse_proxy_log, validate_domains
from ncsbox.core.paths import ContainerDir
from ncsbox.core.util import NcsboxError


def meta(mode: NetworkMode, allow: list[str] | None = None) -> ContainerMeta:
    return ContainerMeta(
        name="demo",
        image_tag="i",
        app_source=AppSource(kind="empty"),
        sdk_active="v",
        sdk_versions=["v"],
        network_mode=mode,
        allow_list=allow or [],
    )


def test_proxied_mode_creates_internal_network_and_proxy(backend: FakeBackend, tmp_path: Path) -> None:
    cdir = ContainerDir(tmp_path / "demo")
    NetworkManager(backend, "proxy:img").ensure(meta(NetworkMode.ANTHROPIC_ONLY, ["github.com"]), cdir)
    assert backend.networks["ncsbox-demo"]["internal"] is True
    assert backend.networks["ncsbox-demo-egress"]["internal"] is False
    spec = backend.containers["ncsbox-demo-proxy"]
    assert spec.network == "ncsbox-demo-egress" and ("ncsbox-demo", "ncsbox-demo-proxy") in backend.connections
    assert spec.mounts[0].read_only and spec.mounts[0].target == "/etc/ncsbox-proxy"  # dir, not file
    assert spec.cap_drop == ["ALL"] and "no-new-privileges" in spec.security_opt
    assert cdir.allow_list.read_text().splitlines()[1:] == ["api.anthropic.com"]  # github only in restricted
    assert backend.states["ncsbox-demo-proxy"] == "running"


def test_full_mode_uses_proxy_policy_all(backend: FakeBackend, tmp_path: Path) -> None:
    nm = NetworkManager(backend, "proxy:img")
    m = meta(NetworkMode.FULL)
    cdir = ContainerDir(tmp_path / "demo")
    nm.ensure(m, cdir)
    assert backend.networks["ncsbox-demo"]["internal"] is True and "ncsbox-demo-proxy" in backend.containers
    assert (cdir.proxy / "mode").read_text().strip() == "all"
    assert nm.container_env(m) == nm.container_env(meta(NetworkMode.RESTRICTED))  # same env in every mode
    assert nm.container_env(m)["http_proxy"] == "http://ncsbox-demo-proxy:3128"  # lowercase too (curl)


def test_proxy_is_recreated_when_outdated(backend: FakeBackend, tmp_path: Path) -> None:
    cdir = ContainerDir(tmp_path / "demo")
    NetworkManager(backend, "proxy:v1").ensure(meta(NetworkMode.RESTRICTED), cdir)
    first = backend.containers["ncsbox-demo-proxy"]
    NetworkManager(backend, "proxy:v1").ensure(meta(NetworkMode.RESTRICTED), cdir)
    assert backend.containers["ncsbox-demo-proxy"] is first  # unchanged: kept
    NetworkManager(backend, "proxy:v2").ensure(meta(NetworkMode.RESTRICTED), cdir)
    assert backend.containers["ncsbox-demo-proxy"].image == "proxy:v2"
    backend.containers["ncsbox-demo-proxy"].labels.pop("ncsbox.proxy-version")  # pre-round-2 proxy
    NetworkManager(backend, "proxy:v2").ensure(meta(NetworkMode.RESTRICTED), cdir)
    assert backend.containers["ncsbox-demo-proxy"].labels["ncsbox.proxy-version"] == "2"


def test_ensure_is_idempotent(backend: FakeBackend, tmp_path: Path) -> None:
    nm = NetworkManager(backend, "proxy:img")
    for _ in range(2):
        nm.ensure(meta(NetworkMode.RESTRICTED), ContainerDir(tmp_path / "demo"))
    assert len(backend.containers) == 1 and len(backend.connections) == 1


def test_reload_rewrites_and_signals(backend: FakeBackend, tmp_path: Path) -> None:
    cdir = ContainerDir(tmp_path / "demo")
    nm = NetworkManager(backend, "proxy:img")
    nm.ensure(meta(NetworkMode.RESTRICTED), cdir)
    active = nm.reload(meta(NetworkMode.RESTRICTED, ["github.com", "*.nordicsemi.com"]), cdir)
    assert active == ["api.anthropic.com", "github.com", "*.nordicsemi.com"]
    assert backend.execs[-1].cmd == ["/entrypoint.sh", "reload"] and backend.execs[-1].user == "root"


def test_teardown_is_robust(backend: FakeBackend) -> None:
    NetworkManager(backend, "p").teardown("never-existed")


def test_change_mode_is_live_except_legacy(tmp_path: Path) -> None:
    from ncsbox.core.network import LegacyNetworkError

    b = FakeBackend()
    nm = NetworkManager(b, "p")
    for old, new in (
        (NetworkMode.ANTHROPIC_ONLY, NetworkMode.RESTRICTED),
        (NetworkMode.RESTRICTED, NetworkMode.FULL),
        (NetworkMode.FULL, NetworkMode.ANTHROPIC_ONLY),
    ):
        assert not nm.change_mode(meta(old), new).needs_recreate
    b.create_network("ncsbox-demo", internal=False, labels={})  # legacy full-mode network
    assert nm.change_mode(meta(NetworkMode.FULL), NetworkMode.FULL).needs_recreate
    with pytest.raises(LegacyNetworkError, match="LAN"):
        nm.ensure(meta(NetworkMode.FULL), ContainerDir(tmp_path / "demo"))


def test_parse_proxy_log_http_and_firewall_blocks() -> None:
    """Real lines from the round-2 spike (full mode)."""
    text = """CONNECT   Dec 01 13:39:53.755 [7]: Request (file descriptor 4): CONNECT github.com:22 HTTP/1.1
CONNECT   Dec 01 13:39:53.790 [7]: Established connection to host "github.com" using file descriptor 11.
CONNECT   Dec 01 13:40:30.100 [7]: Request (file descriptor 4): GET http://example.com/ HTTP/1.1
CONNECT   Dec 01 13:40:30.150 [7]: Established connection to host "example.com" using file descriptor 11.
CONNECT   Dec 01 13:40:30.900 [7]: Request (file descriptor 4): CONNECT github.com:22 HTTP/1.1
CONNECT   Dec 01 13:40:31.200 [7]: Request (file descriptor 4): GET http://192.168.14.5/ HTTP/1.1
ERROR     Dec 01 13:40:32.210 [7]: opensock: Could not establish a connection to 192.168.14.5:80
CONNECT   Dec 01 13:40:33.300 [7]: Request (file descriptor 4): CONNECT 192-168-14-5.nip.io:443 HTTP/1.1
ERROR     Dec 01 13:40:34.310 [7]: opensock: Could not establish a connection to 192-168-14-5.nip.io:443
"""
    e = parse_proxy_log(text)
    assert [(x.host, x.port, x.method, x.decision) for x in e] == [
        ("github.com", 22, "CONNECT", "allow"),
        ("example.com", 80, "GET", "allow"),
        ("github.com", 22, "CONNECT", "deny"),  # refused CONNECT port: tinyproxy logs no refusal line
        ("192.168.14.5", 80, "GET", "blocked"),
        ("192-168-14-5.nip.io", 443, "CONNECT", "blocked"),
    ]


def test_validate_domains() -> None:
    assert validate_domains([" GitHub.com ", "*.example.org", "", "github.com"]) == ["github.com", "*.example.org"]
    for bad in ("http://x.com", "x", "a..b.com", "*.", "evil.com/path", "1.2.3.4"):
        with pytest.raises(NcsboxError):
            validate_domains([bad])


def test_parse_proxy_log_real_lines() -> None:
    text = """NOTICE    Nov 27 12:07:11.087 [6]: Reloading config file finished
CONNECT   Nov 27 12:07:13.502 [6]: Connect (file descriptor 4): 172.31.2.3
CONNECT   Nov 27 12:07:13.502 [6]: Request (file descriptor 4): CONNECT api.anthropic.com:443 HTTP/1.1
CONNECT   Nov 27 12:07:13.511 [6]: Established connection to host "api.anthropic.com" using file descriptor 5.
CONNECT   Nov 27 12:07:14.385 [6]: Connect (file descriptor 4): 172.31.2.3
CONNECT   Nov 27 12:07:14.385 [6]: Request (file descriptor 4): CONNECT github.com:443 HTTP/1.1
NOTICE    Nov 27 12:07:14.385 [6]: Proxying refused on filtered domain "github.com"
"""
    entries = parse_proxy_log(text)
    assert [(e.host, e.allowed) for e in entries] == [("api.anthropic.com", True), ("github.com", False)]
    assert entries[0].time == "Nov 27 12:07:13.502"
