"""Parser tests on scrubbed real Claude Code 2.1.326 transcripts plus synthetic edge cases."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ncsbox.core.pricing import PRICES, Usage, price_for
from ncsbox.core.transcript import find_sessions, load_sessions, parse_file, summarize_costs

FIX = Path(__file__).parents[1] / "fixtures" / "transcripts"
TOOLS_SESSION = FIX / "-workspace" / "7a300a25-a968-4faf-9839-9a0abbdc6668.jsonl"
PRINT_SESSION = FIX / "-workspace" / "dbceb046-50ea-4527-ae24-979f96e38c22.jsonl"


# ------------------------------------------------------------------------------ real fixtures


def test_real_interactive_session_structure() -> None:
    s = parse_file(TOOLS_SESSION)
    kinds = [e.kind for e in s.entries]
    assert kinds[0] == "prompt" and kinds[-1] == "turn_end"
    tools = [(e.tool_name, e.result.is_error if e.result else None) for e in s.tool_calls]
    assert tools == [("Agent", False), ("Bash", True), ("Bash", False), ("Bash", False), ("Bash", False)]
    assert s.stats.orphan_results == 0 and s.stats.malformed == 0
    assert "cat: /nonexistent" in s.tool_calls[1].result.content  # type: ignore[union-attr]
    origins = [e.origin for e in s.prompts]
    assert origins == ["human", "task-notification"]
    assert s.title.startswith("This is a test of your tooling")
    assert s.version == "2.1.326" and s.cwd == "/workspace/app"  # last cwd seen (agent ran `cd`)


def test_subagent_linked_to_agent_call() -> None:
    s = parse_file(TOOLS_SESSION)
    agent_call = s.tool_calls[0]
    assert agent_call.subagent_id == "af2de43d91afb010b"
    sub = s.subagents["af2de43d91afb010b"]
    assert [e.tool_name for e in sub.tool_calls] == ["Read"]
    assert any(e.kind == "text" for e in sub.entries)
    assert sub.usage().output_tokens > 0


def test_usage_deduplicated_per_message_id() -> None:
    """The first API message is split over 4 records that each repeat usage(output=512)."""
    s = parse_file(TOOLS_SESSION)
    own = s.usage(include_subagents=False)
    assert own.output_tokens == 512 + 419 + 467
    # main agent caches with the 1-hour TTL, the subagent with 5 minutes (observed for real)
    assert own.cache_write_1h_tokens == 9063 and own.cache_write_5m_tokens == 0
    assert s.subagents["af2de43d91afb010b"].usage().cache_write_5m_tokens > 0


def test_thinking_summary_recorded() -> None:
    s = parse_file(TOOLS_SESSION)
    th = [e for e in s.entries if e.kind == "thinking"]
    assert len(th) == 1 and not th[0].redacted and "configurable" in th[0].text


def test_reported_cost_matches_estimate() -> None:
    """`claude -p` wrote cost-state=$0.0045; our price table reproduces it from usage."""
    s = parse_file(PRINT_SESSION)
    reported, est = s.cost()
    assert not est and reported == pytest.approx(0.0044841, abs=1e-9)
    assert s.estimated_cost()[0] == pytest.approx(reported, rel=0.01)


def test_load_sessions_and_find(tmp_path: Path) -> None:
    files = find_sessions(FIX)
    assert {f.name for f in files} == {TOOLS_SESSION.name, PRINT_SESSION.name}  # subagent files excluded
    sessions = load_sessions(FIX)
    assert [s.started for s in sessions] == sorted(s.started for s in sessions)  # type: ignore[type-var]
    tot = summarize_costs(sessions)
    assert tot.sessions == 2 and tot.estimated and tot.unknown_models == []
    assert load_sessions(tmp_path / "missing") == []


# ------------------------------------------------------------------------------ synthetic edge cases


def write(tmp_path: Path, records: list[object], raw_lines: list[str] = ()) -> Path:
    p = tmp_path / "proj" / "sess.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join([json.dumps(r) for r in records] + list(raw_lines)) + "\n")
    return p


def asst(
    mid: str,
    blocks: list[dict[str, object]],
    model: str = "claude-sonnet-5-5",
    uid: str | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, object]:
    return {
        "type": "assistant",
        "uuid": uid or f"u-{mid}-{blocks[0].get('type')}",
        "timestamp": "2026-11-27T10:00:00Z",
        "message": {"id": mid, "model": model, "content": blocks, "usage": usage or {"output_tokens": 10}},
    }


def test_tolerates_garbage(tmp_path: Path) -> None:
    p = write(
        tmp_path,
        [
            {"type": "user", "uuid": "a", "message": {"content": "hi"}},
            {"type": "brand-new-record-type", "x": 1},
            {"type": "assistant", "uuid": "b"},  # no message at all
            {"type": "user", "uuid": "c", "message": {"content": [{"type": "tool_result", "tool_use_id": "nope"}]}},
            asst("m1", [{"type": "future_block", "data": 1}]),
            ["not", "a", "dict"],
        ],
        raw_lines=["{broken json", ""],
    )
    s = parse_file(p)
    assert [e.kind for e in s.entries] == ["prompt"]
    assert s.stats.malformed == 2 and s.stats.orphan_results == 1
    assert s.stats.ignored_types["brand-new-record-type"] == 1 and s.stats.unknown_blocks["future_block"] == 1


def test_duplicate_uuid_records_ignored(tmp_path: Path) -> None:
    rec = {"type": "user", "uuid": "same", "message": {"content": "once"}}
    assert len(parse_file(write(tmp_path, [rec, rec])).prompts) == 1


def test_redacted_and_omitted_thinking(tmp_path: Path) -> None:
    s = parse_file(
        write(
            tmp_path,
            [
                asst("m", [{"type": "thinking", "thinking": "", "signature": "x"}]),
                asst("n", [{"type": "redacted_thinking", "data": "..."}]),
            ],
        )
    )
    assert [(e.kind, e.redacted) for e in s.entries] == [("thinking", True), ("thinking", True)]


def test_tool_without_result_and_images(tmp_path: Path) -> None:
    s = parse_file(
        write(
            tmp_path,
            [
                asst("m", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "sleep 99"}}]),
                asst("n", [{"type": "tool_use", "id": "t2", "name": "Read", "input": "not-a-dict"}]),
                {
                    "type": "user",
                    "uuid": "r",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t2",
                                "content": [{"type": "text", "text": "png"}, {"type": "image", "source": {}}],
                            }
                        ]
                    },
                },
            ],
        )
    )
    t1, t2 = s.tool_calls
    assert t1.result is None and t1.tool_summary == "sleep 99"
    assert t2.tool_input == {} and t2.result.images == 1 and t2.result.content == "png"  # type: ignore[union-attr]


def test_compaction_and_notices(tmp_path: Path) -> None:
    s = parse_file(
        write(
            tmp_path,
            [
                {
                    "type": "user",
                    "uuid": "a",
                    "isCompactSummary": True,
                    "message": {"content": "Summary of earlier work"},
                },
                {"type": "system", "uuid": "b", "subtype": "compact_boundary", "content": "Conversation compacted"},
                {"type": "summary", "summary": "Fixed the UART bug"},
                {"type": "system", "uuid": "c", "level": "error", "content": "API Error: 529 overloaded"},
                {"type": "user", "uuid": "d", "message": {"content": "[ncsbox notice] Hardware attached"}},
            ],
        )
    )
    assert [e.kind for e in s.entries] == ["compaction", "compaction", "compaction", "notice", "prompt"]
    assert s.entries[-1].origin == "ncsbox-notice"


def test_unknown_model_cost(tmp_path: Path) -> None:
    s = parse_file(
        write(
            tmp_path,
            [
                asst(
                    "m",
                    [{"type": "text", "text": "x"}],
                    model="claude-future-9",
                    usage={"input_tokens": 1000, "output_tokens": 1000},
                )
            ],
        )
    )
    cost, unknown = s.estimated_cost()
    assert cost == 0.0 and unknown == ["claude-future-9"]
    cost, _ = s.estimated_cost({"claude-future-9": [1.0, 2.0, 0.1]})
    assert cost == pytest.approx(0.003)


# ------------------------------------------------------------------------------ pricing


def test_price_lookup_and_cache_multipliers() -> None:
    p = price_for("claude-sonnet-5-5")
    assert p is PRICES["claude-sonnet-5-5"] and p.write_5m == 2.5 and p.write_1h == 4.0
    assert price_for("claude-opus-5-5-fast-preview") is PRICES["claude-opus-5-5"]  # longest prefix
    assert price_for("claude-opus-5") is PRICES["claude-opus-5"]
    assert price_for("gpt-x") is None


def test_usage_from_api_breakdown() -> None:
    u = Usage.from_api(
        {
            "input_tokens": 2,
            "output_tokens": 100,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 300,
            "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 200},
        }
    )
    assert (u.cache_write_5m_tokens, u.cache_write_1h_tokens, u.total_input) == (100, 200, 1302)
    legacy = Usage.from_api({"cache_creation_input_tokens": 50})
    assert legacy.cache_write_5m_tokens == 50
    assert Usage.from_api(None) == Usage()
