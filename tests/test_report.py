from __future__ import annotations

import re
from typing import Any

import pytest

from outagedrill import __version__
from outagedrill.demo import DemoEntry, DemoReport, demo_html_runs
from outagedrill.plan import parse_plan
from outagedrill.report import (
    render_demo_text,
    render_html,
    render_run_text,
    supports_color,
)
from outagedrill.runner import CheckResult, RunResult

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _requests() -> list[dict[str, Any]]:
    return [
        {
            "index": 1,
            "started_at": 0.012,
            "finished_at": 0.014,
            "duration_ms": 2.0,
            "status": 429,
            "fault": "rate_limit",
            "injected": True,
            "label": "rate limit (429, Retry-After 1s)",
            "model": "drill-model",
            "path": "/v1/chat/completions",
            "stream": False,
            "retry_after": 1.0,
        },
        {
            "index": 2,
            "started_at": 1.024,
            "finished_at": 1.031,
            "duration_ms": 7.0,
            "status": 200,
            "fault": "pass",
            "injected": False,
            "label": "pass-through",
            "model": "drill-model",
            "path": "/v1/messages",
            "stream": True,
            "retry_after": None,
        },
    ]


def make_result(
    *,
    passed: bool = True,
    name: str = "rate-limit-429",
    description: str = "Wait for Retry-After, then retry.",
    requests: list[dict[str, Any]] | None = None,
    checks: list[CheckResult] | None = None,
    exit_code: int | None = 0,
    timed_out: bool = False,
    duration: float = 1.234,
    stdout: str = "agent: recovered\n",
    stderr: str = "agent: backing off for Retry-After\n",
    mode: str = "mock",
    upstream: str | None = None,
    label: str = "",
) -> RunResult:
    if requests is None:
        requests = _requests()
    if checks is None:
        checks = [
            CheckResult("exit_code", "the agent completes successfully", passed, "observed exit code 0 (expected 0)"),
            CheckResult("request_count", "the 429 is retried", passed, "observed 2 request(s) (expected 2..3)"),
        ]
    return RunResult(
        plan_name=name,
        plan_description=description,
        mode=mode,
        command=["python", "agent.py"],
        passed=passed,
        duration_seconds=duration,
        exit_code=exit_code,
        timed_out=timed_out,
        requests=requests,
        checks=checks,
        stdout=stdout,
        stderr=stderr,
        upstream=upstream,
        started_at="2026-01-02T03:04:05+00:00",
        label=label,
    )


# ---------------------------------------------------------------------------
# Terminal rendering
# ---------------------------------------------------------------------------


def test_supports_color_respects_env_and_tty(monkeypatch) -> None:
    class Tty:
        def isatty(self) -> bool:
            return True

    class Pipe:
        def isatty(self) -> bool:
            return False

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    assert supports_color(Tty()) is True
    assert supports_color(Pipe()) is False

    monkeypatch.setenv("NO_COLOR", "1")
    assert supports_color(Tty()) is False
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert supports_color(Tty()) is False

    class Broken:
        def isatty(self) -> bool:
            raise ValueError("closed")

    assert supports_color(Broken()) is False


def test_render_run_text_passing_run() -> None:
    text = render_run_text(make_result())
    plain = ANSI_RE.sub("", text)
    assert "PASS" in plain
    assert "FAIL" not in plain
    assert "rate-limit-429" in plain
    assert "Wait for Retry-After, then retry." in plain
    assert "mode=mock · duration=1.23s · requests=2 · exit=0" in plain
    assert "requests" in plain and "checks" in plain
    assert "rate_limit" in plain
    assert "RATE_LIMIT" not in plain
    assert "429" in plain and "200" in plain
    assert "drill-model" in plain
    assert "/v1/chat/completions" in plain
    assert "PASS  the agent completes successfully: observed exit code 0 (expected 0)" in plain
    assert "PASS  the 429 is retried: observed 2 request(s) (expected 2..3)" in plain
    # Captured output only appears in verbose mode.
    assert "recovered" not in plain
    assert "backing off" not in plain
    assert "\x1b[" not in text


def test_render_run_text_verbose_includes_output() -> None:
    text = render_run_text(make_result(), verbose=True)
    assert "stdout" in text and "stderr" in text
    assert "    agent: recovered" in text
    assert "    agent: backing off for Retry-After" in text


def test_render_run_text_failing_run_and_timeout() -> None:
    failing = make_result(
        passed=False,
        exit_code=None,
        timed_out=True,
        duration=15.0,
        requests=[],
        checks=[
            CheckResult("exit_code", "the agent completes successfully", False, "no exit code observed (command timed out)"),
            CheckResult("max_duration", "command finishes within 5s", False, "observed 15.00s (expected <= 5s)"),
        ],
        stdout="",
        stderr="",
    )
    text = render_run_text(failing, verbose=True)
    assert "FAIL" in text
    assert "exit=timeout" in text
    assert "requests=0" in text
    assert "FAIL  the agent completes successfully: no exit code observed (command timed out)" in text
    assert "FAIL  command finishes within 5s: observed 15.00s (expected <= 5s)" in text
    assert "(no requests reached the proxy)" in text
    assert "command was killed after the drill timeout" in text
    assert "stdout" not in text  # nothing captured, no empty sections


def test_render_run_text_colors_and_string_statuses() -> None:
    requests = [
        {"index": 1, "started_at": 0.5, "status": 200, "model": "m", "path": "/v1/chat/completions"},
        {"index": 2, "started_at": 0.6, "status": 429, "model": "m", "path": "/v1/chat/completions"},
        {"index": 3, "started_at": 0.7, "status": "dropped", "model": "m", "path": "/v1/chat/completions"},
        {"index": 4, "started_at": 0.9, "status": None, "model": "m", "path": "/v1/messages"},
        {"index": 5, "started_at": 1.1, "status": 503, "model": "m", "path": "/v1/messages"},
    ]
    result = make_result(passed=False, requests=requests, checks=[], label="ignored in text")
    plain = render_run_text(result)
    assert "RATE_LIMIT" not in plain
    assert "DROPPED" in plain
    assert "PENDING" in plain
    assert "503" in plain
    assert "(no requests reached the proxy)" not in plain
    assert "checks" in plain

    colored = render_run_text(result, color=True)
    assert "\x1b[32m" in colored  # green 200
    assert "\x1b[31m" in colored  # red 503 / dropped / FAIL
    assert "\x1b[33m" in colored  # yellow 4xx
    assert "PASS" not in ANSI_RE.sub("", colored)
    assert "FAIL" in ANSI_RE.sub("", colored)


def test_render_run_text_truncates_long_cells() -> None:
    long_model = "m" * 80
    requests = [
        {
            "index": 1,
            "started_at": 0.0,
            "status": 200,
            "fault": "pass",
            "model": long_model,
            "path": "/v1/" + "p" * 90,
        }
    ]
    text = render_run_text(make_result(requests=requests))
    row = next(line for line in text.splitlines() if line.strip().startswith("1 "))
    assert "…" in row
    assert long_model not in row
    # Column caps keep the row from overflowing.
    assert len(row) < 140


def test_render_run_text_long_status_is_truncated() -> None:
    long_status = "x" * 30
    requests = [{"index": 1, "started_at": 0.0, "status": long_status, "model": "m", "path": "/v1"}]
    text = render_run_text(make_result(requests=requests))
    assert long_status not in text
    assert "…" in text


# ---------------------------------------------------------------------------
# Demo text rendering
# ---------------------------------------------------------------------------


def _demo_entry(drill_id: str = "rate-limit-429", *, hardened_ok: bool = True) -> DemoEntry:
    plan = parse_plan(
        {
            "name": drill_id,
            "description": "The first call is rate limited. A resilient client waits and retries.",
        }
    )
    naive = make_result(
        passed=False,
        name=drill_id,
        description=plan.description,
        exit_code=1,
        duration=0.13,
        checks=[CheckResult("exit_code", "the agent completes successfully", False, "observed exit code 1 (expected 0)")],
    )
    hardened = make_result(
        passed=hardened_ok,
        name=drill_id,
        description=plan.description,
        exit_code=0 if hardened_ok else 1,
        duration=1.11,
        checks=[
            CheckResult("exit_code", "the agent completes successfully", hardened_ok, "observed exit code 0 (expected 0)"),
            CheckResult("min_gap", "the client honours Retry-After: 1", hardened_ok, "observed 1.00s between requests 1 and 2 (expected >= 0.9s)"),
        ],
    )
    return DemoEntry(drill_id=drill_id, plan=plan, naive=naive, hardened=hardened)


def test_render_demo_text_contrast_confirmed() -> None:
    report = DemoReport(entries=[_demo_entry()], passed=True)
    text = render_demo_text(report)
    plain = ANSI_RE.sub("", text)
    assert "OutageDrill demo — 1 drills × 2 agents, no API key, no network" in plain
    assert "[1/1] rate-limit-429" in plain
    assert "The first call is rate limited. A resilient client waits and retries." in plain
    assert "naive-agent" in plain
    assert "hardened-agent" in plain
    assert "FAIL  exit 1 · 2 requests · 0.13s · HTTP 429 → 200" in plain
    assert "PASS  exit 0 · 2 requests · 1.11s · HTTP 429 → 200" in plain
    # The naive failure is explained inline; passing checks are hidden by default.
    assert "FAIL  the agent completes successfully: observed exit code 1 (expected 0)" in plain
    assert "min_gap" not in plain
    assert "Result: naive-agent passed 0/1 · hardened-agent passed 1/1 — drills found the gaps and the fixes" in plain


def test_render_demo_text_unexpected_outcome_and_verbose() -> None:
    report = DemoReport(entries=[_demo_entry(hardened_ok=False)], passed=False)
    text = render_demo_text(report, verbose=True)
    plain = ANSI_RE.sub("", text)
    assert "PASS  exit 0 · 2 requests · 1.11s · HTTP 429 → 200" not in plain
    assert "FAIL  exit 1 · 2 requests" in plain
    assert "the client honours Retry-After: 1" in plain
    assert "Result: naive-agent passed 0/1 · hardened-agent passed 0/1 — expected naive to fail every drill and hardened to pass every drill" in plain

    colored = render_demo_text(DemoReport(entries=[_demo_entry()], passed=True), color=True)
    assert "\x1b[32m" in colored and "\x1b[31m" in colored and "\x1b[1m" in colored


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------


def test_render_html_single_run_structure_and_content() -> None:
    result = make_result(label="rate-limit-429 — hardened-agent")
    doc = render_html([result.to_dict()], title="Drill report: rate-limit-429", subtitle="Retry after 429.")
    assert doc.startswith("<!doctype html>\n<html lang=\"en\">")
    assert doc.rstrip().endswith("</html>")
    assert "<style>" in doc and "<script" not in doc
    assert "<title>Drill report: rate-limit-429 · OutageDrill</title>" in doc
    assert "<h1>Drill report: rate-limit-429</h1>" in doc
    assert '<p class="sub">Retry after 429.</p>' in doc
    assert "All 1 run(s) passed" in doc
    assert 'class="verdict ok"' in doc
    assert f"Generated by OutageDrill v{__version__}" in doc
    assert "github.com/atrx07/outagedrill" in doc
    # Header label + description.
    assert "<h2>rate-limit-429 — hardened-agent</h2>" in doc
    assert "Wait for Retry-After, then retry." in doc
    # Chips.
    for chip in ("plan: rate-limit-429", "mode: mock", "exit: 0", "duration: 1.23s", "requests: 2"):
        assert f'<span class="chip">{chip}</span>' in doc
    assert "upstream:" not in doc
    # Requests table with status badge classes and injected highlight.
    assert "Requests observed" in doc
    assert '<span class="badge s4">429</span>' in doc
    assert '<span class="badge s2">200</span>' in doc
    assert '<span class="fault-injected">rate limit (429, Retry-After 1s)</span>' in doc
    assert '<td>rate limit (429, Retry-After 1s)</td>' not in doc
    assert '<td class="mono">stream</td>' in doc and '<td class="mono">json</td>' in doc
    assert '<td class="mono path">/v1/chat/completions</td>' in doc
    assert '<td class="mono">2 ms</td>' in doc and '<td class="mono">7 ms</td>' in doc
    # Checks.
    assert "Wire checks" in doc
    assert '<li class="ok"><span class="mark">PASS</span>' in doc
    assert "the agent completes successfully" in doc
    assert "observed exit code 0 (expected 0)" in doc
    # Captured output inside a closed details element.
    assert "<details><summary>Captured agent output · stdout 1 line(s) · stderr 1 line(s)</summary>" in doc
    assert "<pre>agent: recovered" in doc
    assert "<pre>agent: backing off for Retry-After" in doc
    # Summary stats: 1 run, 1 passed, 0 failed, 2 requests, 1 injected.
    assert '<div class="k">runs</div><div class="v">1</div>' in doc
    assert '<div class="k">passed</div><div class="v">1</div>' in doc
    assert '<div class="k">failed</div><div class="v">0</div>' in doc
    assert '<div class="k">requests observed</div><div class="v">2</div>' in doc
    assert '<div class="k">faults injected</div><div class="v">1</div>' in doc


def test_render_html_escapes_untrusted_content() -> None:
    evil = '<script>alert("x&y")</script>'
    result = make_result(
        passed=False,
        name="<b>plan</b>",
        description="desc <img src=x onerror=alert(1)>",
        stdout=evil,
        stderr="<style>body{}</style>",
        checks=[CheckResult("exit_code", "<i>check</i>", False, "detail " + evil)],
        requests=[
            {
                "index": 1,
                "started_at": 0,
                "status": 500,
                "fault": "<svg onload=alert(1)>",
                "injected": True,
                "model": "<m>",
                "path": "/v1/<x>",
                "stream": False,
                "duration_ms": None,
            }
        ],
    )
    doc = render_html([result.to_dict()], title="<script>title</script>", subtitle="<b>sub</b>")
    assert "<script>title</script>" not in doc
    assert "<script>alert" not in doc
    assert "<img src=x" not in doc
    assert "<svg onload" not in doc
    assert "<i>check</i>" not in doc
    assert "<style>body{}</style>" not in doc
    # Only the report's own stylesheet exists.
    assert doc.count("<style>") == 1
    assert doc.count("<script") == 0
    assert "&lt;script&gt;title&lt;/script&gt; · OutageDrill" in doc
    assert "&lt;b&gt;plan&lt;/b&gt;" in doc
    assert "&lt;script&gt;alert(&quot;x&amp;y&quot;)&lt;/script&gt;" in doc
    assert "&lt;svg onload=alert(1)&gt;" in doc
    assert '<span class="badge s5">500</span>' in doc
    assert '<td class="mono">—</td>' in doc
    # The failed check style is used.
    assert '<li class="bad"><span class="mark">FAIL</span>' in doc


def test_render_html_clips_very_long_output() -> None:
    long_stdout = "a" * 12500
    result = make_result(stdout=long_stdout, stderr="")
    doc = render_html([result.to_dict()], title="Long output")
    assert "… (500 more characters truncated)" in doc
    assert "a" * 12001 not in doc
    assert "Captured agent output · stdout 1 line(s) · stderr 0 line(s)" in doc


def test_render_html_handles_empty_run_and_timed_out_run() -> None:
    result = make_result(
        passed=False,
        requests=[],
        checks=[],
        exit_code=None,
        timed_out=True,
        stdout="",
        stderr="",
    )
    doc = render_html([result.to_dict()], title="Empty run")
    assert "No requests reached the proxy." in doc
    assert "No checks were configured." in doc
    assert "exit: timeout" in doc
    assert "<details>" not in doc
    assert "1 of 1 run(s) failed" in doc
    assert 'class="verdict bad"' in doc


def test_render_html_status_badges_for_other_statuses() -> None:
    requests = [
        {"index": 1, "started_at": 0, "status": 302, "fault": "pass", "model": "m", "path": "/", "stream": False},
        {"index": 2, "started_at": 0, "status": 404, "fault": "pass", "model": "m", "path": "/", "stream": False},
        {"index": 3, "started_at": 0, "status": "dropped", "fault": "stream_cut", "model": "m", "path": "/", "stream": False},
        {"index": 4, "started_at": 0, "status": None, "fault": "pass", "model": "m", "path": "/", "stream": False},
        {
            "index": 5,
            "started_at": 0,
            "status": 503,
            "fault": "server_error",
            "injected": True,
            "model": "m",
            "path": "/v1/messages",
            "stream": True,
            "duration_ms": 12.6,
        },
    ]
    doc = render_html([make_result(passed=False, requests=requests).to_dict()], title="Statuses")
    assert '<span class="badge s4">302</span>' in doc
    assert '<span class="badge s4">404</span>' in doc
    assert '<span class="badge sx">DROPPED</span>' in doc
    assert '<span class="badge sx">PENDING</span>' in doc
    assert '<span class="badge s5">503</span>' in doc
    assert '<span class="fault-injected">server_error</span>' in doc
    assert '<td class="mono">13 ms</td>' in doc


def test_render_html_multiple_runs_stats_and_custom_verdict() -> None:
    ok = make_result(label="first")
    bad = make_result(passed=False, label="second", stdout="", stderr="")
    docs = render_html([ok.to_dict(), bad.to_dict()], title="Batch")
    assert "1 of 2 run(s) failed" in docs
    assert '<div class="k">runs</div><div class="v">2</div>' in docs
    assert '<div class="k">passed</div><div class="v">1</div>' in docs
    assert '<div class="k">failed</div><div class="v">1</div>' in docs
    assert '<div class="k">requests observed</div><div class="v">4</div>' in docs
    assert '<div class="k">faults injected</div><div class="v">2</div>' in docs
    assert docs.count('<section class="run">') == 2
    assert "<h2>first</h2>" in docs and "<h2>second</h2>" in docs

    custom = render_html([ok.to_dict()], title="Custom", verdict_text="Looks good", verdict_ok=True)
    assert "Looks good" in custom and 'class="verdict ok"' in custom

    empty = render_html([], title="Nothing", verdict_text="No runs", verdict_ok=False)
    assert "No runs" in empty and "No requests reached the proxy." not in empty


def test_render_html_shows_upstream_chip_and_timeout_details() -> None:
    result = make_result(
        passed=False,
        mode="upstream",
        upstream="https://api.openai.com/v1",
        exit_code=None,
        timed_out=True,
    )
    doc = render_html([result.to_dict()], title="Upstream")
    assert '<span class="chip">mode: upstream</span>' in doc
    assert '<span class="chip">upstream: https://api.openai.com/v1</span>' in doc
    assert "exit: timeout" in doc
    assert 'class="verdict bad"' in doc


def test_render_html_plan_only_run_without_label_shows_description_once() -> None:
    result = make_result(label="")
    doc = render_html([result.to_dict()], title="Plain", subtitle="Sub")
    # Without a label the description is rendered above the chips, not repeated in the body.
    assert doc.count("Wait for Retry-After, then retry.") == 1


def test_demo_html_runs_flattens_pairs_with_labels() -> None:
    report = DemoReport(entries=[_demo_entry("drill-a"), _demo_entry("drill-b")], passed=True)
    runs = demo_html_runs(report)
    assert len(runs) == 4
    assert [run["label"] for run in runs] == [
        "drill-a — naive-agent",
        "drill-a — hardened-agent",
        "drill-b — naive-agent",
        "drill-b — hardened-agent",
    ]
    assert [run["passed"] for run in runs] == [False, True, False, True]
    assert runs[0]["plan"] == "drill-a"
    doc = render_html(runs, title="Demo", verdict_text="0/2 vs 2/2", verdict_ok=True)
    assert "drill-a — naive-agent" in doc
    assert '<div class="k">runs</div><div class="v">4</div>' in doc
    assert '<div class="k">passed</div><div class="v">2</div>' in doc
    assert '<div class="k">failed</div><div class="v">2</div>' in doc


@pytest.mark.parametrize("value", ["", "  "])
def test_render_run_text_empty_description_omits_line(value: str) -> None:
    text = render_run_text(make_result(description=value))
    lines = text.splitlines()
    assert lines[0].lstrip().startswith("PASS")
    assert lines[1] == ""
