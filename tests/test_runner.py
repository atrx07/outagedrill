from __future__ import annotations

import json
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import pytest

from outagedrill.plan import parse_plan
from outagedrill.runner import RunError, describe_check, evaluate_checks, run_plan

CHILD_PROGRAM = r"""
import json, os, sys, time, urllib.error, urllib.request

base = os.environ["OPENAI_BASE_URL"]
url = base + "/chat/completions"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def post(model, stream=False):
    body = json.dumps({"model": model, "stream": stream, "messages": [{"role": "user", "content": "hi"}]})
    req = urllib.request.Request(url, data=body.encode(), headers={"Content-Type": "application/json"})
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()

hits = int(os.environ.get("CHILD_HITS", "1"))
first, second = os.environ.get("CHILD_FIRST_MODEL", "first-model"), os.environ.get("CHILD_SECOND_MODEL", "second-model")
last = (0, "")
for i in range(hits):
    model = first if i == 0 else second
    status, raw = post(model)
    if status == 429 and i + 1 < hits:
        continue
    last = (status, raw)
print("child-plan=" + os.environ.get("OUTAGEDRILL_PLAN", ""))
print("child-status=" + str(last[0]))
print("child-body=" + last[1][:120])
print("child-stderr-line", file=sys.stderr)
if os.environ.get("CHILD_EXIT"):
    sys.exit(int(os.environ["CHILD_EXIT"]))
if os.environ.get("CHILD_SLEEP"):
    time.sleep(float(os.environ["CHILD_SLEEP"]))
"""


def _run_child(plan_data: dict[str, Any] | str, **kwargs: Any):
    if isinstance(plan_data, str):
        plan = parse_plan({**json.loads(plan_data)})
    else:
        plan = parse_plan({**plan_data})
    kwargs.setdefault("command", [sys.executable, "-c", CHILD_PROGRAM])
    return run_plan(plan, **kwargs)


def _rec(index: int, started: float, finished: float, model: str = "model-a") -> dict[str, Any]:
    return {
        "index": index,
        "started_at": started,
        "finished_at": finished,
        "model": model,
        "status": 200,
    }


# ---------------------------------------------------------------------------
# Pure check evaluation
# ---------------------------------------------------------------------------


def _evaluate(checks: list[dict[str, Any]], records: list[dict[str, Any]], **kwargs: Any):
    plan = parse_plan({"checks": checks})
    options = {"exit_code": 0, "duration_seconds": 1.0, "timed_out": False}
    options.update(kwargs)
    return evaluate_checks(
        plan,
        records,
        exit_code=options["exit_code"],
        duration_seconds=options["duration_seconds"],
        timed_out=options["timed_out"],
    )


def test_exit_code_equals_and_in() -> None:
    checks = [
        {"type": "exit_code", "equals": 0},
        {"type": "exit_code", "in": [0, 2], "description": "zero or two"},
    ]
    ok = _evaluate(checks, [], exit_code=0)
    assert [check.passed for check in ok] == [True, True]
    assert ok[0].description == "exit code is 0"
    assert ok[1].description == "zero or two"
    assert ok[0].detail == "observed exit code 0 (expected 0)"

    two = _evaluate(checks, [], exit_code=2)
    assert [check.passed for check in two] == [False, True]
    assert two[1].detail == "observed exit code 2 (expected one of 0, 2)"

    missing = _evaluate(checks, [], exit_code=None)
    assert not any(check.passed for check in missing)
    assert missing[0].detail == "no exit code observed (command timed out)"


def test_request_count_min_max_and_both() -> None:
    records = [_rec(1, 0.0, 0.1), _rec(2, 0.2, 0.3)]
    low_only = _evaluate([{"type": "request_count", "min": 2}], records)
    assert low_only[0].passed
    assert low_only[0].detail == "observed 2 request(s) (expected >= 2)"
    assert low_only[0].description == "at least 2 request(s) are made"

    high_only = _evaluate([{"type": "request_count", "max": 2}], records)
    assert high_only[0].passed
    assert high_only[0].detail == "observed 2 request(s) (expected <= 2)"
    assert high_only[0].description == "at most 2 request(s) are made"

    both = _evaluate([{"type": "request_count", "min": 3, "max": 5}], records)
    assert not both[0].passed
    assert both[0].detail == "observed 2 request(s) (expected 3..5)"
    assert both[0].description == "request count is between 3 and 5"

    assert _evaluate([{"type": "request_count", "min": 0, "max": 0}], [])[0].passed


def test_min_gap_between_finished_and_next_started() -> None:
    check = [{"type": "min_gap", "after_request": 1, "seconds": 1.0}]
    assert _evaluate(check, [_rec(1, 0.0, 0.5), _rec(2, 1.51, 1.6)])[0].passed
    failed = _evaluate(check, [_rec(1, 0.0, 0.5), _rec(2, 1.2, 1.3)])[0]
    assert not failed.passed
    assert failed.detail == "observed 0.70s between requests 1 and 2 (expected >= 1s)"
    assert failed.description == "gap after request 1 is at least 1s"

    missing = _evaluate(check, [_rec(1, 0.0, 0.5)])[0]
    assert not missing.passed
    assert "no request after request 1" in missing.detail

    # after_request=2 looks at the gap between records 2 and 3.
    second_gap = [{"type": "min_gap", "after_request": 2, "seconds": 0.5}]
    records = [_rec(1, 0.0, 0.1), _rec(2, 0.2, 0.4), _rec(3, 0.91, 1.0)]
    result = _evaluate(second_gap, records)[0]
    assert result.passed
    assert "between requests 2 and 3" in result.detail

    # Overlapping timing cannot produce a passing negative gap.
    overlap = _evaluate(check, [_rec(1, 0.0, 2.0), _rec(2, 1.0, 1.1)])[0]
    assert not overlap.passed
    assert overlap.detail.startswith("observed -1.00s")


def test_max_duration() -> None:
    check = [{"type": "max_duration", "seconds": 2.0}]
    passed = _evaluate(check, [], duration_seconds=1.234)[0]
    assert passed.passed
    assert passed.detail == "observed 1.23s (expected <= 2s)"
    assert passed.description == "command finishes within 2s"

    assert not _evaluate(check, [], duration_seconds=2.5)[0].passed

    killed = _evaluate(check, [], duration_seconds=0.2, timed_out=True)[0]
    assert not killed.passed
    assert killed.detail == "observed 0.20s (expected <= 2s)"


def test_request_model_equals_and_in() -> None:
    records = [_rec(1, 0, 1, "primary-model"), _rec(2, 2, 3, "fallback-model")]
    checks = [
        {"type": "request_model", "at": 2, "equals": "fallback-model"},
        {"type": "request_model", "at": 1, "in": ["primary-model", "other"]},
        {"type": "request_model", "at": 2, "equals": "primary-model"},
        {"type": "request_model", "at": 4, "in": ["anything"]},
        {"type": "request_model", "at": 1, "in": ["x", "y"]},
    ]
    results = _evaluate(checks, records)
    assert [result.passed for result in results] == [True, True, False, False, False]
    assert results[0].description == "request 2 uses model 'fallback-model'"
    assert results[1].description == "request 1 uses model one of 'primary-model', 'other'"
    assert results[0].detail == "request 2 used model 'fallback-model' (expected 'fallback-model')"
    assert results[2].detail == "request 2 used model 'fallback-model' (expected 'primary-model')"
    assert results[3].detail == "request 4 was not made (observed 2 request(s))"
    assert results[4].detail == "request 1 used model 'primary-model' (expected one of 'x', 'y')"


def test_describe_check_without_description() -> None:
    plan = parse_plan(
        {
            "checks": [
                {"type": "exit_code", "in": [0, 3]},
                {"type": "request_count", "max": 4},
                {"type": "min_gap", "after_request": 2, "seconds": 0.25},
                {"type": "max_duration", "seconds": 7},
                {"type": "request_model", "at": 1, "in": ["a", "b"]},
            ]
        }
    )
    assert [describe_check(check) for check in plan.checks] == [
        "exit code is one of: 0, 3",
        "at most 4 request(s) are made",
        "gap after request 2 is at least 0.25s",
        "command finishes within 7s",
        "request 1 uses model one of 'a', 'b'",
    ]


# ---------------------------------------------------------------------------
# End-to-end runs with a real child process
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_upstream() -> Callable[[], str]:
    servers: list[ThreadingHTTPServer] = []

    def _make() -> str:
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                self.rfile.read(length)
                payload = json.dumps(
                    {
                        "id": "up-1",
                        "object": "chat.completion",
                        "model": "up-model",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "Upstream says hello."},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield _make

    for server in servers:
        server.shutdown()
        server.server_close()


def test_run_plan_passes_with_scripted_429_then_200() -> None:
    plan_data = {
        "name": "retry-run",
        "description": "retry once after a 429",
        "steps": [{"fault": "rate_limit", "retry_after": 0}],
        "checks": [
            {"type": "exit_code", "equals": 0},
            {"type": "request_count", "min": 2, "max": 2},
            {"type": "request_model", "at": 1, "equals": "first-model"},
            {"type": "request_model", "at": 2, "in": ["second-model"]},
            {"type": "max_duration", "seconds": 20},
        ],
    }
    result = _run_child(plan_data, extra_env={"CHILD_HITS": "2"})

    assert result.passed
    assert result.mode == "mock"
    assert result.plan_name == "retry-run"
    assert result.plan_description == "retry once after a 429"
    assert result.exit_code == 0
    assert not result.timed_out
    assert result.duration_seconds > 0
    assert result.upstream is None
    assert [check.passed for check in result.checks] == [True] * 5
    assert [request["status"] for request in result.requests] == [429, 200]
    assert [request["injected"] for request in result.requests] == [True, False]
    assert [request["model"] for request in result.requests] == ["first-model", "second-model"]
    assert "child-plan=retry-run" in result.stdout
    assert "child-status=200" in result.stdout
    assert "child-body=" in result.stdout
    assert "child-stderr-line" in result.stderr
    datetime.fromisoformat(result.started_at)

    serialized = result.to_dict()
    assert serialized["plan"] == "retry-run"
    assert serialized["passed"] is True
    assert len(serialized["checks"]) == 5
    assert "stdout" in serialized and "stderr" in serialized
    assert "upstream" not in serialized


def test_run_plan_reports_failed_check_even_when_child_exits_zero() -> None:
    plan_data = {
        "name": "too-few",
        "steps": [{"fault": "rate_limit", "retry_after": 0}],
        "checks": [
            {"type": "exit_code", "equals": 0},
            {"type": "request_count", "min": 2},
        ],
    }
    result = _run_child(plan_data, extra_env={"CHILD_EXIT": "0"})
    # The child sees the 429 and exits without retrying.
    assert result.exit_code == 0
    assert not result.passed
    assert result.checks[0].passed
    assert not result.checks[1].passed
    assert "observed 1 request(s) (expected >= 2)" in result.checks[1].detail


def test_run_plan_child_nonzero_exit_fails_default_check() -> None:
    plan = parse_plan({"name": "exit-check", "steps": []})
    result = run_plan(
        plan,
        [sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)"],
    )
    assert result.exit_code == 3
    assert result.timed_out is False
    assert not result.passed
    assert len(result.checks) == 1
    assert result.checks[0].type == "exit_code"
    assert "observed exit code 3 (expected 0)" in result.checks[0].detail
    assert "boom" in result.stderr


def test_run_plan_timeout_kills_child_and_fails_checks() -> None:
    plan = parse_plan(
        {
            "name": "slow-child",
            "steps": [],
            "timeout_seconds": 0.4,
            "checks": [
                {"type": "exit_code", "equals": 0},
                {"type": "max_duration", "seconds": 0.1},
            ],
        }
    )
    result = run_plan(
        plan,
        [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30); print('never')"],
    )
    assert result.timed_out is True
    assert result.exit_code is None
    assert not result.passed
    assert result.duration_seconds < 10
    assert "started" in result.stdout
    assert "never" not in result.stdout
    assert not result.checks[0].passed
    assert not result.checks[1].passed


def test_run_plan_injects_proxy_environment_and_respects_overrides() -> None:
    code = (
        "import json, os\n"
        "keys = ['OPENAI_BASE_URL', 'ANTHROPIC_BASE_URL', 'OUTAGEDRILL_URL', 'OUTAGEDRILL_PLAN', "
        "'OUTAGEDRILL_MODE', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'CUSTOM_FLAG']\n"
        "print(json.dumps({key: os.environ.get(key) for key in keys}))\n"
    )
    plan = parse_plan({"name": "env-plan", "checks": [{"type": "exit_code", "equals": 0}]})
    result = run_plan(
        plan,
        [sys.executable, "-c", code],
        extra_env={"CUSTOM_FLAG": "from-test", "OPENAI_API_KEY": "override-key"},
    )
    assert result.passed
    env = json.loads(result.stdout)
    assert env["OPENAI_BASE_URL"].endswith("/v1")
    assert env["OPENAI_BASE_URL"].startswith("http://127.0.0.1:")
    assert env["OUTAGEDRILL_URL"] == env["ANTHROPIC_BASE_URL"]
    assert env["OUTAGEDRILL_PLAN"] == "env-plan"
    assert env["OUTAGEDRILL_MODE"] == "mock"
    assert env["OPENAI_API_KEY"] == "override-key"
    assert env["ANTHROPIC_API_KEY"]
    assert env["CUSTOM_FLAG"] == "from-test"


def test_run_plan_forwards_delay_fault_and_events() -> None:
    events: list[dict[str, Any]] = []
    plan_data = {
        "name": "slow-proxy",
        "steps": [{"fault": "delay", "seconds": 0.15}],
        "checks": [
            {"type": "exit_code", "equals": 0},
            {"type": "request_count", "min": 1, "max": 1},
            {"type": "max_duration", "seconds": 5},
        ],
    }
    result = _run_child(plan_data, extra_env={"CHILD_HITS": "1"}, on_event=events.append, label="slow label")
    assert result.passed
    assert result.label == "slow label"
    assert result.requests[0]["fault"] == "delay"
    assert result.requests[0]["duration_ms"] >= 140
    assert len(events) == 1
    assert events[0]["status"] == 200
    assert result.to_dict()["label"] == "slow label"


def test_run_plan_upstream_mode_uses_real_upstream(fake_upstream) -> None:
    upstream = fake_upstream()
    plan_data = {
        "name": "upstream-run",
        "steps": [],
        "checks": [
            {"type": "exit_code", "equals": 0},
            {"type": "request_count", "min": 1},
        ],
    }
    result = _run_child(plan_data, upstream=upstream + "/v1")
    assert result.passed
    assert result.mode == "upstream"
    assert result.upstream == upstream + "/v1"
    assert result.requests[0]["upstream"] is True
    assert result.requests[0]["status"] == 200
    assert "child-status=200" in result.stdout
    assert result.to_dict()["upstream"] == upstream + "/v1"


@pytest.mark.parametrize(
    "plan_data, command, kwargs, message",
    [
        ({"name": "x"}, [], {}, "no command given"),
        ({"name": "x"}, ["__definitely_missing_binary__"], {}, "command not found"),
        ({"name": "x"}, [sys.executable, "-c", "pass"], {"cwd": "no/such/dir/here"}, "working directory not found"),
        ({"name": "x"}, [sys.executable, "-c", "pass"], {"upstream": "ftp://example.com"}, "must start with http"),
    ],
)
def test_run_plan_raises_run_error_for_bad_setup(plan_data, command, kwargs, message) -> None:
    with pytest.raises(RunError, match=message):
        run_plan(parse_plan(plan_data), command, **kwargs)


def test_run_plan_explicit_timeout_override() -> None:
    plan = parse_plan({"name": "timeout-override", "checks": [{"type": "exit_code", "equals": 0}]})
    result = run_plan(
        plan,
        [sys.executable, "-c", "import time; time.sleep(30)"],
        timeout=0.3,
    )
    assert result.timed_out
    assert result.duration_seconds < 8


def test_run_plan_zero_duration_with_empty_steps_marks_pass() -> None:
    plan = parse_plan(
        {
            "name": "no-requests",
            "steps": [],
            "checks": [{"type": "exit_code", "equals": 0}, {"type": "request_count", "min": 1}],
        }
    )
    result = run_plan(plan, [sys.executable, "-c", "print('no calls')"])
    assert result.requests == []
    assert not result.passed
    assert result.checks[1].detail == "observed 0 request(s) (expected >= 1)"
