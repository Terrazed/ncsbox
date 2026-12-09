"""Render parsed transcripts as Markdown or self-contained HTML.

Transcript content is untrusted (agent output, tool output, file contents). The HTML
renderer therefore:
* escapes every string; assistant Markdown is converted with raw-HTML parsing disabled
  and image syntax disabled (no remote loads), and link hrefs are restricted to
  http(s)/relative/anchors;
* ships a strict Content-Security-Policy (no network, inline style/script only) as a
  second line of defence.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime
from pathlib import Path

import markdown as md_lib

from .pricing import Usage
from .transcript import Entry, Session, load_sessions

DEFAULT_MAX_OUTPUT = 4000
ORIGIN_LABEL = {
    "human": "User",
    "task-notification": "Background task finished",
    "ncsbox-notice": "ncsbox notice",
    "meta": "Meta",
}


def _fmt_ts(ts: datetime | None) -> str:
    return ts.astimezone().strftime("%Y-%m-%d %H:%M:%S") if ts else ""


def _truncate(text: str, limit: int | None) -> tuple[str, bool]:
    if limit is None or len(text) <= limit:
        return text, False
    head = text[: limit * 3 // 4]
    tail = text[-limit // 4 :]
    return f"{head}\n\n… [{len(text) - len(head) - len(tail):,} characters truncated] …\n\n{tail}", True


def _fence(text: str, lang: str = "") -> str:
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return f"{ticks}{lang}\n{text}\n{ticks}"


def usage_line(u: Usage, cost: float, estimated: bool) -> str:
    return (
        f"input {u.input_tokens:,} · output {u.output_tokens:,} · cache read {u.cache_read_tokens:,} · "
        f"cache write {u.cache_write_5m_tokens + u.cache_write_1h_tokens:,} · "
        f"{'≈ ' if estimated else ''}${cost:.4f}{' (estimate)' if estimated else ''}"
    )


# ------------------------------------------------------------------------------------- markdown


def _tool_input_md(e: Entry) -> str:
    i = e.tool_input
    if e.tool_name == "Bash" and "command" in i:
        return _fence(str(i["command"]), "bash")
    if e.tool_name in ("Edit", "MultiEdit") and "file_path" in i:
        return f"`{i['file_path']}`\n\n" + _fence(
            json.dumps({k: v for k, v in i.items() if k != "file_path"}, indent=2, ensure_ascii=False), "json"
        )
    return _fence(json.dumps(i, indent=2, ensure_ascii=False), "json")


def session_markdown(
    s: Session, full_outputs: bool = False, max_output: int = DEFAULT_MAX_OUTPUT, level: int = 2
) -> str:
    h = "#" * level
    limit = None if full_outputs else max_output
    cost, est = s.cost()
    out = [
        f"{h} Session {s.id}",
        "",
        f"*{_fmt_ts(s.started)} → {_fmt_ts(s.ended)} · models: {', '.join(s.models) or '-'} · "
        f"Claude Code {s.version or '?'}*",
        "",
        f"*{usage_line(s.usage(), cost, est)}*",
        "",
    ]
    for e in s.entries:
        if e.kind == "prompt":
            label = ORIGIN_LABEL.get(e.origin, e.origin or "User")
            quoted = "\n".join(f"> {line}" for line in e.text.splitlines() or [""])
            out += [f"{h}# {label} · {_fmt_ts(e.ts)}", "", quoted, ""]
        elif e.kind == "text":
            out += [e.text, ""]
        elif e.kind == "thinking":
            body = e.text if e.text.strip() else "*(thinking not recorded)*"
            out += ["<details><summary>Thinking</summary>", "", body, "", "</details>", ""]
        elif e.kind == "tool":
            status = "" if e.result is None else (" — **error**" if e.result.is_error else "")
            if e.result is None:
                status = " — *no result recorded*"
            out += [
                f"<details><summary>Tool: {html.escape(e.tool_name)} — {html.escape(e.tool_summary[:100])}"
                f"{status}</summary>",
                "",
                _tool_input_md(e),
                "",
            ]
            if e.result is not None:
                text, cut = _truncate(e.result.content, limit)
                out += ["Result" + (" (truncated)" if cut else "") + ":", "", _fence(text), ""]
                if e.result.images:
                    out += [f"*{e.result.images} image(s) not shown*", ""]
            if e.subagent_id and e.subagent_id in s.subagents:
                out += [session_markdown(s.subagents[e.subagent_id], full_outputs, max_output, level + 2), ""]
            out += ["</details>", ""]
        elif e.kind == "turn_end":
            out += [f"*— turn finished ({(e.duration_ms or 0) / 1000:.1f} s) —*", ""]
        elif e.kind == "compaction":
            out += ["<details><summary>Context compacted</summary>", "", e.text, "", "</details>", ""]
        elif e.kind == "notice":
            out += [f"> **{e.origin}:** {e.text}", ""]
    return "\n".join(out)


def transcript_markdown(sessions: list[Session], title: str, full_outputs: bool = False) -> str:
    total_cost = sum(s.cost()[0] for s in sessions)
    any_est = any(s.cost()[1] for s in sessions)
    usage = sum((s.usage() for s in sessions), Usage())
    head = [f"# Transcript: {title}", "", f"{len(sessions)} session(s) · {usage_line(usage, total_cost, any_est)}", ""]
    return "\n".join(head) + "\n".join(session_markdown(s, full_outputs) for s in sessions)


# ------------------------------------------------------------------------------------- HTML

_HREF = re.compile(r'href="([^"]*)"')
_SCHEME = re.compile(r"^\s*([A-Za-z][A-Za-z0-9+.-]*):")


def _safe_href(m: re.Match[str]) -> str:
    """Allow http(s), anchors and scheme-less relative links; neutralize javascript:, data:, file:, ..."""
    url = html.unescape(m.group(1))
    sch = _SCHEME.match(url)
    if sch is None or sch.group(1).lower() in ("http", "https"):
        return m.group(0)
    return 'href="#" title="link removed"'


def _make_md() -> md_lib.Markdown:
    m = md_lib.Markdown(extensions=["fenced_code", "tables", "sane_lists"])
    m.preprocessors.deregister("html_block")  # raw HTML is shown as text, never interpreted
    m.inlinePatterns.deregister("html")
    for name in ("image_link", "image_reference", "short_image_ref"):
        if name in m.inlinePatterns:
            m.inlinePatterns.deregister(name)  # no <img>: nothing may load from the network
    return m


def safe_markdown(text: str) -> str:
    m = _make_md()
    out = m.convert(text)
    return _HREF.sub(_safe_href, out)


_IMG_SRC = re.compile(r'<img([^>]*?) src="([^"]*)"[^>]*>')


def report_html(md_text: str, title: str = "Report") -> str:
    """Self-contained page for an agent report. Images are allowed only from relative paths (plots under
    ../measurements); remote/absolute/scheme URLs are dropped. Render with base URL = the report's folder."""
    m = md_lib.Markdown(extensions=["fenced_code", "tables", "sane_lists", "toc"])
    m.preprocessors.deregister("html_block")
    m.inlinePatterns.deregister("html")
    body = _HREF.sub(_safe_href, m.convert(md_text))

    def img(mm: re.Match[str]) -> str:
        src = html.unescape(mm.group(2))
        if _SCHEME.match(src) or src.startswith(("/", "//")):
            return '<span class="meta">[image removed: only relative paths are shown]</span>'
        return mm.group(0)

    body = _IMG_SRC.sub(img, body)
    csp = "default-src 'none'; style-src 'unsafe-inline'; img-src file: data:"
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
        f'content="{csp}"><title>{html.escape(title)}</title><style>{CSS}'
        f"main img{{max-width:100%}}</style></head><body><main>{body}</main></body></html>"
    )


def _pre(text: str) -> str:
    return f"<pre>{html.escape(text)}</pre>"


CSS = """
:root{--bg:#fff;--fg:#1d2433;--muted:#667085;--line:#e4e7ec;--user:#eef4ff;--tool:#f8f9fb;--err:#b42318;
--think:#faf5ff;--code:#f2f4f7;--accent:#0b5fff}
@media (prefers-color-scheme:dark){:root{--bg:#12151c;--fg:#e6e8ee;--muted:#98a2b3;--line:#2a303c;--user:#17233d;
--tool:#181c25;--err:#f97066;--think:#211a2e;--code:#1d222c;--accent:#6ea8ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 system-ui,sans-serif}
main{max-width:980px;margin:0 auto;padding:16px}header{position:sticky;top:0;background:var(--bg);
border-bottom:1px solid var(--line);padding:10px 16px;z-index:2;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
header h1{font-size:17px;margin:0 auto 0 0}input[type=search]{padding:6px 10px;border:1px solid var(--line);
border-radius:6px;background:var(--bg);color:var(--fg);min-width:220px}button{padding:6px 10px;border:1px solid var(--line);
border-radius:6px;background:var(--tool);color:var(--fg);cursor:pointer}.meta{color:var(--muted);font-size:13px}
.session{border-top:2px solid var(--line);margin-top:24px;padding-top:8px}.prompt{background:var(--user);
border-radius:8px;padding:8px 12px;margin:14px 0}.prompt .who{font-weight:600;font-size:13px}
details{border:1px solid var(--line);border-radius:8px;margin:8px 0;background:var(--tool)}
details>summary{cursor:pointer;padding:6px 10px;font-size:13px;overflow-wrap:anywhere}
details>div{padding:0 12px 10px}details.thinking{background:var(--think)}.err>summary{color:var(--err)}
pre{background:var(--code);padding:8px;border-radius:6px;overflow-x:auto;white-space:pre-wrap;
overflow-wrap:anywhere;font-size:12.5px}code{background:var(--code);padding:1px 4px;border-radius:4px}
.turn-end{color:var(--muted);font-size:12px;text-align:center;margin:10px 0}mark{background:#ffe066;color:#000}
.hidden{display:none}table{border-collapse:collapse}td,th{border:1px solid var(--line);padding:3px 8px}
a{color:var(--accent)}
"""

JS = """
const q=document.getElementById('q');
function search(){const t=q.value.trim().toLowerCase();document.querySelectorAll('mark').forEach(m=>m.replaceWith(m.textContent));
document.querySelectorAll('.item').forEach(el=>{const hit=!t||el.textContent.toLowerCase().includes(t);
el.classList.toggle('hidden',!hit);if(hit&&t){el.querySelectorAll('details').forEach(d=>d.open=true)}});}
q.addEventListener('input',search);
document.getElementById('expand').onclick=()=>document.querySelectorAll('details').forEach(d=>d.open=true);
document.getElementById('collapse').onclick=()=>document.querySelectorAll('details').forEach(d=>d.open=false);
"""


def _tool_html(e: Entry, s: Session, limit: int | None) -> str:
    err = e.result is not None and e.result.is_error
    status = " — error" if err else (" — no result recorded" if e.result is None else "")
    parts = [
        f'<details class="item tool{" err" if err else ""}"><summary><b>{html.escape(e.tool_name)}</b> '
        f"{html.escape(e.tool_summary[:160])}{status}</summary><div>"
    ]
    i = e.tool_input
    if e.tool_name == "Bash" and "command" in i:
        parts.append(_pre(str(i["command"])))
        if i.get("description"):
            parts.append(f'<div class="meta">{html.escape(str(i["description"]))}</div>')
    else:
        parts.append(_pre(json.dumps(i, indent=2, ensure_ascii=False)))
    if e.result is not None:
        text, cut = _truncate(e.result.content, limit)
        parts.append(f'<div class="meta">Result{" (truncated)" if cut else ""}</div>{_pre(text)}')
        if e.result.images:
            parts.append(f'<div class="meta">{e.result.images} image(s) not shown</div>')
    if e.subagent_id and e.subagent_id in s.subagents:
        parts.append(f'<div class="meta">Subagent {html.escape(e.subagent_id)}</div>')
        parts.append(_session_body(s.subagents[e.subagent_id], limit))
    parts.append("</div></details>")
    return "".join(parts)


def _session_body(s: Session, limit: int | None) -> str:
    out = []
    for e in s.entries:
        if e.kind == "prompt":
            label = ORIGIN_LABEL.get(e.origin, e.origin or "User")
            body = _pre(e.text) if e.origin != "human" else safe_markdown(e.text)
            out.append(
                f'<div class="item prompt"><div class="who">{html.escape(label)} '
                f'<span class="meta">{_fmt_ts(e.ts)}</span></div>{body}</div>'
            )
        elif e.kind == "text":
            out.append(f'<div class="item text">{safe_markdown(e.text)}</div>')
        elif e.kind == "thinking":
            body = safe_markdown(e.text) if e.text.strip() else '<p class="meta">(thinking not recorded)</p>'
            out.append(f'<details class="item thinking"><summary>Thinking</summary><div>{body}</div></details>')
        elif e.kind == "tool":
            out.append(_tool_html(e, s, limit))
        elif e.kind == "turn_end":
            out.append(f'<div class="turn-end">— turn finished ({(e.duration_ms or 0) / 1000:.1f} s) —</div>')
        elif e.kind == "compaction":
            out.append(f'<details class="item"><summary>Context compacted</summary><div>{_pre(e.text)}</div></details>')
        elif e.kind == "notice":
            out.append(f'<div class="item prompt"><b>{html.escape(e.origin)}</b>: {html.escape(e.text)}</div>')
    return "\n".join(out)


def transcript_html(
    sessions: list[Session], title: str, full_outputs: bool = False, max_output: int = DEFAULT_MAX_OUTPUT
) -> str:
    limit = None if full_outputs else max_output
    total = sum(s.cost()[0] for s in sessions)
    est = any(s.cost()[1] for s in sessions)
    usage = sum((s.usage() for s in sessions), Usage())
    secs = []
    for s in sessions:
        c, e = s.cost()
        secs.append(
            f'<section class="session"><h2>{html.escape(s.title)}</h2><div class="meta">'
            f"{html.escape(s.id)} · {_fmt_ts(s.started)} → {_fmt_ts(s.ended)} · "
            f"{html.escape(', '.join(s.models) or '-')} · {html.escape(usage_line(s.usage(), c, e))}</div>"
            f"{_session_body(s, limit)}</section>"
        )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>Transcript {html.escape(title)}</title><style>{CSS}</style></head><body>
<header><h1>Transcript: {html.escape(title)}</h1><input id="q" type="search" placeholder="Search…">
<button id="expand">Expand all</button><button id="collapse">Collapse all</button></header>
<main><div class="meta">{len(sessions)} session(s) · {html.escape(usage_line(usage, total, est))}</div>
{"".join(secs) or '<p class="meta">No transcript yet.</p>'}</main><script>{JS}</script></body></html>
"""


def export_transcripts(projects_dir: Path, out_dir: Path, full_outputs: bool) -> list[Path]:
    """Exporter used by core.export (signature: TranscriptExporter)."""
    sessions = load_sessions(projects_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    title = projects_dir.parent.parent.parent.name or "sandbox"  # containers/<name>/home/.claude/projects
    md = out_dir / "transcript.md"
    md.write_text(transcript_markdown(sessions, title, full_outputs))
    ht = out_dir / "transcript.html"
    ht.write_text(transcript_html(sessions, title, full_outputs))
    return [md, ht]
