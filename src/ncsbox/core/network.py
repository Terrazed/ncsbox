"""Per-sandbox networking: an isolated network per container plus an egress proxy. Same topology in every mode:

    ncsbox-<name>          internal bridge (no route out)   <- agent container
    ncsbox-<name>-egress   normal bridge                    <- proxy only
    ncsbox-<name>-proxy    tinyproxy on both + firewall

Modes only change the proxy policy (live, no restart):
    anthropic-only   CONNECT :443 to api.anthropic.com (+ MCP server hosts)
    restricted       + the sandbox allow-list
    full             any public host and port
In every mode the proxy's own firewall (iptables in its network namespace, installed before tinyproxy starts)
rejects private, loopback, link-local, CGNAT and multicast destinations, so the LAN, the Docker host and other
containers are never reachable, not even through an allowed hostname that resolves to a private address.

Proxy configuration lives in containers/<name>/proxy/{mode,allow.txt}, a directory bind-mounted read-only
into the proxy; editing = rewrite files + `entrypoint.sh reload` (SIGUSR1).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .docker_backend import Backend, ContainerSpec, Mount, check
from .models import ContainerMeta, NetworkMode
from .paths import ContainerDir, DockerNames
from .util import NcsboxError, atomic_write_text

PROXY_PORT = 3128
PROXY_VERSION = "2"  # bump when the proxy container spec/image contract changes → recreated on next ensure()
LABEL_PROXY_VERSION = "ncsbox.proxy-version"
DOMAIN_RE = re.compile(r"^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def validate_domains(domains: list[str]) -> list[str]:
    out = []
    for d in domains:
        d = d.strip().lower()
        if not d:
            continue
        if not DOMAIN_RE.match(d):
            raise NcsboxError(
                f"Invalid domain in allow-list: {d!r}", details="Use host names like example.com or *.example.com"
            )
        out.append(d)
    return list(dict.fromkeys(out))


def proxy_env(names: DockerNames) -> dict[str, str]:
    url = f"http://{names.proxy}:{PROXY_PORT}"
    # both cases: curl ignores uppercase HTTP_PROXY for http:// URLs
    return {
        "HTTPS_PROXY": url,
        "HTTP_PROXY": url,
        "https_proxy": url,
        "http_proxy": url,
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "no_proxy": "localhost,127.0.0.1,::1",
    }


@dataclass
class ModeChange:
    needs_recreate: bool
    message: str


class LegacyNetworkError(NcsboxError):
    """The sandbox still uses the pre-proxy `full` network (normal bridge, LAN reachable)."""


class NetworkManager:
    def __init__(self, backend: Backend, proxy_image: str) -> None:
        self.b = backend
        self.proxy_image = proxy_image

    # -- lifecycle
    def is_legacy(self, name: str) -> bool:
        """True if the sandbox network exists but is a normal bridge (old `full` mode)."""
        return self.b.network_internal(DockerNames(name).network) is False

    def ensure(self, meta: ContainerMeta, cdir: ContainerDir) -> None:
        """Create the internal network, egress network and proxy (idempotent). Raises LegacyNetworkError if the
        sandbox still has the old full-mode network: that needs a Recreate (the container must move networks)."""
        n = DockerNames(meta.name)
        if self.is_legacy(meta.name):
            raise LegacyNetworkError(
                f"{meta.name} uses the old full-mode network, which can reach your LAN",
                details="Recreate the sandbox (Overview → Recreate) to move it behind the proxy; the conversation "
                "is resumed.",
            )
        if not self.b.network_exists(n.network):
            self.b.create_network(n.network, internal=True, labels=n.labels("network"))
        self.write_config(meta, cdir)
        if not self.b.network_exists(n.egress_network):
            self.b.create_network(n.egress_network, internal=False, labels=n.labels("egress"))
        labels = self.b.labels(n.proxy)
        if labels is not None and (
            labels.get(LABEL_PROXY_VERSION) != PROXY_VERSION or self.b.image_of(n.proxy) != self.proxy_image
        ):
            self.b.remove(n.proxy)  # stateless: recreate with the current image/spec
            labels = None
        if labels is None:
            self.b.create_container(
                ContainerSpec(
                    name=n.proxy,
                    image=self.proxy_image,
                    hostname=n.proxy,
                    labels={**n.labels("proxy"), LABEL_PROXY_VERSION: PROXY_VERSION},
                    network=n.egress_network,
                    # Mount the *directory*: files are replaced atomically (rename), and a single-file
                    # bind mount would stay pinned to the old inode.
                    mounts=[Mount(cdir.proxy, "/etc/ncsbox-proxy", read_only=True)],
                    # NET_ADMIN: firewall in the proxy's own netns; SETUID/SETGID: tinyproxy drops to nobody;
                    # KILL: root `reload` signals it.
                    cap_drop=["ALL"],
                    cap_add=["NET_ADMIN", "SETUID", "SETGID", "KILL"],
                    security_opt=["no-new-privileges"],
                    memory_bytes=64 * 2**20,
                    pids_limit=128,
                )
            )
            self.b.connect(n.network, n.proxy, aliases=[n.proxy])
        if self.b.status(n.proxy) != "running":
            self.b.start(n.proxy)

    def teardown(self, name: str) -> None:
        """Remove proxy and networks. Robust if pieces are already gone."""
        n = DockerNames(name)
        self.b.remove(n.proxy)
        self.b.remove_network(n.egress_network)
        self.b.remove_network(n.network)

    def stop_proxy(self, name: str) -> None:
        self.b.stop(DockerNames(name).proxy, timeout=2)

    def container_env(self, meta: ContainerMeta) -> dict[str, str]:
        return proxy_env(DockerNames(meta.name))

    # -- policy
    def write_config(self, meta: ContainerMeta, cdir: ContainerDir) -> list[str]:
        domains = meta.effective_allow_list()
        atomic_write_text(cdir.allow_list, "# managed by ncsbox\n" + "\n".join(domains) + "\n")
        atomic_write_text(cdir.proxy / "mode", meta.proxy_mode() + "\n")
        return domains

    def reload(self, meta: ContainerMeta, cdir: ContainerDir) -> list[str]:
        domains = self.write_config(meta, cdir)
        n = DockerNames(meta.name)
        if self.b.status(n.proxy) == "running":
            check(self.b.exec(n.proxy, ["/entrypoint.sh", "reload"], user="root"), "proxy reload")
        return domains

    def change_mode(self, meta: ContainerMeta, new_mode: NetworkMode) -> ModeChange:
        """Every mode uses the same network + proxy env, so switching is a live policy reload. Only sandboxes still
        on the legacy full-mode network need a Recreate."""
        old = meta.network_mode
        if self.is_legacy(meta.name):
            return ModeChange(
                True,
                f"{meta.name} still uses the old full-mode network: the container will be "
                "recreated behind the proxy and the conversation resumed",
            )
        if old == new_mode:
            return ModeChange(False, "unchanged")
        return ModeChange(False, f"{old} → {new_mode}: proxy policy reloaded live")

    def proxy_log(self, name: str, tail: int = 500) -> list[ProxyLogEntry]:
        return parse_proxy_log(self.b.logs(DockerNames(name).proxy, tail=tail))


Decision = Literal["allow", "deny", "blocked"]


@dataclass
class ProxyLogEntry:
    time: str
    host: str
    decision: Decision
    raw: str
    port: int | None = None
    method: str = "CONNECT"

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"


_REQ = re.compile(r"^\w+\s+(\S+ \S+ \S+) \[\d+\]: Request \(file descriptor \d+\): (\S+) (\S+) HTTP/[\d.]+")
_DENY = re.compile(r"^NOTICE\s+\S+ \S+ \S+ \[\d+\]: Proxying refused on filtered (?:domain|url) \"([^\"]+)\"")
_EST = re.compile(r'^\w+\s+\S+ \S+ \S+ \[\d+\]: Established connection to host "([^"]+)"')
_FAIL = re.compile(r"^ERROR\s+\S+ \S+ \S+ \[\d+\]: opensock: Could not establish a connection to (\S+?):(\d+)")


def _target(method: str, target: str) -> tuple[str, int | None]:
    if method == "CONNECT":
        host, _, port = target.rpartition(":")
        return host.strip("[]"), int(port) if port.isdigit() else None
    m = re.match(r"^[a-z]+://(\[[^\]]+\]|[^/:]+)(?::(\d+))?", target, re.I)
    if not m:
        return target, None
    return m.group(1).strip("[]"), int(m.group(2)) if m.group(2) else (443 if target.startswith("https") else 80)


def parse_proxy_log(text: str) -> list[ProxyLogEntry]:
    """A request counts as allowed only when tinyproxy logs `Established connection to host …` for it.
    Otherwise it was refused: a NOTICE names filtered domains, an ERROR 'opensock' line means the connection
    failed (firewall-blocked private address, or unreachable), and a refused CONNECT port is not logged at all
    (seen in round 2), hence "deny" as the default."""
    entries: list[ProxyLogEntry] = []
    for line in text.splitlines():
        if m := _REQ.match(line):
            host, port = _target(m.group(2), m.group(3))
            entries.append(ProxyLogEntry(m.group(1), host, "deny", line, port, m.group(2)))
        elif (m := _EST.match(line)) and entries and entries[-1].host == m.group(1):
            entries[-1].decision = "allow"
        elif (m := _DENY.match(line)) and entries and entries[-1].host == m.group(1):
            entries[-1].decision = "deny"
        elif (m := _FAIL.match(line)) and entries and entries[-1].host == m.group(1):
            entries[-1].decision = "blocked"
    return entries
