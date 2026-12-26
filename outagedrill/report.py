"""Terminal and HTML reporting for drill runs."""

from __future__ import annotations

import html
import os
import sys
from typing import Any, Sequence

from . import __version__
from .demo import DemoReport
from .runner import RunResult

_RESET = "\x1b[0m"
_GREEN = "\x1b[32m"
_RED = "\x1b[31m"
_YELLOW = "\x1b[33m"
_CYAN = "\x1b[36m"
_DIM = "\x1b[2m"
_BOLD = "\x1b[1m"


def supports_color(stream: Any = None) -> bool:
    target = stream if stream is not None else sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    try:
        return bool(target.isatty())
    except Exception:
        return False


def _paint(text: str, code: str, enabled: bool) -> str:
    return f"{code}{text}{_RESET}" if enabled else text


def _pass_fail(passed: bool, color: bool) -> str:
    if passed:
        return _paint("PASS", _GREEN, color)
    return _paint("FAIL", _RED, color)


def _exit_label(result: RunResult) -> str:
    if result.timed_out or result.exit_code is None:
        return "timeout"
    return str(result.exit_code)


def _status_label(status: Any) -> str:
    if isinstance(status, str):
        return status.upper()
    if status is None:
        return "PENDING"
    return str(status)


def _status_color(status: Any) -> str:
    if isinstance(status, int):
        if 200 <= status < 300:
            return _GREEN
        if 400 <= status < 500:
            return _YELLOW
        return _RED
    return _RED


def _request_label(request: dict[str, Any]) -> str:
    count = "stream" if request.get("stream") else "json"
    return f"{request.get('model', '?')} ({count})"


def _fit(value: Any, width: int) -> str:
    text = str(value)
    if len(text) <= width:
        return text.ljust(width)
    if width <= 1:
        return text[:width]
    return text[: width - 1] + "…"


def _request_table(requests: Sequence[dict[str, Any]], color: bool = False) -> list[str]:
    if not requests:
        return ["  (no requests reached the proxy)"]

    header = ["#", "time", "status", "fault", "model", "path"]
    rows: list[list[str]] = []
    for item in requests:
        rows.append(
            [
                str(item.get("index", "")),
                f"{float(item.get('started_at') or 0.0):.2f}s",
                _status_label(item.get("status")),
                str(item.get("fault", "")),
                str(item.get("model", "")),
                str(item.get("path", "")),
            ]
        )

    widths = [len(col) for col in header]
    caps = [4, 7, 9, 20, 28, 48]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = min(caps[i], max(widths[i], len(cell)))

    def fmt_row(cells: Sequence[str]) -> str:
        return "  " + "  ".join(_fit(cells[i], widths[i]) for i in range(len(header))).rstrip()

    lines = [fmt_row(header)]
    for raw, row in zip(requests, rows):
        fitted = [_fit(cell, widths[i]) for i, cell in enumerate(row)]
        colored = list(fitted)
        colored[2] = _paint(fitted[2], _status_color(raw.get("status")), color)
        lines.append("  " + "  ".join(colored).rstrip())
    return lines


def _checks_lines(result: RunResult, *, color: bool, only_failures: bool = False) -> list[str]:
    lines: list[str] = []
    for check in result.checks:
        if only_failures and check.passed:
            continue
        mark = _pass_fail(check.passed, color)
        lines.append(f"  {mark}  {check.description}: {check.detail}")
    return lines


def render_run_text(result: RunResult, *, color: bool = False, verbose: bool = False) -> str:
    """Render one drill run for the terminal."""

    lines: list[str] = []
    summary = (
        f"mode={result.mode} · duration={result.duration_seconds:.2f}s · "
        f"requests={len(result.requests)} · exit={_exit_label(result)}"
    )
    lines.append(f"{_pass_fail(result.passed, color)}  {_paint(result.plan_name, _BOLD, color)}  {_paint(summary, _DIM, color)}")
    description = result.plan_description.strip()
    if description:
        lines.append(f"  {description}")
    lines.append("")
    lines.append(f"  {_paint('requests', _BOLD, color)}")
    lines.extend(_request_table(result.requests, color=color))
    lines.append("")
    lines.append(f"  {_paint('checks', _BOLD, color)}")
    lines.extend(_checks_lines(result, color=color))
    if result.timed_out:
        lines.append(f"  {_paint('note', _YELLOW, color)}: command was killed after the drill timeout")
    if verbose and result.stdout.strip():
        lines.append("")
        lines.append(f"  {_paint('stdout', _BOLD, color)}")
        lines.extend("    " + line for line in result.stdout.rstrip().splitlines())
    if verbose and result.stderr.strip():
        lines.append("")
        lines.append(f"  {_paint('stderr', _BOLD, color)}")
        lines.extend("    " + line for line in result.stderr.rstrip().splitlines())
    return "\n".join(lines)


def _route_summary(result: RunResult) -> str:
    if not result.requests:
        return "no requests"
    chain = " → ".join(_status_label(item.get("status")) for item in result.requests)
    return f"HTTP {chain}"


def _one_line(result: RunResult, color: bool) -> str:
    mark = _pass_fail(result.passed, color)
    count = len(result.requests)
    noun = "request" if count == 1 else "requests"
    text = f"{mark}  exit {_exit_label(result)} · {count} {noun} · {result.duration_seconds:.2f}s · {_route_summary(result)}"
    return text


def render_demo_text(report: DemoReport, *, color: bool = False, verbose: bool = False) -> str:
    """Render the built-in demo summary table with per-drill detail."""

    lines: list[str] = []
    title = _paint("OutageDrill demo", _BOLD, color)
    lines.append(f"{title} — {report.total} drills × 2 agents, no API key, no network")
    lines.append("")

    for position, entry in enumerate(report.entries, start=1):
        lines.append(f"  [{position}/{report.total}] {_paint(entry.drill_id, _BOLD, color)}")
        if entry.plan.description:
            lines.append(f"        {_paint(entry.plan.description, _DIM, color)}")
        for agent_label, result in (("naive-agent   ", entry.naive), ("hardened-agent", entry.hardened)):
            label = _paint(agent_label, _BOLD, color)
            lines.append(f"        {label}  {_one_line(result, color)}")
            failure_lines = _checks_lines(result, color=color, only_failures=True)
            if failure_lines:
                lines.extend("          " + line.strip() for line in failure_lines)
            if verbose and result.passed:
                lines.extend("          " + line.strip() for line in _checks_lines(result, color=color))
        if position != report.total:
            lines.append("")

    lines.append("")
    naive = report.naive_passed
    hardened = report.hardened_passed
    if report.passed:
        summary = (
            f"naive-agent passed {naive}/{report.total} · hardened-agent passed {hardened}/{report.total} — "
            "drills found the gaps and the fixes"
        )
        lines.append(_paint(f"Result: {summary}", _GREEN, color))
    else:
        summary = f"naive-agent passed {naive}/{report.total} · hardened-agent passed {hardened}/{report.total}"
        lines.append(_paint(f"Result: {summary} — expected naive to fail every drill and hardened to pass every drill", _RED, color))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------

_CSS = """
:root {
  --bg: #f3f4f6; --card: #ffffff; --ink: #111827; --muted: #667085; --line: #e4e7ec;
  --accent: #d9480f; --accent-soft: #fff1e8; --green: #087f5b; --green-soft: #e6f7f0;
  --red: #c92a2a; --red-soft: #fdecec; --amber: #9a6700; --amber-soft: #fff7e0;
  --code: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font-family: var(--sans); line-height: 1.5; }
.wrap { max-width: 1080px; margin: 0 auto; padding: 36px 22px 56px; }
header.top { background: #101828; color: #f8fafc; border-radius: 18px; padding: 30px 32px; position: relative; overflow: hidden; }
header.top::after { content: ""; position: absolute; inset: auto 0 0 0; height: 5px; background: linear-gradient(90deg, #f08c00, #d9480f 55%, #c92a2a); }
.eyebrow { font-family: var(--code); font-size: 12px; letter-spacing: .16em; text-transform: uppercase; color: #fdba74; margin: 0 0 8px; }
h1 { margin: 0 0 8px; font-size: clamp(26px, 4vw, 38px); line-height: 1.15; letter-spacing: -0.02em; }
header.top p.sub { margin: 0; color: #cbd5e1; max-width: 72ch; }
.verdict { display: inline-flex; align-items: center; gap: 8px; margin-top: 18px; padding: 7px 12px; border-radius: 999px; font-weight: 650; font-size: 14px; }
.verdict.ok { background: rgba(16, 185, 129, .16); color: #a7f3d0; }
.verdict.bad { background: rgba(248, 113, 113, .18); color: #fecaca; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin: 18px 0 28px; }
.stat { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 14px 16px; }
.stat .k { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .07em; }
.stat .v { font-size: 26px; font-weight: 700; letter-spacing: -0.02em; margin-top: 2px; }
.run { background: var(--card); border: 1px solid var(--line); border-radius: 16px; margin: 0 0 22px; overflow: hidden; }
.run-head { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; padding: 18px 22px 14px; border-bottom: 1px solid var(--line); }
.run-head h2 { margin: 0; font-size: 19px; letter-spacing: -0.01em; flex: 1 1 auto; min-width: 200px; }
.pill { display: inline-block; border-radius: 999px; padding: 3px 10px; font-size: 12px; font-weight: 700; letter-spacing: .04em; }
.pill.pass { color: var(--green); background: var(--green-soft); }
.pill.fail { color: var(--red); background: var(--red-soft); }
.run-desc { margin: 0; padding: 12px 22px 0; color: var(--muted); font-size: 14px; }
.chips { display: flex; flex-wrap: wrap; gap: 8px; padding: 12px 22px 4px; }
.chip { font-family: var(--code); font-size: 12px; background: #f8fafc; border: 1px solid var(--line); border-radius: 8px; padding: 3px 8px; color: #344054; }
.run-body { padding: 14px 22px 20px; }
h3 { margin: 16px 0 8px; font-size: 13px; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); }
.table-wrap { overflow-x: auto; border: 1px solid var(--line); border-radius: 10px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th { text-align: left; font-size: 11px; letter-spacing: .07em; text-transform: uppercase; color: var(--muted); background: #f9fafb; padding: 8px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }
td { padding: 8px 10px; border-bottom: 1px solid #f0f2f5; vertical-align: top; }
tr:last-child td { border-bottom: 0; }
td.mono, .mono { font-family: var(--code); font-size: 12px; }
td.path { word-break: break-all; }
.badge { display: inline-block; font-family: var(--code); font-size: 11px; font-weight: 700; border-radius: 6px; padding: 2px 6px; }
.badge.s2 { background: var(--green-soft); color: var(--green); }
.badge.s4 { background: var(--amber-soft); color: var(--amber); }
.badge.s5, .badge.sx { background: var(--red-soft); color: var(--red); }
.fault-injected { color: var(--accent); font-weight: 650; }
ul.checks { list-style: none; padding: 0; margin: 0; display: grid; gap: 7px; }
ul.checks li { display: grid; grid-template-columns: 52px 1fr; gap: 10px; align-items: baseline; padding: 9px 11px; border-radius: 10px; background: #f9fafb; border: 1px solid var(--line); font-size: 14px; }
ul.checks li .mark { font-family: var(--code); font-weight: 700; font-size: 12px; }
ul.checks li.ok .mark { color: var(--green); }
ul.checks li.bad { background: #fff8f8; border-color: #f6d4d4; }
ul.checks li.bad .mark { color: var(--red); }
ul.checks li .detail { display: block; color: var(--muted); font-size: 13px; }
details { margin-top: 14px; border: 1px solid var(--line); border-radius: 10px; padding: 8px 12px; background: #fcfcfd; }
summary { cursor: pointer; font-size: 13px; font-weight: 600; color: #344054; }
pre { font-family: var(--code); font-size: 12px; line-height: 1.5; white-space: pre-wrap; word-break: break-word; margin: 10px 0 4px; color: #1f2937; }
.empty { color: var(--muted); font-size: 13px; margin: 4px 0; }
footer { color: var(--muted); font-size: 12px; text-align: center; margin-top: 26px; }
footer a { color: inherit; }
@media print { body { background: #fff; } .wrap { padding: 0; max-width: none; } .run { break-inside: avoid; } details { display: none; } }
"""


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _clip(text: str, limit: int = 12000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… ({len(text) - limit} more characters truncated)"


def _badge_status(status: Any) -> str:
    if isinstance(status, int):
        if 200 <= status < 300:
            cls = "s2"
        elif 300 <= status < 500:
            cls = "s4"
        else:
            cls = "s5"
    else:
        cls = "sx"
    return f'<span class="badge {cls}">{_esc(_status_label(status))}</span>'


def _render_html_run(run: dict[str, Any]) -> str:
    passed = bool(run.get("passed"))
    title = run.get("label") or run.get("plan") or "drill"
    pill = f'<span class="pill {"pass" if passed else "fail"}">{"PASS" if passed else "FAIL"}</span>'
    parts: list[str] = ['<section class="run">']
    parts.append(f'<div class="run-head"><h2>{_esc(title)}</h2>{pill}</div>')
    description = run.get("description") or ""
    if description and not run.get("label"):
        parts.append(f'<p class="run-desc">{_esc(description)}</p>')

    exit_text = "timeout" if run.get("timed_out") else str(run.get("exit_code"))
    requests = run.get("requests") or []
    chips = [
        f"plan: {run.get('plan', '')}",
        f"mode: {run.get('mode', '')}",
        f"exit: {exit_text}",
        f"duration: {float(run.get('duration_seconds') or 0.0):.2f}s",
        f"requests: {len(requests)}",
    ]
    if run.get("upstream"):
        chips.append(f"upstream: {run.get('upstream')}")
    parts.append('<div class="chips">' + "".join(f'<span class="chip">{_esc(chip)}</span>' for chip in chips) + "</div>")
    parts.append('<div class="run-body">')

    if description and run.get("label"):
        parts.append(f'<p class="run-desc" style="padding:0;margin:0 0 10px">{_esc(description)}</p>')

    parts.append("<h3>Requests observed</h3>")
    if requests:
        rows: list[str] = []
        for item in requests:
            injected = bool(item.get("injected"))
            fault_label = _esc(item.get("label") or item.get("fault") or "")
            fault_cell = f'<span class="{"fault-injected" if injected else ""}">{fault_label}</span>'
            stream_label = "stream" if item.get("stream") else "json"
            start = float(item.get("started_at") or 0.0)
            duration = item.get("duration_ms")
            dur_text = f"{float(duration):.0f} ms" if isinstance(duration, (int, float)) else "—"
            rows.append(
                "<tr>"
                f'<td class="mono">{_esc(item.get("index"))}</td>'
                f'<td class="mono">{start:.2f}s</td>'
                f"<td>{_badge_status(item.get('status'))}</td>"
                f"<td>{fault_cell}</td>"
                f'<td class="mono">{_esc(item.get("model"))}</td>'
                f'<td class="mono">{_esc(stream_label)}</td>'
                f'<td class="mono path">{_esc(item.get("path"))}</td>'
                f'<td class="mono">{_esc(dur_text)}</td>'
                "</tr>"
            )
        parts.append(
            '<div class="table-wrap"><table><thead><tr>'
            "<th>#</th><th>start</th><th>status</th><th>injected step</th><th>model</th><th>body</th><th>path</th><th>handled in</th>"
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
        )
    else:
        parts.append('<p class="empty">No requests reached the proxy.</p>')

    parts.append("<h3>Wire checks</h3>")
    checks = run.get("checks") or []
    if checks:
        items_html: list[str] = []
        for check in checks:
            ok = bool(check.get("passed"))
            items_html.append(
                f'<li class="{"ok" if ok else "bad"}"><span class="mark">{"PASS" if ok else "FAIL"}</span>'
                f'<span>{_esc(check.get("description"))}<span class="detail">{_esc(check.get("detail"))}</span></span></li>'
            )
        parts.append('<ul class="checks">' + "".join(items_html) + "</ul>")
    else:
        parts.append('<p class="empty">No checks were configured.</p>')

    stdout = run.get("stdout") or ""
    stderr = run.get("stderr") or ""
    if stdout.strip() or stderr.strip():
        out_lines = len(stdout.splitlines())
        err_lines = len(stderr.splitlines())
        parts.append(
            f"<details><summary>Captured agent output · stdout {out_lines} line(s) · stderr {err_lines} line(s)</summary>"
            + (f"<pre>{_esc(_clip(stdout))}</pre>" if stdout.strip() else "")
            + (f"<pre>{_esc(_clip(stderr))}</pre>" if stderr.strip() else "")
            + "</details>"
        )
    parts.append("</div></section>")
    return "".join(parts)


def render_html(
    runs: Sequence[dict[str, Any]],
    *,
    title: str,
    subtitle: str = "",
    verdict_text: str | None = None,
    verdict_ok: bool = True,
) -> str:
    """Render a self-contained HTML report for one or more runs."""

    run_list = list(runs)
    passed = sum(1 for run in run_list if run.get("passed"))
    failed = len(run_list) - passed
    total_requests = sum(len(run.get("requests") or []) for run in run_list)
    total_injected = sum(
        1 for run in run_list for request in (run.get("requests") or []) if request.get("injected")
    )

    if verdict_text is None:
        if failed == 0:
            verdict_text = f"All {len(run_list)} run(s) passed"
            verdict_ok = True
        else:
            verdict_text = f"{failed} of {len(run_list)} run(s) failed"
            verdict_ok = False

    stat_items = [
        ("runs", len(run_list)),
        ("passed", passed),
        ("failed", failed),
        ("requests observed", total_requests),
        ("faults injected", total_injected),
    ]
    stats_html = "".join(
        f'<div class="stat"><div class="k">{_esc(label)}</div><div class="v">{_esc(value)}</div></div>'
        for label, value in stat_items
    )
    sub_html = f'<p class="sub">{_esc(subtitle)}</p>' if subtitle else ""
    sections = "".join(_render_html_run(run) for run in run_list)
    verdict_cls = "ok" if verdict_ok else "bad"
    verdict_icon = "●" if verdict_ok else "▲"
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_esc(title)} · OutageDrill</title>"
        f"<style>{_CSS}</style></head><body><div class=\"wrap\">"
        '<header class="top">'
        '<p class="eyebrow">OutageDrill report</p>'
        f"<h1>{_esc(title)}</h1>{sub_html}"
        f'<div class="verdict {verdict_cls}">{verdict_icon} {_esc(verdict_text)}</div>'
        "</header>"
        f'<div class="stats">{stats_html}</div>'
        f"{sections}"
        f'<footer>Generated by OutageDrill v{_esc(__version__)} · '
        '<a href="https://github.com/atrx07/outagedrill">github.com/atrx07/outagedrill</a></footer>'
        "</div></body></html>\n"
    )
