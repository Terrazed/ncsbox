# Claude Code transcript format: observed facts (phase 3)

Observed with Claude Code **2.1.326** (interactive tmux sessions and `claude -p`). The parser in
`src/ncsbox/core/transcript.py` relies only on the facts below and ignores everything else. Scrubbed real
samples are in `tests/fixtures/transcripts/` and are covered by tests. Re-check this list when you upgrade Claude Code.

## Files

- `home/.claude/projects/<cwd-slug>/<session-uuid>.jsonl`: one file per session (`-workspace` for `/workspace`).
- `home/.claude/projects/<cwd-slug>/<session-uuid>/subagents/agent-<agentId>.jsonl`: one file per subagent
  (Agent/Task tool). Its records have `isSidechain: true` and `agentId`.

## Records used

| record | meaning | notes |
|---|---|---|
| `user`, `message.content` is a string | prompt | `origin.kind` = `human` for typed or pasted prompts |
| `user`, `message.content` is a list | `tool_result` blocks (`tool_use_id`, `content` string or blocks, `is_error`) | `toolUseResult` holds structured data. For the Agent tool it holds `agentId`, which links to the subagent file |
| `assistant` | one record **per content block** (`text`, `thinking`, `tool_use`) | records of one API message share `message.id` **and repeat the same `usage`**, so dedupe by id |
| `attachment` with `attachment.type == "queued_command"` | injected prompt, e.g. `<task-notification>` when a background subagent finishes | `commandMode: "task-notification"` |
| `system`, `subtype: "turn_duration"` | end of a turn | `durationMs`, `messageCount` |
| `cost-state` | authoritative `totalCostUSD` | **only seen with `claude -p`**. Interactive sessions do not write it, so cost is estimated |

Thinking blocks have an empty `thinking` field unless Claude Code runs with `--thinking-display summarized`.
With the flag they hold a prose **summary**. Raw thinking is never available.

## Records ignored (but counted in `Session.stats.ignored_types`)

`api-request`, `api-request-blob` (they **duplicate** request contents, including tool results, so never parse
them as conversation), `api-request-shape`, `file-history-snapshot`, `mode`, `permission-mode`, `atis-latch`,
`tools-used`, `queue-operation`, `last-prompt`, and other `attachment` types (environment, prompt snapshots,
skill listings, …).

## Usage and cost

- `usage.cache_creation.ephemeral_5m_input_tokens` / `ephemeral_1h_input_tokens` split cache writes by TTL. In the
  sample, the main agent wrote with the 1-hour TTL and the subagent with 5 minutes.
- An estimate from `src/ncsbox/core/pricing.py` reproduced Claude Code's own `cost-state` exactly
  ($0.0044841 for the `-p` fixture).
- For subscription accounts (Pro/Max/Enterprise) the figure is the *API-equivalent* cost, not a bill.

## Hook events (home/.ncsbox/events.jsonl)

`Notification` events carry `notification_type`. `idle_prompt` ("Claude is waiting for your input", sent about
60 s after a turn ends) is an idle reminder, **not** a request for input. The monitor ignores it for state and
alerts.

## Network contacts

Interactive Claude Code 2.1.326 sessions try `downloads.claude.ai` once at startup, even with
`DISABLE_AUTOUPDATER=1`. The anthropic-only proxy denies it, and the agent works normally. `claude -p` runs
(phase 1) contacted only `api.anthropic.com`.
