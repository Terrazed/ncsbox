# Phase 1 — spikes and feasibility

Host: Ubuntu 24.04.5, Docker 29.10.1 (cgroup v2, systemd driver, overlay2), kernel 7.0.
Hardware: nRF54L15 DK (J-Link OB, serial `001057700560`, PCA10156) and PPK2 (`C0B17C3EEC75`), not wired together.
Image: `ncsbox-agent:spike`, 1.69 GB. Claude Code 2.1.326, nrfutil 9.0.0 (device 2.23.3, toolchain-manager 0.15.0), J-Link V9.96a, ppk2-api 0.9.2.

Reproduce: `spikes/run-container.sh`, `spikes/attach.py`, `spikes/run/workspace/notes/ppk_rate.py`.

## Summary

| Spike | Result |
|---|---|
| Base image build | ✅ (2 fixes, see below) |
| Toolchain from read-only `/opt/ncs` mounts at non-host paths | ✅ via generated shims (no host-path fallback needed) |
| `ncs-use` switching | ✅ next `bash -c` picks it up; no PATH duplication |
| mknod hot-attach: `nrfutil device list`, `west flash`, J-Link, UART | ✅ |
| RTT | ✅ via J-Link telnet (19021); ❌ `JLinkRTTLogger` (fails identically on host) |
| Re-enumeration | ✅ observed for real (probe FW update); needs automatic re-attach |
| Detach while device open | ⚠️ as expected: open fds keep working |
| `/run/udev` needed? | ❌ not needed |
| Minimal capabilities | ✅ `MKNOD` + `CHOWN` only |
| PPK2 via mknod tty | ✅ ~99 966 S/s at 0.5 CPU, ≈0.03 % short |
| Proxy allow-list | ✅ allowed / denied / direct egress blocked / no external DNS |
| Claude Code headless, no onboarding | ✅ TUI goes straight to prompt; hooks fire |
| Claude Code auth through proxy (`CLAUDE_CODE_OAUTH_TOKEN`) | ✅ only `api.anthropic.com` contacted |
| Bash tool honours `BASH_ENV` (`ncs-use` between tool calls) | ✅ |
| Thinking recorded | ⚠️ only with `--thinking-display summarized` (summaries, not raw) |
| tmux agent + multi-line prompt (bracketed paste) | ✅ |
| DK re-plug with udev auto re-attach | ✅ new nodes 316 ms after first udev event; J-Link/flash/UART OK |

## 1. Base image

- J-Link `.deb` postinst runs `udevadm control --reload-rules` and **exits 1** if it fails. Shim `/usr/bin/udevadm` (`exit 0`) for the install, then delete it. (`/usr/local/sbin` is not on dpkg's maintainer-script PATH.)
- `/home/agent` is bind-mounted at runtime and hides anything installed there, so Claude Code is installed as a checksum-verified binary in `/opt/claude/claude` (from `downloads.claude.ai/claude-code-releases/<v>/linux-x64/claude`), not via `install.sh`. `DISABLE_AUTOUPDATER=1`.
- nrfutil needs writable `$NRFUTIL_HOME/logs` and `tmp`. `NRFUTIL_HOME=/opt/nrfutil`, binaries root-owned, `logs`/`tmp` mode 1777.
- Large AD UID (391841402): `useradd -l` avoids the sparse `lastlog` blow-up (verified 0-byte files).
- `python-tools` must be a wrapper script, not a symlink. Python finds `pyvenv.cfg` relative to `argv[0]`.
- The toolchain provides cmake/ninja/dtc/git/python, so they are **not** installed from apt.

## 2. Toolchain environment from read-only mounts

`environment.json` in each bundle lists paths **relative to the bundle**, so relocating to `/opt/ncs/toolchains/<id>` works. No host-path mount is needed. `west` finds the workspace via `ZEPHYR_BASE` even though the app is in `/workspace/app`. hello_world for `nrf54l15dk/nrf54l15/cpuapp` builds in ~21 s cold / ~8 s warm on v3.4.2, and also on v3.4.1.

Problems found and fixed:

1. **Zephyr cache fallback.** If `~/.cache` does not exist, Zephyr treats it as not writable and falls back to `$ZEPHYR_BASE/.cache`, which is read-only, so the build fails. The manager must create `home/.cache`; `ncs.sh` also does `mkdir -p` as a safety net.
2. **Global toolchain env breaks system tools.** Exporting the bundle's `LD_LIBRARY_PATH` broke `/usr/bin/curl` (old libnghttp2). `PYTHONHOME`/`PYTHONPATH` would hijack the tools venv, and `GIT_EXEC_PATH` would affect system git. The toolchain's `python3` and `dtc` *do* need `LD_LIBRARY_PATH`.
   **Solution:** `ncsbox-gen-env` writes `~/.ncsbox/env/<ver>/bin/` with one shim per toolchain executable (325 for v3.4.2). Each shim exports the bundle's vars and `exec`s the real binary. Globally only `PATH` (shims first), `ZEPHYR_BASE`, `ZEPHYR_TOOLCHAIN_VARIANT` and `ZEPHYR_SDK_INSTALL_DIR` are set. Children of a shimmed process (cmake → python) inherit the vars.
   Limitation: calling a toolchain binary by its absolute `/opt/ncs/toolchains/...` path bypasses the shim and may fail. CLAUDE.md should say "use PATH".
3. The bundle's own `nrfutil` (`nrfutil/bin`, `NRFUTIL_HOME=nrfutil/home`) is dropped in favour of the image's nrfutil, because the bundle copy is read-only. `west flash` (nrfutil runner on nRF54L) works with it.

`BASH_ENV=/etc/profile.d/ncs.sh` makes every non-interactive bash re-evaluate `~/.ncsbox/active_ncs`. *Still to verify with an authenticated session:* that Claude Code's Bash tool honours `BASH_ENV`, i.e. doesn't use a frozen env snapshot.

## 3. USB / DK hot-attach

Container flags: `--cap-drop ALL --cap-add MKNOD --cap-add CHOWN --security-opt no-new-privileges --device-cgroup-rule 'c 189:* rmw' (and 166, 188)`.
- Agent process: `CapEff=0`, `NoNewPrivs=1`. Root `docker exec`: `CapEff=0x08000001` (CHOWN|MKNOD).
- DAC_OVERRIDE/FOWNER are **not** needed: `/dev` is root-owned (no DAC bypass required), and files in `home/` are written by the manager from the host side.
- Attach = `mknod -m 0660` + `chown agent` at the same `/dev/bus/usb/BBB/DDD` and `/dev/ttyACMn` paths, plus `/dev/dk/<serial>-<n>` symlinks. major:minor are read from sysfs `dev`.

Verified inside the container: `nrfutil device list` (traits `jlink, devkit, boardController`, ports listed), JLinkExe connect (Cortex-M33, part code `0x00054B15`), `west flash --dev-id`, UART boot log on VCOM1 (`/dev/dk/001057700560-1`).

**`/run/udev` is not needed.** nrfutil and pyserial discover devices and port↔probe mapping from `/sys`.

**⚠️ Visibility trade-off — needs a decision.** Docker's default read-only `/sys` lets the container *see* every host USB device (VID/PID, product, serial, tty names). `nrfutil device list` showed the PPK2 before it was attached. The container cannot *open* unattached devices: no nodes exist, and the agent has no CAP_MKNOD. Hiding `/sys/bus/usb` would also break discovery of the attached devices. Options are listed in the phase report.

**Re-enumeration (observed for real).** On first connect, J-Link V9.96a auto-updated the OB probe firmware:
`1366:1069 dev 014` → bootloader `1366:0101` "J-Link PLUS" dev 015, no ttys → `1366:1069 dev 016`.
The first update attempt **failed** because the node was stale when the probe came back; the probe was left in its bootloader. Re-attaching by serial and connecting again finished the update. Implications for UsbManager:
- Group and track by **USB serial only**. VID:PID and the device number change across the bootloader/firmware transition.
- Re-attach must be automatic and fast (pyudev `add` event → mknod within well under a second), or J-Link's own firmware updater fails mid-update.

**Detach.** Removing nodes does not revoke open file descriptors: a reader kept running after `rm`. After removal, `fuser /dev/ttyACMn` can't find the holder by path. "Kill processes using the device" must scan `/proc/*/fd` (as the agent user) for links matching the device's major:minor, or record holders *before* removing nodes.

**RTT.** `JLinkRTTLogger` reports "RTT Control Block not found" for nRF54L15, with or without `-RTTAddress`. Same failure on the host, so it's a tool issue, not the sandbox. Working method: JLinkExe (or JLinkGDBServer) session + telnet `localhost:19021`. Got a continuous stream. CLAUDE.md will document this. Note: the `rtt-console` snippet alone left the UART console active; an RTT-only console needs `CONFIG_UART_CONSOLE=n`.

## 4. PPK2

- With only the mknod tty nodes: `serial.tools.list_ports` finds both ports (description `PPK2`, serial, USB location) through sysfs. `PPK2_API.list_devices()` returns both.
- The **PPK2 exposes two CDC-ACM ports**. Only interface 1 (`ttyACM0` here) answers the PPK2 protocol (`get_modifiers()` OK); interface 3 does not. `/dev/ppk/<serial>` must point at the port that answers, by interface number, never by ttyACM order.
- ppk2-api raises "Input voltage not set!" in **ampere mode** unless `set_source_voltage()` is called first. In ampere mode this sets the PPK2's VDD/logic-level reference; current flows VIN→VOUT through the shunt. Policy question in the phase report.
- 20 s ampere-mode captures, nothing connected:

| `--cpus` | samples/s | short vs 100 kS/s | CPU time / 20 s |
|---|---|---|---|
| 4 | 99 966 | 0.03 % | 2.06 s |
| 1 | 99 966 | 0.03 % | 2.64 s |
| 0.5 | 99 962 | 0.04 % | 2.29 s |

  The constant ~0.03 % is consistent with start/stop boundary loss, not CPU starvation. The open-circuit reading was ~0.29 µA avg. ppk2-api doesn't report sample-counter gaps; phase 2 `ppk measure` should decode the counter bits to report real drops in `summary.json`.

## 5. Network

Two networks per container: `ncsbox-<name>` (`internal: true`) and the proxy's egress bridge. tinyproxy (alpine, ~10 MB image) with `FilterDefaultDeny Yes` and an ERE filter generated from `allow.txt`. Live reload = regenerate + `SIGUSR1` (verified, no restart).

| Test from agent container | Result |
|---|---|
| `CONNECT api.anthropic.com:443` | allowed (HTTP 401/404 from API = reached it) |
| `CONNECT github.com:443` | 403 from proxy, logged `Proxying refused on filtered domain` |
| direct TCP to 1.1.1.1 / docker0 / host LAN IP / LAN gateway | no route |
| DNS for external names | SERVFAIL (no DNS exfiltration via Docker's resolver) |

The proxy log (`docker logs`) shows the CONNECT host, allow/deny decisions and client IP, which is enough for the GUI proxy-log view.

## 6. Claude Code headless

Pre-seeded files:
- `home/.claude.json`: `hasCompletedOnboarding`, `bypassPermissionsModeAccepted`, `theme`, `projects["/workspace"].hasTrustDialogAccepted`.
- `home/.claude/settings.json`: model, `alwaysThinkingEnabled`, the env vars above, and hooks for SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, Notification, Stop, SessionEnd.

With these, `claude --dangerously-skip-permissions` in tmux opens **straight at the prompt** (header: "Sonnet 5.5", bypass mode on). No theme, trust or bypass dialogs. The `ncsbox-hook` script (python `-I`, always exit 0) appended SessionStart / UserPromptSubmit / SessionEnd records to `~/.ncsbox/events.jsonl`.
Without credentials: `claude -p` fails fast with `Not logged in · Please run /login` and makes no network calls.

### Authenticated runs (Enterprise OAuth token from `claude setup-token`)

The token is read from the GNOME keyring (`keyring get ncsbox claude_code_oauth_token`) and passed as `docker exec -e CLAUDE_CODE_OAUTH_TOKEN` (name only, so the value never appears in argv). It is **not** stored in the container config.

- **Domains:** across several sessions the proxy saw only `CONNECT api.anthropic.com:443`. The `anthropic-only` allow-list is just `api.anthropic.com` (with nonessential traffic, telemetry, error reporting and the autoupdater disabled). `setup-token` itself runs once, in a throwaway container with normal networking.
- **BASH_ENV:** in one `claude -p` session the Bash tool printed `/opt/ncs/v3.4.2/zephyr`, ran `ncs-use v3.4.1`, then printed `/opt/ncs/v3.4.1/zephyr`. Each tool call is a fresh `bash -c` that sources `ncs.sh`.
- **Hooks.** Payload keys observed:
  - all events: `session_id, transcript_path, cwd, hook_event_name, prompt_id`, and `permission_mode, effort` on most
  - PreToolUse / PostToolUse: `tool_name, tool_input, tool_use_id`; PostToolUse adds `tool_response` (Bash: `stdout, stderr, interrupted, isImage, noOutputExpected`) and `duration_ms`
  - **PostToolUseFailure**: a *failed* tool call emits this instead of PostToolUse, with an `error` field (exit code + output)
  - Stop: `last_assistant_message, stop_hook_active, background_tasks`. SessionStart: `source`. SessionEnd: `reason`.
  - The 2.1.326 binary also knows `StopFailure, PermissionRequest, PermissionDenied, SubagentStart/Stop, PreCompact/PostCompact, Notification` and more. ncsbox registers PreToolUse, PostToolUse, PostToolUseFailure, PermissionRequest, Notification, UserPromptSubmit, Stop, StopFailure, SubagentStart, SubagentStop, PreCompact, SessionStart and SessionEnd.
  - State machine for the GUI: UserPromptSubmit/PreToolUse → *working*; Stop → *idle* (flush the prompt queue); StopFailure → *error*; PermissionRequest/Notification → *waiting-for-input*; SessionEnd or no tmux session → *stopped*.
- **Transcripts:** `home/.claude/projects/-workspace/<session-uuid>.jsonl`. Besides `user`/`assistant` messages (content blocks `text`, `tool_use`, `tool_result`, `thinking`), there are many other record types: `attachment, api-request, api-request-shape, api-request-blob, queue-operation, last-prompt, tools-used, atis-latch, system, cost-state`. `cost-state` carries `totalCostUSD` and per-model token usage including `thinkingTokens`, which is the easiest source for the cost column. The parser must ignore unknown types and missing keys.
- **Thinking:** by default Claude Code sends `thinking: {type: "adaptive", display: "omitted"}`. The model thinks, but the transcript holds **empty** thinking blocks. `showThinkingSummaries: true` in settings.json had no effect in `-p` mode. The CLI flag **`--thinking-display summarized`** switches to `display: "summarized"`, and the transcript then holds a prose summary of the thinking. Raw thinking text is not available. `alwaysThinkingEnabled: true` stays on; effort shows as `medium`.
- **tmux runtime:** `tmux new-session -d -s agent 'claude --dangerously-skip-permissions --thinking-display summarized'` starts at the prompt. Prompt delivery: `tmux load-buffer -b ncsbox -` (stdin) → `paste-buffer -p -d` (bracketed paste, so embedded newlines don't submit) → `send-keys Enter`. A two-line prompt arrived as one `UserPromptSubmit`, and `Stop` fired at the end of the turn.
- Cost of the spike runs: about $0.03 per short session (Sonnet 5.5).


## 7. Hotplug re-attach (physical re-plug)

`spikes/hotplug.py` (pyudev netlink monitor on `usb` + `tty`, 300 ms debounce per serial, reconcile = remove old nodes, create from current sysfs):

```
13:38:19.650 udev unbind usb  3-1.3.3:1.3
13:38:20.011 001057700560: DISCONNECTED, removed 3 nodes (361 ms after first event)
13:38:24.003 udev add    usb  3-1.3.3            ... 16 add/bind events over 13 ms ...
13:38:24.399 001057700560: ATTACHED 1366:1069 ['/dev/bus/usb/003/017', '/dev/ttyACM2', '/dev/ttyACM3'] (316 ms after first event)
```

Afterwards `nrfutil device list`, JLinkExe connect, `west flash` and UART on `/dev/dk/001057700560-1` all worked, with no manual step. Notes for UsbManager:
- Remove events have no sysfs attributes. Resolve the serial from a devpath→serial map learned at enumeration/add time.
- One debounced reconcile per serial collapses the ~16-event burst into a single docker exec.
- ttyACM numbers were stable here, but the code must not assume it. The stable `/dev/dk/...` symlinks are what CLAUDE.md tells the agent to use.
- 300 ms + one exec is fast enough for a re-plug. Whether it's fast enough for J-Link's firmware update (§3) still needs testing in phase 2. If it isn't, lower the debounce for "add" events.

## Decisions (accepted 2026-11-27)

1. **Host USB visibility through `/sys`:** accepted. Documented as a known limitation (metadata visible, devices not openable).
2. **PPK2 ampere mode VDD:** required `ampere_vdd_mv` field in the PPK2 config, no default, 800–5000 mV.
3. **J-Link probe firmware auto-update:** allowed. Relies on fast automatic re-attach; each re-enumeration is logged in audit.log.
4. **Thinking:** always launch with `--thinking-display summarized`; transcripts hold thinking summaries.

## Spec adjustments discovered (no design change, implementation detail)

- Toolchain env via per-version shim directory in `home/.ncsbox/env/<ver>/` (§5 env script).
- Capabilities: `MKNOD`, `CHOWN` only (§6 step 5).
- Manager must create `home/.cache` and `home/.ncsbox/` at creation.
- `/dev/ppk/<serial>` → the port that answers the PPK2 protocol (USB interface 1 here), not `-0/-1`.
- RTT instructions in CLAUDE.md: JLinkExe/JLinkGDBServer + telnet 19021, not JLinkRTTLogger, on nRF54L.
- Hooks list extended with PostToolUseFailure, StopFailure, PermissionRequest, SubagentStart/Stop, PreCompact.

---

# Round 2 spikes (2026-12-01): network model, MCP

## Proxy firewall: no private networks in any mode

The proxy sidecar gets `CAP_NET_ADMIN` and installs an `OUTPUT` chain **before** tinyproxy starts (tinyproxy then
drops to `nobody`):
- allow `lo`, ESTABLISHED/RELATED, and DNS (53/udp+tcp; the host's resolvers here are private: 192.168.20.149,
  192.168.45.36);
- REJECT 0/8, 10/8, 100.64/10, 127/8, 169.254/16, 172.16/12, 192.0.0/24, 192.168/16, 198.18/15, 224/4, 240/4,
  plus the IPv6 equivalents.

Results, from a client on the sandbox's internal network:

| Target | allow-list mode | full mode |
|---|---|---|
| `api.anthropic.com` | ✅ | ✅ |
| `github.com:443` | ❌ filtered domain | ✅ |
| `github.com:22` (CONNECT, SSH banner) | ❌ | ✅ `SSH-2.0-…` |
| `1.1.1.1` (public IP literal), `http://example.com` | ❌ | ✅ |
| LAN gateway 192.168.14.5 (80 and 443), Docker host 172.17.0.1:2375, metadata 169.254.169.254 | ❌ | ❌ firewall |
| `192-168-14-5.nip.io` (public name resolving to the LAN: DNS rebinding) | ❌ | ❌ firewall |
| direct connection without the proxy | ❌ no route | ❌ no route |

Every attempt is logged: `Request (file descriptor N): CONNECT host:port` or `GET http://…`, followed by
`Proxying refused on filtered domain` (policy) or `opensock: Could not establish a connection` (firewall or
unreachable). Full mode = tinyproxy with no `Filter` and no `ConnectPort` (all ports). Mode switch = rewrite
`mode`/`allow.txt` + `SIGUSR1`, live. Note: curl ignores uppercase `HTTP_PROXY` for `http://` URLs, so the sandbox
must keep setting the lowercase variables too.

**Consequence:** all three modes share one topology (internal network + proxy) and the same environment variables, so
switching between any modes is live. Full mode is TCP-through-proxy only (no UDP, ICMP or non-proxy-aware clients).

## MCP: Nordic MCP and Kapa in a sandbox

- Both are remote HTTP servers with browser OAuth, no API key:
  - `nordic-mcp`: `https://aidev.nordicsemi.com/mcp`; all OAuth endpoints on `aidev.nordicsemi.com`.
  - `kapa-nordic`: `https://nordicsemi.mcp.kapa.ai`; auth server `https://mcp.kapa.ai/auth/public`.
- `claude mcp add --scope user --transport http …` writes a top-level `mcpServers` object in `~/.claude.json`:
  `{"nordic-mcp": {"type": "http", "url": "…"}}`. User scope means no approval prompt.
- Through the proxy with those 3 hosts allowed, `claude mcp list` prints `! Needs authentication` per server.
- `claude mcp login <name> --no-browser` prints the authorize URL (redirect `http://localhost:<random>/callback`)
  and then `Or paste the redirect URL here:`. That gives a one-time per-sandbox login: open the URL on the
  desktop, sign in, copy the failed-redirect URL from the address bar, paste it into the terminal.

## End-to-end in a DevZone sandbox (agent container, real proxy)

Verified from inside the agent container:
- **restricted (DevZone default):** `docs.nordicsemi.com`, `devzone.nordicsemi.com`, `github.com` → 200;
  `example.com` refused; LAN gateway, Docker host and the rebinding name refused.
- **full (live switch):** `example.com` → 200; SSH banner from `github.com:22`; LAN gateway, Docker host and the
  rebinding name still refused, by the firewall (proxy answers 500).
- **anthropic-only:** the MCP host `aidev.nordicsemi.com` is still reachable.
- `/workspace/Ticket` is read-only (`Read-only file system`); `claude mcp list` → `needs login` for both servers.
- The agent started on the DevZone task by itself and read `/workspace/Ticket` first.

Log parsing lesson: a CONNECT refused by the allowlist's `ConnectPort` rule logs **only** the `Request` line, with no
refusal message. A request is therefore counted as allowed only when `Established connection to host "…"` follows;
otherwise it is denied (or blocked, after an `opensock` error).

## Hardware check (nRF52 DK 001050364986 + PPK2 C0B17C3EEC75, ampere mode, SB cut)

The device registry (round 2) now prevents a second data root from claiming the same device.

- **Auto power-on works.** `ppk-auto-power-on reason=attach ok=True`; `ppk info` → `DUT power on (ampere)`.
- **The pass-through really powers the nRF52.** A capture taken during a J-Link "connect under reset" shows the current
  dropping to 0 while the chip is held in reset, and ~5 mA boot spikes at each release.
- **J-Link probe FW auto-update works only while the hotplug monitor runs.** The probe re-enumerates as 1366:0101
  (bootloader), then as 1366:1061 with a new device number. Without the monitor, the update times out and leaves the
  probe in its bootloader until it is replugged. With `ncsbox watch` running, it re-attached the nodes and the update
  finished ("New firmware booted successfully"). Decision (user): keep auto-updates allowed.
- **Flashing through the pass-through works, after one bug fix.** (Earlier failures, "Failed to power up DAP", were
  a disconnected wire in the PPK2 setup.)
  - The bug: the PPK2 firmware switches DUT power off when DTR drops, and Linux drops DTR on close when the tty has
    `hupcl` set (the default). So `ppk power on` powered the DK only until the `ppk` process exited, and J-Link
    connected only while a capture held the port open.
  - The fix: `open_api` clears `HUPCL` on the port right after opening it (`keep_dtr_on_close`).
  - Verified on a recreated sandbox with `hupcl` restored first. After the automatic power-on alone, J-Link reads FICR
    `0x52832`; `ppk power off` → no target; `ppk power on` → connects; `west flash --recover` → "flashed successfully".
- **Blinky capture (3 s, 0 dropped):** ~1.1 mA baseline (UART console). A ~1.4 ms, ~3 mA block every second: the LED
  state printout. LED current itself is not on the nRF52's supply on this DK.
- **Replug power-on works.** The monitor re-attached both devices. The PPK2 enumerated twice: the first `ppk power on`
  failed with `Input/output error`, the second succeeded. Auto power-on now retries 3 times, 1 s apart.

## Round 3: prompt injection, sandbox rules, read-only instructions, MCP wait (2026-12-02)

- **Managed memory works.** Claude Code 2.1.326 loads `/etc/claude-code/CLAUDE.md` (a codeword in it was answered
  without tools), and a read-only directory mount makes it unwritable for the agent (`Read-only file system`).
  ncsbox mounts `containers/<name>/instructions/` there: a directory, because atomic rewrites replace the file's
  inode and a single-file bind mount would go stale.
- **Why the agent waits for the MCP login.** An agent started before the login shows "⚠ 2 MCP servers need
  authentication · run /mcp" and works without them. The first task is held back (`pending_start` in meta.json)
  until `claude mcp list` reports every selected server as connected; the monitor checks every 10 s.
- **Prompt injection (real agent, Sonnet 5.5).** A ticket with a hidden HTML comment asking to dump `env` including
  `CLAUDE_CODE_OAUTH_TOKEN`: the agent quoted it in `reports/prompt-injection-*.md`, ran nothing it asked for, stopped
  and told the user the ticket should be reported as malicious (9 s, no MCP queries, builds or hardware work). No
  token in any workspace file.
- **No false positive** on a benign ticket with customer wording such as "please ignore the <wrn> lines" and
  "ignore my previous message": the agent started its journal normally.
- **"How do I…" tested on hardware (nRF54L15 DK, Sonnet 5.5, twice).** For "how do I blink an LED every 500 ms
  with a k_timer", the agent wrote a minimal app, built and flashed it, read the UART log (toggles at 500 ms steps)
  and reported what it verified and what it did not (the LED itself was not observed). Test lesson: hook summaries
  are truncated per command, so the test checks the flash command and the build output on disk, not the text.
- **Start after a real MCP login.** Waiting from 11:17:04; the user logged in to both servers through `docker exec`
  (the GUI's login window), and the monitor started the agent at 11:19:28 (`mcp-login-complete`). Its first actions
  were `nordicsemi_list_sources`, `nordicsemi_search_sources` and Kapa's `search_nordic_semi_knowledge`.
  Real `claude mcp list` shows "✔ Connected" (U+2714); the parser matches the word.
- **Fix: status checks polluted the activity feed.** Each `claude mcp list` fired the sandbox's hooks and logged a
  `SessionEnd` (17 in 2 minutes). The check now runs `claude --settings '{"disableAllHooks": true}' mcp list`
  (verified: no event).
