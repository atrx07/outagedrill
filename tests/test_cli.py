from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from outagedrill import __version__, cli
from outagedrill.demo import DRILLS_DIR, DemoEntry, DemoReport
from outagedrill.plan import parse_plan
from outagedrill.runner import CheckResult, RunResult

REPO_ROOT = Path(__file__).resolve().parent.parent
RATE_LIMIT_DRILL = DRILLS_DIR / "rate-limit-429.json"
# Never auto-detect system proxies for loopback tests: macOS proxy bypass lookups can stall.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + existing if existing else "")
    env["NO_COLOR"] = "1"
    env.pop("OUTAGEDRILL_DEMO_MODE", None)
    env.pop("OPENAI_BASE_URL", None)
    env.pop("ANTHROPIC_BASE_URL", None)
    if extra:
        env.update(extra)
    return env


def _run_cli(*args: str, timeout: float = 60.0, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "outagedrill", *args],
        cwd=REPO_ROOT,
        env=_subprocess_env(extra_env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_plan(tmp_path: Path, data: dict, filename: str = "plan.json") -> Path:
    path = tmp_path / filename
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _result(name: str = "d", *, passed: bool = True) -> RunResult:
    return RunResult(
        plan_name=name,
        plan_description="demo plan",
        mode="mock",
        command=["python", "agent.py"],
        passed=passed,
        duration_seconds=0.5,
        exit_code=0,
        timed_out=False,
        requests=[],
        checks=[CheckResult("exit_code", "the agent exits cleanly", passed, "observed exit code 0 (expected 0)")],
        stdout="",
        stderr="",
        started_at="2026-01-01T00:00:00+00:00",
        label=f"{name} / agent",
    )


# ---------------------------------------------------------------------------
# Basic parser / help / validate
# ---------------------------------------------------------------------------


def test_no_args_prints_help_and_returns_2(capsys) -> None:
    assert cli.main([]) == 2
    out = capsys.readouterr().out
    assert "usage: outagedrill" in out
    assert "COMMAND" in out
    assert "demo" in out and "validate" in out and "start" in out and "run" in out
    assert "Deterministic outage drills" in out


def test_version_flag(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == f"outagedrill {__version__}"


def test_validate_valid_plan(capsys) -> None:
    assert cli.main(["validate", str(RATE_LIMIT_DRILL)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    line = captured.out.strip()
    assert line.startswith(f"OK  {RATE_LIMIT_DRILL}  [rate-limit-429]")
    assert "1 step(s) (rate_limit)" in line
    assert "3 check(s)" in line
    assert "timeout 15s" in line


def test_validate_reports_errors_and_continues(tmp_path, capsys) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{nope", encoding="utf-8")
    invalid = _write_plan(tmp_path, {"steps": [{"fault": "explode"}]}, "invalid.json")
    missing = tmp_path / "missing.json"

    code = cli.main(["validate", str(RATE_LIMIT_DRILL), str(broken), str(invalid), str(missing)])
    assert code == 1
    captured = capsys.readouterr()
    assert f"OK  {RATE_LIMIT_DRILL}" in captured.out
    assert "INVALID" in captured.err
    assert "invalid JSON" in captured.err
    assert "invalid.json" in captured.err
    assert "expected one of" in captured.err
    assert "plan file not found" in captured.err


def test_validate_reports_unknown_field(tmp_path, capsys) -> None:
    path = _write_plan(tmp_path, {"steps": [], "surprise": True})
    assert cli.main(["validate", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "INVALID" in captured.err
    assert "unknown field(s) 'surprise'" in captured.err


# ---------------------------------------------------------------------------
# `run` argument handling
# ---------------------------------------------------------------------------


def test_run_requires_command_after_separator(capsys) -> None:
    assert cli.main(["run", str(RATE_LIMIT_DRILL)]) == 2
    assert "'run' needs a command after '--'" in capsys.readouterr().err
    assert cli.main(["run", str(RATE_LIMIT_DRILL), "--"]) == 2
    assert "'run' needs a command after '--'" in capsys.readouterr().err


def test_run_rejects_conflicting_flags_and_bad_timeout(capsys) -> None:
    base = ["run", str(RATE_LIMIT_DRILL)]
    assert cli.main([*base, "--mock", "--upstream", "http://127.0.0.1:1/v1", "--", sys.executable, "-c", "pass"]) == 2
    assert "--mock and --upstream cannot be used together" in capsys.readouterr().err

    assert cli.main([*base, "--timeout", "0", "--", sys.executable, "-c", "pass"]) == 2
    assert "--timeout must be greater than 0" in capsys.readouterr().err

    assert cli.main([*base, "--timeout", "-2", "--", sys.executable, "-c", "pass"]) == 2
    assert "--timeout must be greater than 0" in capsys.readouterr().err


def test_run_missing_or_invalid_plan_returns_2(tmp_path, capsys) -> None:
    command = ["--", sys.executable, "-c", "pass"]
    assert cli.main(["run", str(tmp_path / "missing.json"), *command]) == 2
    assert "plan file not found" in capsys.readouterr().err

    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    assert cli.main(["run", str(bad), *command]) == 2
    assert "invalid JSON" in capsys.readouterr().err


def test_run_bad_cwd_and_bad_upstream_return_2(tmp_path, capsys) -> None:
    plan = _write_plan(tmp_path, {"name": "ok"})
    command = ["--", sys.executable, "-c", "pass"]

    assert cli.main(["run", str(plan), "--cwd", str(tmp_path / "nope"), *command]) == 2
    assert "working directory not found" in capsys.readouterr().err

    assert cli.main(["run", str(plan), "--upstream", "ftp://example.com", *command]) == 2
    assert "must start with http" in capsys.readouterr().err

    assert cli.main(["run", str(plan), "--", str(tmp_path / "no-such-binary")]) == 2
    assert "command not found" in capsys.readouterr().err


def test_run_streams_child_output_by_default(tmp_path, capsys) -> None:
    plan = _write_plan(tmp_path, {"name": "streams", "checks": [{"type": "exit_code", "equals": 0}]})
    code = "import sys; print('CHILD-OUT-LINE'); print('CHILD-ERR-LINE', file=sys.stderr)"
    assert cli.main(["run", str(plan), "--no-color", "--", sys.executable, "-c", code]) == 0
    captured = capsys.readouterr()
    assert "CHILD-OUT-LINE" in captured.out
    assert "PASS" in captured.out
    assert "CHILD-ERR-LINE" in captured.err
    # Without --verbose the report does not repeat captured output.
    assert "  stdout" not in captured.out
    assert "  stderr" not in captured.out


def test_run_quiet_suppresses_child_output_unless_verbose(tmp_path, capsys) -> None:
    plan = _write_plan(tmp_path, {"name": "quiet", "checks": [{"type": "exit_code", "equals": 0}]})
    code = "import sys; print('QUIET-OUT'); print('QUIET-ERR', file=sys.stderr)"

    assert cli.main(["run", str(plan), "--quiet", "--no-color", "--", sys.executable, "-c", code]) == 0
    captured = capsys.readouterr()
    assert "PASS" in captured.out
    assert "QUIET-OUT" not in captured.out
    assert "QUIET-ERR" not in captured.out
    assert captured.err == ""

    assert cli.main(["run", str(plan), "--quiet", "--verbose", "--no-color", "--", sys.executable, "-c", code]) == 0
    captured = capsys.readouterr()
    assert "PASS" in captured.out
    assert "  stdout" in captured.out and "    QUIET-OUT" in captured.out
    assert "  stderr" in captured.out and "    QUIET-ERR" in captured.out
    assert captured.err == ""


def test_run_does_not_parse_command_flags(tmp_path, capsys) -> None:
    plan = _write_plan(tmp_path, {"name": "separator", "checks": [{"type": "exit_code", "equals": 0}]})
    code = "import sys; print('ARGS:' + ' '.join(sys.argv[1:]))"
    argv = [
        "run",
        str(plan),
        "--no-color",
        "--",
        sys.executable,
        "-c",
        code,
        "--json",
        "not-a-report.json",
        "--upstream",
        "not-a-url",
    ]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "ARGS:--json not-a-report.json --upstream not-a-url" in out
    assert "JSON report:" not in out


# ---------------------------------------------------------------------------
# `run` end-to-end
# ---------------------------------------------------------------------------


def test_run_success_writes_json_and_html_reports(tmp_path, capsys, monkeypatch) -> None:
    plan_path = _write_plan(
        tmp_path,
        {
            "name": "retry-cli",
            "description": "CLI end-to-end retry drill.",
            "steps": [{"fault": "rate_limit", "retry_after": 0}],
            "checks": [
                {"type": "exit_code", "equals": 0},
                {"type": "request_count", "min": 2, "max": 2},
                {"type": "request_model", "at": 2, "equals": "drill-model"},
            ],
        },
    )
    json_path = tmp_path / "out" / "report.json"
    html_path = tmp_path / "out" / "report.html"
    monkeypatch.setenv("OUTAGEDRILL_DEMO_MODE", "rate-limit-429")

    argv = [
        "run",
        str(plan_path),
        "--json",
        str(json_path),
        "--html",
        str(html_path),
        "--no-color",
        "--",
        sys.executable,
        "-m",
        "outagedrill.demo_agent",
        "hardened",
    ]
    assert cli.main(argv) == 0
    captured = capsys.readouterr()

    assert "PASS" in captured.out
    assert "retry-cli" in captured.out
    assert "CLI end-to-end retry drill." in captured.out
    assert "exit code is 0: observed exit code 0 (expected 0)" in captured.out
    assert "JSON report:" in captured.out
    assert "HTML report:" in captured.out
    # The child's stdout/stderr were streamed live (not quiet).
    assert "Mock reply from OutageDrill." in captured.out
    assert "rate limited; backing off" in captured.err

    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert report["kind"] == "run"
    assert report["version"] == __version__
    assert report["plan"] == "retry-cli"
    assert report["description"] == "CLI end-to-end retry drill."
    assert report["passed"] is True
    assert report["mode"] == "mock"
    assert report["exit_code"] == 0
    assert report["timed_out"] is False
    assert "upstream" not in report
    assert report["command"][-2:] == ["outagedrill.demo_agent", "hardened"]
    assert [check["type"] for check in report["checks"]] == ["exit_code", "request_count", "request_model"]
    assert all(check["passed"] for check in report["checks"])
    assert [request["status"] for request in report["requests"]] == [429, 200]
    assert [request["fault"] for request in report["requests"]] == ["rate_limit", "pass"]
    assert report["stdout"].startswith("agent: Mock reply from OutageDrill.")
    assert "Retry-After" in report["stderr"]
    assert json_path.read_text(encoding="utf-8").startswith("{\n  \"kind\": \"run\"")

    html_doc = html_path.read_text(encoding="utf-8")
    assert html_doc.startswith("<!doctype html>")
    assert "<title>Drill report: retry-cli · OutageDrill</title>" in html_doc
    assert "Passed — the client survived every injected failure" in html_doc
    assert '<span class="badge s4">429</span>' in html_doc
    assert '<span class="badge s2">200</span>' in html_doc
    assert "Captured agent output" in html_doc
    assert "Mock reply from OutageDrill." in html_doc


def test_run_failed_check_exits_1(tmp_path, capsys) -> None:
    plan = _write_plan(
        tmp_path,
        {
            "name": "needs-a-request",
            "checks": [
                {"type": "exit_code", "equals": 0},
                {"type": "request_count", "min": 1},
            ],
        },
    )
    code = "print('child ran but never called the API')"
    assert cli.main(["run", str(plan), "--no-color", "--", sys.executable, "-c", code]) == 1
    captured = capsys.readouterr()
    assert "FAIL" in captured.out
    assert "needs-a-request" in captured.out
    assert "observed 0 request(s) (expected >= 1)" in captured.out
    assert "child ran but never called the API" in captured.out
    assert "(no requests reached the proxy)" in captured.out
    assert captured.err == ""


def test_run_timeout_exits_1_with_note(tmp_path, capsys) -> None:
    plan = _write_plan(
        tmp_path,
        {
            "name": "too-slow",
            "timeout_seconds": 0.4,
            "checks": [
                {"type": "exit_code", "equals": 0},
                {"type": "max_duration", "seconds": 0.2},
            ],
        },
    )
    assert cli.main(["run", str(plan), "--quiet", "--no-color", "--", sys.executable, "-c", "import time; time.sleep(30)"]) == 1
    captured = capsys.readouterr()
    assert "FAIL" in captured.out
    assert "exit=timeout" in captured.out
    assert "no exit code observed (command timed out)" in captured.out
    assert "killed after the drill timeout" in captured.out


# ---------------------------------------------------------------------------
# `demo`
# ---------------------------------------------------------------------------


def test_demo_subprocess_end_to_end(tmp_path) -> None:
    json_path = tmp_path / "demo.json"
    html_path = tmp_path / "demo.html"
    proc = _run_cli("demo", "--json", str(json_path), "--html", str(html_path), "--no-color")
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "OutageDrill demo — 4 drills × 2 agents, no API key, no network" in out
    assert "[1/4] rate-limit-429" in out
    assert "[4/4] failover-503" in out
    assert "naive-agent passed 0/4 · hardened-agent passed 4/4 — drills found the gaps and the fixes" in out
    assert "JSON report:" in out
    assert "HTML report:" in out
    assert "\x1b[" not in out
    assert proc.stderr == ""

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["kind"] == "demo"
    assert data["version"] == __version__
    assert data["passed"] is True
    assert data["summary"] == {"total": 4, "naive_passed": 0, "hardened_passed": 4}
    assert [drill["id"] for drill in data["drills"]] == [
        "rate-limit-429",
        "stream-cut",
        "corrupt-tool-call",
        "failover-503",
    ]
    assert all(drill["hardened_agent"]["passed"] for drill in data["drills"])

    html_doc = html_path.read_text(encoding="utf-8")
    assert html_doc.startswith("<!doctype html>")
    assert "<title>OutageDrill demo report · OutageDrill</title>" in html_doc
    assert "naive-agent passed 0/4 · hardened-agent passed 4/4 — contrast confirmed" in html_doc
    assert "<h2>rate-limit-429 — naive-agent</h2>" in html_doc
    assert "<h2>failover-503 — hardened-agent</h2>" in html_doc
    assert "<script" not in html_doc


def test_demo_returns_1_when_contrast_not_confirmed(tmp_path, capsys, monkeypatch) -> None:
    plan = parse_plan({"name": "unexpected", "description": "demo plan"})
    entry = DemoEntry(
        drill_id="unexpected",
        plan=plan,
        naive=_result("unexpected", passed=True),  # naive should have failed
        hardened=_result("unexpected", passed=True),
    )
    report = DemoReport(entries=[entry], passed=False)
    monkeypatch.setattr(cli, "run_demo", lambda: report)
    json_path = tmp_path / "demo.json"
    html_path = tmp_path / "demo.html"

    assert cli.main(["demo", "--no-color", "--json", str(json_path), "--html", str(html_path)]) == 1
    out = capsys.readouterr().out
    assert "naive-agent passed 1/1 · hardened-agent passed 1/1" in out
    assert "expected naive to fail every drill" in out
    assert json.loads(json_path.read_text(encoding="utf-8"))["passed"] is False
    html_doc = html_path.read_text(encoding="utf-8")
    assert "expected naive to fail every drill" in html_doc
    assert 'class="verdict bad"' in html_doc


# ---------------------------------------------------------------------------
# `start`
# ---------------------------------------------------------------------------


def test_start_argument_errors(tmp_path, capsys) -> None:
    assert cli.main(["start", "--mock", "--upstream", "http://127.0.0.1:1/v1"]) == 2
    assert "--mock and --upstream cannot be used together" in capsys.readouterr().err

    missing = tmp_path / "missing.json"
    assert cli.main(["start", str(missing)]) == 2
    assert "plan file not found" in capsys.readouterr().err

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"steps": [{"fault": "nope"}]}), encoding="utf-8")
    assert cli.main(["start", str(bad)]) == 2
    assert "expected one of" in capsys.readouterr().err


def test_start_unresolvable_host_returns_2(capsys) -> None:
    assert cli.main(["start", "--host", "256.256.256.256", "--port", "8787", "--mock"]) == 2
    captured = capsys.readouterr()
    assert "outagedrill: error:" in captured.err


def test_start_subprocess_serves_mock_proxy() -> None:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "outagedrill",
            "start",
            str(RATE_LIMIT_DRILL),
            "--mock",
            "--port",
            str(port),
            "--no-color",
        ],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        deadline = time.time() + 15.0
        health: dict | None = None
        last_error = ""
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                pytest.fail(f"start exited early with {proc.returncode}\nstdout:\n{out}\nstderr:\n{err}")
            try:
                with _OPENER.open(base + "/__outagedrill/health", timeout=1) as response:
                    health = json.loads(response.read().decode("utf-8"))
                break
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_error = str(exc)
                time.sleep(0.05)
        assert health is not None, f"proxy never became healthy: {last_error}"
        assert health["ok"] is True
        assert health["service"] == "outagedrill"
        assert health["mode"] == "mock"

        body = json.dumps({"model": "drill-model", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        request = urllib.request.Request(
            base + "/v1/chat/completions",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": "Bearer test-key"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _OPENER.open(request, timeout=5)
        error = excinfo.value
        assert error.code == 429
        assert error.headers.get("Retry-After") == "1"
        payload = json.loads(error.read().decode("utf-8"))
        assert payload["error"]["code"] == "rate_limit_exceeded"
        error.close()

        with _OPENER.open(base + "/__outagedrill/stats", timeout=5) as response:
            stats = json.loads(response.read().decode("utf-8"))
        assert stats["request_count"] == 1
        assert stats["injected_count"] == 1
        assert stats["by_fault"] == {"rate_limit": 1}
        serialized = json.dumps(stats)
        assert "test-key" not in serialized

        # The request log line is flushed by the event callback.
        time.sleep(0.1)
    finally:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate(timeout=10)

    assert f"OutageDrill proxy listening on {base}" in out
    assert "plan : rate-limit-429 (1 scripted step(s), 3 check(s))" in out
    assert "mode : built-in mock model (no API key needed)" in out
    assert f"OPENAI_BASE_URL={base}/v1" in out
    assert f"ANTHROPIC_BASE_URL={base}" in out
    assert "OPENAI_API_KEY=outagedrill-local" in out
    assert f"Management: GET {base}/__outagedrill/health" in out
    assert "[1] POST /v1/chat/completions -> 429" in out
    assert "rate limit (429, retry-after 1s)" in out
    assert "Traceback" not in err
