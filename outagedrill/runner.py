"""Run a command against a scripted proxy and grade its wire-level behaviour."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .plan import CheckSpec, Plan
from .proxy import create_server, server_base_url


class RunError(RuntimeError):
    """Raised when a drill cannot be started or completed by the harness."""


@dataclass
class CheckResult:
    type: str
    description: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "description": self.description,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass
class RunResult:
    plan_name: str
    plan_description: str
    mode: str
    command: list[str]
    passed: bool
    duration_seconds: float
    exit_code: int | None
    timed_out: bool
    requests: list[dict[str, Any]]
    checks: list[CheckResult]
    stdout: str
    stderr: str
    upstream: str | None = None
    started_at: str = ""
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "plan": self.plan_name,
            "description": self.plan_description,
            "mode": self.mode,
            "command": list(self.command),
            "passed": self.passed,
            "duration_seconds": round(self.duration_seconds, 3),
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "started_at": self.started_at,
            "requests": self.requests,
            "checks": [check.to_dict() for check in self.checks],
            "stdout": self.stdout,
            "stderr": self.stderr,
        }
        if self.upstream:
            data["upstream"] = self.upstream
        if self.label:
            data["label"] = self.label
        return data


def describe_check(spec: CheckSpec) -> str:
    """Human-readable description used in reports when none was provided."""

    if spec.description:
        return spec.description
    p = spec.params
    if spec.type == "exit_code":
        if "equals" in p:
            return f"exit code is {p['equals']}"
        values = ", ".join(str(v) for v in p["in"])
        return f"exit code is one of: {values}"
    if spec.type == "request_count":
        low, high = p.get("min"), p.get("max")
        if low is not None and high is not None:
            return f"request count is between {low} and {high}"
        if low is not None:
            return f"at least {low} request(s) are made"
        return f"at most {high} request(s) are made"
    if spec.type == "min_gap":
        return f"gap after request {p['after_request']} is at least {p['seconds']:g}s"
    if spec.type == "max_duration":
        return f"command finishes within {p['seconds']:g}s"
    if spec.type == "request_model":
        if "equals" in p:
            expected = f"'{p['equals']}'"
        else:
            expected = "one of " + ", ".join(f"'{name}'" for name in p["in"])
        return f"request {p['at']} uses model {expected}"
    return spec.type  # pragma: no cover - guarded by plan validation


def _fmt_seconds(value: float) -> str:
    return f"{value:.2f}s"


def evaluate_checks(
    plan: Plan,
    requests: Sequence[Mapping[str, Any]],
    *,
    exit_code: int | None,
    duration_seconds: float,
    timed_out: bool,
) -> list[CheckResult]:
    """Evaluate every check in a plan against observed request records."""

    results: list[CheckResult] = []
    records = list(requests)

    for spec in plan.checks:
        description = describe_check(spec)
        p = spec.params
        passed = False
        detail = ""

        if spec.type == "exit_code":
            expected: Any = p["equals"] if "equals" in p else p["in"]
            if exit_code is None:
                detail = "no exit code observed (command timed out)"
            else:
                passed = exit_code == expected if "equals" in p else exit_code in expected
                expected_text = str(expected) if "equals" in p else "one of " + ", ".join(str(v) for v in expected)
                detail = f"observed exit code {exit_code} (expected {expected_text})"

        elif spec.type == "request_count":
            count = len(records)
            low, high = p.get("min"), p.get("max")
            passed = (low is None or count >= low) and (high is None or count <= high)
            if low is not None and high is not None:
                expected_text = f"{low}..{high}"
            elif low is not None:
                expected_text = f">= {low}"
            else:
                expected_text = f"<= {high}"
            detail = f"observed {count} request(s) (expected {expected_text})"

        elif spec.type == "min_gap":
            after = int(p["after_request"])
            required = float(p["seconds"])
            if len(records) <= after:
                detail = f"no request after request {after} (observed {len(records)} request(s))"
            else:
                previous = records[after - 1]
                following = records[after]
                gap = float(following["started_at"]) - float(previous["finished_at"])
                passed = gap >= required
                detail = (
                    f"observed {gap:.2f}s between requests {after} and {after + 1} "
                    f"(expected >= {required:g}s)"
                )

        elif spec.type == "max_duration":
            required = float(p["seconds"])
            passed = (not timed_out) and duration_seconds <= required
            detail = f"observed {_fmt_seconds(duration_seconds)} (expected <= {required:g}s)"

        elif spec.type == "request_model":
            at = int(p["at"])
            if len(records) < at:
                detail = f"request {at} was not made (observed {len(records)} request(s))"
            else:
                actual = records[at - 1].get("model")
                if "equals" in p:
                    passed = actual == p["equals"]
                    expected_text = f"'{p['equals']}'"
                else:
                    passed = actual in p["in"]
                    expected_text = "one of " + ", ".join(f"'{name}'" for name in p["in"])
                detail = f"request {at} used model '{actual}' (expected {expected_text})"

        results.append(CheckResult(type=spec.type, description=description, passed=passed, detail=detail))

    return results


def _pump(pipe: Any, sink: list[str], mirror: Any | None) -> None:
    try:
        for line in iter(pipe.readline, ""):
            sink.append(line)
            if mirror is not None:
                try:
                    mirror.write(line)
                    mirror.flush()
                except Exception:
                    pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def run_plan(
    plan: Plan,
    command: Sequence[str],
    *,
    upstream: str | None = None,
    timeout: float | None = None,
    cwd: str | os.PathLike[str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    stream_output: bool = False,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    upstream_timeout: float = 60.0,
    label: str = "",
) -> RunResult:
    """Run ``command`` through a proxy configured by ``plan`` and grade it.

    The child process receives ``OPENAI_BASE_URL``, ``ANTHROPIC_BASE_URL``, and
    ``OUTAGEDRILL_URL`` pointing at the local proxy. If ``upstream`` is given,
    proxy steps that are not faults are forwarded there; otherwise the built-in
    mock model answers.
    """

    if not command:
        raise RunError("no command given to run")
    command_list = [str(part) for part in command]
    if cwd is not None and not Path(cwd).is_dir():
        raise RunError(f"working directory not found: {cwd}")
    mode = "upstream" if upstream else "mock"
    effective_timeout = plan.timeout_seconds if timeout is None else float(timeout)
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    try:
        server = create_server(
            plan,
            mode=mode,
            upstream=upstream,
            on_event=on_event,
            upstream_timeout=upstream_timeout,
        )
    except ValueError as exc:
        raise RunError(str(exc)) from None

    server_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        name="outagedrill-proxy",
        daemon=True,
    )
    server_thread.start()
    base_url = server_base_url(server)

    env = os.environ.copy()
    env.update(
        {
            "OPENAI_BASE_URL": f"{base_url}/v1",
            "ANTHROPIC_BASE_URL": base_url,
            "OUTAGEDRILL_URL": base_url,
            "OUTAGEDRILL_PLAN": plan.name,
            "OUTAGEDRILL_MODE": mode,
        }
    )
    env.setdefault("OPENAI_API_KEY", "outagedrill-local")
    env.setdefault("ANTHROPIC_API_KEY", "outagedrill-local")
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    exit_code: int | None = None
    timed_out = False
    proc: subprocess.Popen[str] | None = None
    started = time.perf_counter()

    try:
        try:
            proc = subprocess.Popen(
                command_list,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError:
            raise RunError(f"command not found: {command_list[0]!r}") from None
        except OSError as exc:
            raise RunError(f"could not start command {command_list[0]!r}: {exc}") from None

        assert proc.stdout is not None and proc.stderr is not None
        out_thread = threading.Thread(
            target=_pump,
            args=(proc.stdout, stdout_lines, sys.stdout if stream_output else None),
            daemon=True,
        )
        err_thread = threading.Thread(
            target=_pump,
            args=(proc.stderr, stderr_lines, sys.stderr if stream_output else None),
            daemon=True,
        )
        out_thread.start()
        err_thread.start()

        try:
            exit_code = proc.wait(timeout=effective_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                pass
            exit_code = None

        out_thread.join(timeout=2.0)
        err_thread.join(timeout=2.0)
        duration = time.perf_counter() - started
    finally:
        if proc is not None and proc.poll() is None:  # pragma: no cover - defensive
            proc.kill()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2.0)

    records = server.state.records()
    checks = evaluate_checks(
        plan,
        records,
        exit_code=exit_code,
        duration_seconds=duration,
        timed_out=timed_out,
    )
    passed = (not timed_out) and all(check.passed for check in checks)

    return RunResult(
        plan_name=plan.name,
        plan_description=plan.description,
        mode=mode,
        command=command_list,
        passed=passed,
        duration_seconds=duration,
        exit_code=exit_code,
        timed_out=timed_out,
        requests=records,
        checks=checks,
        stdout="".join(stdout_lines),
        stderr="".join(stderr_lines),
        upstream=upstream,
        started_at=started_at,
        label=label,
    )
