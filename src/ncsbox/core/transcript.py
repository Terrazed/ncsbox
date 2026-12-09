"""Tolerant parser for Claude Code transcripts (home/.claude/projects/<cwd-slug>/<session>.jsonl).

Format facts established from real files (Claude Code 2.1.326, docs/spikes.md and phase 3):
* One JSON object per line; many record types. Only `user`, `assistant`, `system`,
  `attachment` (queued_command) and `cost-state` matter here; everything else
  (api-request*, file-history-snapshot, mode, ...) is ignored and counted.
* An assistant API message is split over several records, one per content block, that
  share `message.id` and repeat the same `usage` → usage is deduplicated by message id.
* Tool results arrive in `user` records as `tool_result` blocks keyed by `tool_use_id`;
  `toolUseResult` holds structured data (for the Agent tool: `agentId`).
* Subagents write `<session>/subagents/agent-<agentId>.jsonl` (records have isSidechain=true).
* Background task completions come back as `attachment.type == "queued_command"`.
* Thinking blocks are empty unless the session ran with `--thinking-display summarized`.
Unknown or malformed input never raises; it is skipped and reported in `Session.stats`.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from .pricing import Usage, price_for

USED_TYPES = {"user", "assistant", "system", "attachment", "cost-state", "summary"}


# ------------------------------------------------------------------------------------------ entries


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    images: int = 0
    structured: Any = None


@dataclass
class Entry:
    kind: Literal["prompt", "text", "thinking", "tool", "turn_end", "compaction", "notice"]
    ts: datetime | None = None
    text: str = ""
    origin: str = ""  # prompt: human | task-notification | ncsbox-notice | meta ...
    redacted: bool = False  # thinking: redacted or omitted (empty)
    tool_id: str = ""
    tool_name: str = ""
    tool_input: dict[str, Any] = field(default_factory=dict)
    result: ToolResult | None = None
    subagent_id: str | None = None
    duration_ms: int | None = None
    model: str = ""

    @property
    def tool_summary(self) -> str:
        i = self.tool_input
        for k in ("command", "file_path", "pattern", "description", "url", "query", "prompt", "path"):
            if isinstance(i.get(k), str) and i[k]:
                return str(i[k])
        return json.dumps(i)[:200] if i else ""


@dataclass
class Stats:
    lines: int = 0
    malformed: int = 0
    ignored_types: Counter[str] = field(default_factory=Counter)
    unknown_blocks: Counter[str] = field(default_factory=Counter)
    orphan_results: int = 0


@dataclass
class Session:
    id: str
    path: Path
    entries: list[Entry] = field(default_factory=list)
    subagents: dict[str, Session] = field(default_factory=dict)
    usage_by_model: dict[str, Usage] = field(default_factory=dict)
    reported_cost_usd: float | None = None
    started: datetime | None = None
    ended: datetime | None = None
    version: str = ""
    cwd: str = ""
    stats: Stats = field(default_factory=Stats)

    # -- derived
    @property
    def models(self) -> list[str]:
        return sorted(self.usage_by_model)

    def usage(self, include_subagents: bool = True) -> Usage:
        u = sum(self.usage_by_model.values(), Usage())
        if include_subagents:
            for s in self.subagents.values():
                u = u + s.usage()
        return u

    def estimated_cost(
        self, overrides: dict[str, list[float]] | None = None, include_subagents: bool = True
    ) -> tuple[float, list[str]]:
        """(USD, models without a known price)."""
        total, unknown = 0.0, []
        for model, u in self.usage_by_model.items():
            p = price_for(model, overrides)
            if p is None:
                unknown.append(model)
            else:
                total += u.cost(p)
        if include_subagents:
            for s in self.subagents.values():
                c, unk = s.estimated_cost(overrides)
                total += c
                unknown += unk
        return total, sorted(set(unknown))

    def cost(self, overrides: dict[str, list[float]] | None = None) -> tuple[float, bool]:
        """(USD, is_estimate). Prefers Claude Code's own cost-state when present."""
        if self.reported_cost_usd is not None:  # Claude Code's total already covers its subagents
            return self.reported_cost_usd, False
        return self.estimated_cost(overrides)[0], True

    @property
    def tool_calls(self) -> list[Entry]:
        return [e for e in self.entries if e.kind == "tool"]

    @property
    def prompts(self) -> list[Entry]:
        return [e for e in self.entries if e.kind == "prompt"]

    @property
    def title(self) -> str:
        first = next((e.text for e in self.entries if e.kind == "prompt" and e.origin == "human"), "")
        return " ".join(first.split())[:80] or self.id


# ------------------------------------------------------------------------------------------ parsing


def _ts(v: Any) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def _result_text(content: Any) -> tuple[str, int]:
    if isinstance(content, str):
        return content, 0
    if isinstance(content, list):
        parts, images = [], 0
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(str(b.get("text", "")))
            elif isinstance(b, dict) and b.get("type") == "image":
                images += 1
            elif isinstance(b, dict) and b.get("type") == "tool_reference":
                parts.append(f"[tool: {b.get('tool_name', '?')}]")
        return "\n".join(parts), images
    return ("" if content is None else json.dumps(content)), 0


class _Builder:
    def __init__(self, session: Session) -> None:
        self.s = session
        self.tools: dict[str, Entry] = {}
        self.seen_uuids: set[str] = set()
        self.msg_usage: dict[str, tuple[str, Usage]] = {}  # message.id -> (model, usage); last wins

    def add(self, r: dict[str, Any]) -> None:
        typ = r.get("type")
        if typ not in USED_TYPES:
            self.s.stats.ignored_types[str(typ)] += 1
            return
        uid = r.get("uuid")
        if isinstance(uid, str):
            if uid in self.seen_uuids:
                return  # duplicate record (resume / rewrite)
            self.seen_uuids.add(uid)
        ts = _ts(r.get("timestamp"))
        if ts:
            self.s.started = min(self.s.started or ts, ts)
            self.s.ended = max(self.s.ended or ts, ts)
        self.s.version = r.get("version") or self.s.version
        self.s.cwd = r.get("cwd") or self.s.cwd
        handler = getattr(self, f"_{str(typ).replace('-', '_')}")
        handler(r, ts)

    def _assistant(self, r: dict[str, Any], ts: datetime | None) -> None:
        msg = r.get("message") or {}
        model = str(msg.get("model") or "unknown")
        if mid := msg.get("id"):
            self.msg_usage[str(mid)] = (model, Usage.from_api(msg.get("usage")))
        content = msg.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text":
                if str(b.get("text", "")).strip():
                    self.s.entries.append(Entry("text", ts, text=str(b["text"]), model=model))
            elif bt == "thinking":
                t = str(b.get("thinking") or "")
                self.s.entries.append(Entry("thinking", ts, text=t, redacted=not t.strip(), model=model))
            elif bt == "redacted_thinking":
                self.s.entries.append(Entry("thinking", ts, redacted=True, model=model))
            elif bt in ("tool_use", "server_tool_use"):
                e = Entry(
                    "tool",
                    ts,
                    tool_id=str(b.get("id", "")),
                    tool_name=str(b.get("name", "?")),
                    tool_input=inp if isinstance(inp := b.get("input"), dict) else {},
                    model=model,
                )
                self.tools[e.tool_id] = e
                self.s.entries.append(e)
            else:
                self.s.stats.unknown_blocks[str(bt)] += 1

    def _user(self, r: dict[str, Any], ts: datetime | None) -> None:
        msg = r.get("message") or {}
        content = msg.get("content")
        origin = str((r.get("origin") or {}).get("kind") or ("meta" if r.get("isMeta") else "human"))
        if r.get("isCompactSummary"):
            self.s.entries.append(Entry("compaction", ts, text=_result_text(content)[0]))
            return
        if isinstance(content, str):
            self._prompt(content, origin, ts)
            return
        texts = []
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                text, images = _result_text(b.get("content"))
                res = ToolResult(text, bool(b.get("is_error")), images, r.get("toolUseResult"))
                e = self.tools.get(str(b.get("tool_use_id")))
                if e is None:
                    self.s.stats.orphan_results += 1
                    continue
                e.result = res
                tur = r.get("toolUseResult")
                if isinstance(tur, dict) and tur.get("agentId"):
                    e.subagent_id = str(tur["agentId"])
            elif b.get("type") == "text":
                texts.append(str(b.get("text", "")))
            elif b.get("type") == "image":
                texts.append("[image]")
        if texts:
            self._prompt("\n".join(texts), origin, ts)

    def _prompt(self, text: str, origin: str, ts: datetime | None) -> None:
        if text.startswith("[ncsbox notice]"):
            origin = "ncsbox-notice"
        elif text.lstrip().startswith("<task-notification>"):
            origin = "task-notification"
        self.s.entries.append(Entry("prompt", ts, text=text, origin=origin))

    def _attachment(self, r: dict[str, Any], ts: datetime | None) -> None:
        a = r.get("attachment") or {}
        if a.get("type") == "queued_command" and a.get("prompt"):
            origin = str(a.get("commandMode") or (a.get("origin") or {}).get("kind") or "queued")
            self._prompt(str(a["prompt"]), origin, ts)

    def _system(self, r: dict[str, Any], ts: datetime | None) -> None:
        if r.get("subtype") == "turn_duration":
            self.s.entries.append(Entry("turn_end", ts, duration_ms=int(r.get("durationMs") or 0)))
        elif r.get("subtype") == "compact_boundary":
            self.s.entries.append(Entry("compaction", ts, text=str(r.get("content") or "context compacted")))
        elif isinstance(r.get("content"), str) and r.get("level") in ("warning", "error"):
            self.s.entries.append(Entry("notice", ts, text=str(r["content"]), origin=str(r.get("level"))))

    def _summary(self, r: dict[str, Any], ts: datetime | None) -> None:
        if r.get("summary"):
            self.s.entries.append(Entry("compaction", ts, text=str(r["summary"])))

    def _cost_state(self, r: dict[str, Any], ts: datetime | None) -> None:
        v = r.get("totalCostUSD")
        if isinstance(v, int | float):
            self.s.reported_cost_usd = float(v)

    def finish(self) -> None:
        for model, u in self.msg_usage.values():
            self.s.usage_by_model[model] = self.s.usage_by_model.get(model, Usage()) + u


def parse_file(path: Path) -> Session:
    s = Session(id=path.stem, path=path)
    b = _Builder(s)
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return s
    for line in lines:
        if not line.strip():
            continue
        s.stats.lines += 1
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            s.stats.malformed += 1
            continue
        if isinstance(r, dict):
            try:
                b.add(r)
            except Exception:  # tolerate any unexpected shape in one record
                s.stats.malformed += 1
        else:
            s.stats.malformed += 1
    b.finish()
    sub_dir = path.with_suffix("") / "subagents"
    if sub_dir.is_dir():
        for f in sorted(sub_dir.glob("agent-*.jsonl")):
            sub = parse_file(f)
            s.subagents[f.stem.removeprefix("agent-")] = sub
    return s


def find_sessions(projects_dir: Path) -> list[Path]:
    """Top-level session files under projects/<slug>/, oldest first (subagent files excluded)."""
    if not projects_dir.is_dir():
        return []
    files = [p for p in projects_dir.glob("*/*.jsonl") if p.is_file()]
    return sorted(files, key=lambda p: p.stat().st_mtime)


def load_sessions(projects_dir: Path) -> list[Session]:
    sessions = [parse_file(p) for p in find_sessions(projects_dir)]
    return sorted(sessions, key=lambda s: s.started or datetime.max.replace(tzinfo=UTC))


@dataclass
class CostSummary:
    sessions: int
    usage: Usage
    cost_usd: float
    estimated: bool
    unknown_models: list[str]


def summarize_costs(sessions: list[Session], overrides: dict[str, list[float]] | None = None) -> CostSummary:
    u, total, est, unknown = Usage(), 0.0, False, []
    for s in sessions:
        u = u + s.usage()
        c, e = s.cost(overrides)
        total += c
        est = est or e
        unknown += s.estimated_cost(overrides)[1]
    return CostSummary(len(sessions), u, total, est, sorted(set(unknown)))
