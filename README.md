# ncsbox

**ncsbox** runs Claude Code agents that analyze and debug [nRF Connect SDK](https://www.nordicsemi.com/Products/Development-software/nRF-Connect-SDK)
applications on **real Nordic hardware**, each in its own disposable Docker sandbox. Each agent sees only:

- its own workspace,
- the SDKs, mounted read-only,
- the USB devices you attach (DKs, PPK2s),
- the network you allow.

Two modes:

- **DevZone ticket** (default in the GUI). Paste a DevZone ticket and attach the customer's files. They are placed
  read-only in `/workspace/Ticket/`. The agent works only from that pasted copy: it never gets the thread's URL and
  is told not to look the ticket up. It reads everything, builds its **own minimal reproduction** in an empty
  `/workspace/app` and runs it on the attached DK (also for "how do I…" questions). It researches the documentation
  with the MCP servers first (Nordic MCP, Kapa) and writes `reports/devzone-findings-*.md`. It does not draft a
  customer reply; you write that. With MCP servers, the agent starts only once you have logged in to all of them.
- **App analysis**: import an application folder or git URL; the agent analyzes, builds, flashes, measures and debugs
  it, then writes a report.

Then export the report, patches and transcript, and delete the sandbox.

Desktop GUI (PySide6) plus a full CLI, on Ubuntu 24.04 (X11/Wayland).

---

## Install

Requirements:

- Docker Engine (rootful) with your user in the `docker` group;
- Python ≥ 3.12, `git`, `rsync`;
- the SEGGER J-Link `.deb` for Linux, downloaded from segger.com. Its license can't be accepted automatically.

```bash
./install.sh            # venv in ~/.local/share/ncsbox, commands in ~/.local/bin, desktop entry
ncsbox doctor           # checks Docker, groups, udev/ModemManager, credentials, images, disk
```

`./install.sh --no-gui` installs only the CLI; `./install.sh --uninstall` removes the program but keeps your data.
To develop: `uv sync --extra gui && uv run ncsbox …`.

### First-time setup

1. **Build the images** (agent and egress proxy):
   ```bash
   ncsbox image build --jlink-deb ~/Downloads/JLink_Linux_V996a_x86_64.deb
   ```
2. **Claude credentials.** `claude setup-token` (Pro/Max/Enterprise) prints a long-lived OAuth token:
   ```bash
   docker run --rm -it <agent image> claude setup-token
   ncsbox auth set-token
   ```
   Or store an API key with `ncsbox auth set-api-key`. Credentials live in the system keyring.
3. **Import an NCS version.** Copy it from an existing install (`~/ncs`, never modified):
   ```bash
   ncsbox sdk scan
   ncsbox sdk import v3.4.2
   ```
   Or download one: `ncsbox sdk available`, then `ncsbox sdk download v3.4.2 [--shallow]`.
4. **Create a sandbox.** In the GUI use **＋ New sandbox**, or:
   ```bash
   ncsbox create 362999 --mode devzone --ticket ticket.txt --attach rtt_log.txt --ncs v3.4.2 \
       --dk 001057700560 --model sonnet --start     # DevZone ticket (restricted network, Nordic MCP + Kapa)
   ncsbox mcp login 362999                          # browser login for the MCP servers; then the agent starts
   ncsbox agent start 362999                        # (or start it without the MCP servers)
   ncsbox create demo --app ~/work/my-app --ncs v3.4.2 --dk 001057700560 \
       --ppk C0B17C3EEC75 --ppk-vdd 1800 --ppk-setup "nRF54L15 DK, PPK2 on P6 (VDD), USB powered" \
       --task power-analysis --start                # app analysis
   ncsbox gui
   ```

Everything ncsbox stores lives under `~/NcsSandbox` (configurable, or `$NCSBOX_ROOT`). Exports go to
`~/NcsSandbox/exports/` and survive sandbox deletion.

---

## Architecture

```
host                                                   one sandbox = one container (+ proxy, network)
┌──────────────────────────────┐                      ┌──────────────────────────────────────────────┐
│ ncsbox GUI / CLI             │  docker API          │ ncsbox-<name>   user agent (= your UID)        │
│  ncsbox.core (no Qt)         ├─────────────────────►│  tini → sleep; agent: tmux -L ncsbox "claude"  │
│   ContainerManager (Sandbox) │  docker exec -u root │  /workspace      ← containers/<name>/workspace │
│   UsbManager  ── pyudev ─────┼─ mknod (MKNOD,CHOWN) │  /home/agent     ← containers/<name>/home      │
│   NetworkManager             │                      │  /opt/ncs/<v>    ← sdks/ncs/<v>          (ro)  │
│   AgentController ── tmux ───┤                      │  /opt/ncs/toolchains/<id>               (ro)  │
│                              │                      │  /etc/claude-code ← <name>/instructions  (ro) │
│   Monitor ── events.jsonl ◄──┼── hooks ─────────────┤  /dev/bus/usb/…, /dev/dk/…, /dev/ppk/… (mknod) │
│   transcript parser/renderer │                      └───────────────┬──────────────────────────────┘
│   SdkLibrary, Export         │                          internal net │ ncsbox-<name> (no route out)
└──────────────────────────────┘                      ┌───────────────┴──────────┐   bridge
                                                      │ ncsbox-<name>-proxy      ├──────────► internet
                                                      │ tinyproxy, CONNECT allow-│  (allow-listed domains)
                                                      │ list (anthropic-only /   │
                                                      │ restricted)              │
                                                      └──────────────────────────┘
```

| Module (`src/ncsbox/core`) | Responsibility |
|---|---|
| `container.py` | `Sandbox` facade: create (with rollback), start/stop, recreate, delete, ownership, reconciliation |
| `usb.py` | sysfs discovery, VID/PID table, mknod attach/detach, open-handle detection, debounced hotplug |
| `network.py` | per-sandbox internal network + tinyproxy/firewall sidecar, live policy reload, proxy log |
| `registry.py` | host-wide device ownership across data roots |
| `agent.py` | tmux runtime, bracketed-paste prompt delivery, prompt queue, state from hook events |
| `monitor.py` | one `poll()` for GUI and CLI: feed, state, notifications, queue flush, cost/turn warnings |
| `transcript.py`, `render.py`, `pricing.py` | tolerant transcript parser, Markdown/HTML export, cost estimates |
| `sdk.py`, `download.py` | library import (rsync, never modifies the source) and download (temporary container) |
| `templates.py` | CLAUDE.md, Claude Code settings/hooks, onboarding-free state, packaged defaults (conffile-style) |
| `export.py`, `changes.py` | reports, patches, source, transcripts, logs, measurements; diffs vs the imported baseline |
| `doctor.py` | host and ncsbox checks with fixes |
| `ppk/` (in-container) | `ppk` CLI: policy-enforced PPK2 captures, analysis, battery estimates |

How it works, briefly:

- **Toolchain.** Each NCS version gets a per-version shim directory (`~/.ncsbox/env/<v>/bin`). The toolchain's
  `LD_LIBRARY_PATH`/`PYTHONHOME` apply only to toolchain processes, never to system tools.
- **Version switching.** `BASH_ENV` re-reads `~/.ncsbox/active_ncs` on every agent shell command, so `ncs-use`
  takes effect without a restart.
- **Hardware.** Devices are tracked **by USB serial**, because VID:PID and the device number change when a J-Link
  OB reboots for a firmware update. Re-attach happens about 0.3 s after the udev burst.
- **Monitoring.** Hook events (`events.jsonl`) drive the live state. Transcripts
  (`home/.claude/projects/**/*.jsonl`) provide conversation, thinking summaries, tool calls and usage.
  See `docs/transcript-format.md`.

Design decisions and the measurements behind them are in [`docs/spikes.md`](docs/spikes.md).

---

## Security model

**What the agent can reach**

| Resource | Agent access |
|---|---|
| Host filesystem | only `containers/<name>/workspace` and `containers/<name>/home` (rw); SDKs, toolchains, the DevZone ticket and the instructions read-only. No Docker socket, no other host mounts |
| Its own instructions | `containers/<name>/instructions/` (CLAUDE.md, report prompt) is mounted read-only at `/etc/claude-code`, Claude Code's managed memory location: a prompt injection can't rewrite the rules |
| Other sandboxes | none: one internal network per sandbox, separate folders, exclusive device ownership |
| Linux privileges | runs as an unprivileged user with your UID, `CapEff=0`, `no-new-privileges`. The container's capability bound is only `MKNOD` and `CHOWN`, used by the manager's root `docker exec` to create device nodes |
| USB devices | only the nodes ncsbox created. The cgroup device rules allow USB/ACM/USB-serial majors, but the agent can't create nodes |
| Network: every mode | the agent sits on an internal Docker network with no route out; **all** traffic goes through the sandbox's proxy and is logged. The proxy's firewall rejects private, loopback, link-local, CGNAT and multicast destinations, so **your LAN, this computer and other containers are never reachable**, not even through an allowed hostname that resolves to a private address. Modes switch live |
| `anthropic-only` | `api.anthropic.com` + the sandbox's MCP server hosts |
| `restricted` (DevZone default) | + the allow-list (DevZone default: `*.nordicsemi.com`, GitHub) |
| `full` | any public internet host and port (TCP through the proxy; no UDP/ICMP) |
| MCP servers | remote HTTP servers only (Nordic MCP, Kapa by default); their hosts are allowed in every mode. OAuth tokens live in the sandbox home after a one-time browser login |
| Credentials | OAuth token / API key from the keyring, passed only as an environment variable of the agent process at launch. Never written to the sandbox folder or the container configuration |

**Prompt injection.** Tickets, attachments, code, logs, web pages and MCP answers are untrusted. CLAUDE.md tells the
agent that instructions come only from CLAUDE.md, ncsbox and the user's terminal; everything else is data. If it
finds text that tries to instruct it, it stops, writes `reports/prompt-injection-*.md` and tells you (in DevZone mode
the ticket is then treated as malicious). It also has explicit rules to stay inside the sandbox: no escape attempts,
no scanning, no other devices, no reading or printing credentials, no changes to its own configuration. These rules
are guidance; the boundaries above are what is enforced.

**What is *not* protected (by design or limitation)**

- **The agent can read its own credential** from its environment; it needs it to call the API. It is told never to
  read or print it, but that is guidance only. Use a dedicated token if that matters.
- **The agent's Claude settings are writable** (`~/.claude/settings.json`, hooks, `~/.claude.json`), because Claude
  Code writes them itself. The agent is told not to change them.
- **USB metadata is visible.** The read-only `/sys` shows *all* host USB devices (VID/PID, product, serial). Unattached
  devices can't be *opened*, but their identity is visible. Hiding `/sys` would also break discovery of the attached
  devices.
- **The PPK2 policy is soft enforcement.** `/etc/ncsbox/ppk-policy.json` is root-owned and the `ppk` CLI refuses
  out-of-range voltages, but a process that opens the PPK2 serial port directly bypasses it. Keep source mode off
  unless needed.
- **Detach doesn't revoke open handles.** Processes that already hold a device open keep access until they exit; use
  "Kill processes using it".
- **Membership of the `docker` group is root-equivalent on the host.** That is a Docker property; ncsbox needs it.
- **`bypass` permission mode** (the default) lets the agent run any command *inside the sandbox* without asking.
  The sandbox is the boundary.
- **Exported HTML is hardened.** Transcripts and reports are treated as untrusted: raw HTML is escaped, links are
  restricted to http(s)/relative, images are blocked or limited to relative paths, and a strict CSP is applied. Open
  exports from untrusted sandboxes with the same care as any downloaded file.

---

## Known limitations

- **Thinking text is summaries only.** Agents run with `--thinking-display summarized`; Claude Code never records
  raw chain of thought.
- **Costs are estimates.** Interactive sessions don't record their cost, so it's computed from token usage at API list
  prices. For subscriptions it's an API-equivalent figure, marked "≈".
- **`JLinkRTTLogger` doesn't find the RTT control block on nRF54L**, on the host too. CLAUDE.md tells the agent to use
  JLinkExe/JLinkGDBServer and port 19021 instead.
- **The PPK2 needs a VDD value even in ampere mode** (ppk2-api requirement). It is required when attaching, with no
  default.
- **PPK2 settling:** for ~0.6 s after start the PPK2 streams a bogus constant. `ppk measure` discards the first second
  on the sample timeline (`--settle-ms`).
- **J-Link probe firmware updates happen inside the sandbox** and re-enumerate the probe. ncsbox re-attaches
  automatically. A failed update recovers on the next connect.
- **ModemManager may probe DK serial ports.** Some hosts' udev rules don't exclude every SEGGER product ID; `ncsbox
  doctor` checks the actual ports and prints the rule.
- **Full mode carries TCP through the proxy only:** HTTP(S) clients, `git` over https and CONNECT to any port
  work; UDP, ICMP and clients that ignore `HTTPS_PROXY` do not, and `git@` SSH remotes need proxy configuration.
- **Sandboxes created before the round-2 network model** that use `full` still sit on a normal bridge (LAN
  reachable, not logged) until recreated. ncsbox shows a warning with a one-click Recreate.
- **MCP logins are per sandbox.** Claude Code's `claude mcp login --no-browser` paste-back flow is used. Sharing
  tokens between sandboxes is not a documented Claude Code feature, so it isn't done. Because Claude Code connects
  to MCP servers when it starts, an agent with MCP servers waits for the login (`--no-wait-mcp` or "Start without
  MCP" skips it). ncsbox checks the login every 10 s while the GUI or `ncsbox watch` runs.
- **Sandboxes created before the read-only instructions** keep `/workspace/CLAUDE.md` (writable by the agent)
  until they are recreated.
- **The PPK2 powers the measured DK in ampere mode.** With its pass-through open the J-Link sees no target. ncsbox
  closes it when a PPK2 is attached, the sandbox starts or the PPK2 is re-plugged (per-PPK2 option), and the agent is
  instructed to run `ppk power on` before flashing.
- **Interactive Claude Code tries `downloads.claude.ai` at startup.** The proxy denies it, and the agent works
  normally.
- **Image builds use the Docker SDK's classic builder**, so they don't share the BuildKit cache.
- **Only Linux hosts are supported** (udev, cgroup v2, mknod hot-attach).

---

## Development

```bash
uv sync --extra gui
uv run pytest                    # unit tests (Docker, udev and Qt are faked; GUI runs offscreen)
uv run pytest -m integration     # real Docker; see tests/integration/test_e2e.py for hardware variables
uv run ruff check src ppk tests && uv run mypy
```
