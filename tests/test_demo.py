from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from outagedrill import __version__
from outagedrill.demo import (
    DRILL_IDS,
    DRILLS_DIR,
    DemoReport,
    demo_html_runs,
    load_drill,
    run_demo,
)
from outagedrill.demo_agent import main as agent_main
from outagedrill.demo_agent import run_hardened, run_naive

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def report() -> DemoReport:
    return run_demo()


def _entry(report: DemoReport, drill_id: str):
    return next(entry for entry in report.entries if entry.drill_id == drill_id)


def test_demo_contrast_is_confirmed(report: DemoReport) -> None:
    assert report.passed is True
    assert report.total == 4
    assert report.naive_passed == 0
    assert report.hardened_passed == 4
    assert [entry.drill_id for entry in report.entries] == list(DRILL_IDS)
    for entry in report.entries:
        assert entry.plan.name == entry.drill_id
        assert entry.plan.description
        assert entry.naive.passed is False
        assert entry.hardened.passed is True
        assert entry.naive.label == f"{entry.drill_id} / naive"
        assert entry.hardened.label == f"{entry.drill_id} / hardened"
        assert entry.naive.mode == "mock" and entry.hardened.mode == "mock"
        assert all(check.passed for check in entry.hardened.checks)
        assert entry.hardened.exit_code == 0
        assert entry.hardened.timed_out is False


def test_demo_rate_limit(report: DemoReport) -> None:
    entry = _entry(report, "rate-limit-429")
    naive, hardened = entry.naive, entry.hardened

    assert naive.exit_code == 1
    assert [request["status"] for request in naive.requests] == [429]
    assert [request["fault"] for request in naive.requests] == ["rate_limit"]
    assert not any(check.passed for check in naive.checks)
    assert "request failed with HTTP 429" in naive.stderr

    assert [request["status"] for request in hardened.requests] == [429, 200]
    assert [request["fault"] for request in hardened.requests] == ["rate_limit", "pass"]
    assert [request["model"] for request in hardened.requests] == ["drill-model", "drill-model"]
    gap_check = next(check for check in hardened.checks if check.type == "min_gap")
    assert gap_check.passed
    assert "observed 1.0" in gap_check.detail
    assert "Retry-After" in hardened.stderr
    assert "Mock reply from OutageDrill." in hardened.stdout


def test_demo_stream_cut(report: DemoReport) -> None:
    entry = _entry(report, "stream-cut")
    naive, hardened = entry.naive, entry.hardened

    # The naive agent exits 0 on a cut stream; the wire check catches it.
    assert naive.exit_code == 0
    assert naive.passed is False
    assert [request["status"] for request in naive.requests] == [200]
    assert [request["fault"] for request in naive.requests] == ["stream_cut"]
    assert naive.requests[0]["stream"] is True
    assert [check.type for check in naive.checks if not check.passed] == ["request_count"]
    assert "agent: Mock reply" in naive.stdout
    assert "from OutageDrill." not in naive.stdout

    assert hardened.exit_code == 0
    assert [request["fault"] for request in hardened.requests] == ["stream_cut", "pass"]
    assert [request["stream"] for request in hardened.requests] == [True, True]
    assert "incomplete stream" in hardened.stderr
    assert hardened.stdout.strip().endswith("agent: Mock reply from OutageDrill.")


def test_demo_corrupt_tool_call(report: DemoReport) -> None:
    entry = _entry(report, "corrupt-tool-call")
    naive, hardened = entry.naive, entry.hardened

    assert naive.exit_code == 1
    assert naive.passed is False
    assert [request["fault"] for request in naive.requests] == ["corrupt_tool_call"]
    assert naive.requests[0]["tools"] == ["get_weather"]
    assert "tool call is not valid JSON" in naive.stderr

    assert hardened.exit_code == 0
    assert [request["fault"] for request in hardened.requests] == ["corrupt_tool_call", "pass"]
    assert all(request["tools"] == ["get_weather"] for request in hardened.requests)
    assert "rejecting malformed tool call" in hardened.stderr
    assert "Mock reply from OutageDrill." in hardened.stdout


def test_demo_failover(report: DemoReport) -> None:
    entry = _entry(report, "failover-503")
    naive, hardened = entry.naive, entry.hardened

    assert naive.exit_code == 1
    assert naive.passed is False
    assert [request["status"] for request in naive.requests] == [503]
    assert [request["model"] for request in naive.requests] == ["primary-model"]
    assert "request failed with HTTP 503" in naive.stderr

    assert hardened.exit_code == 0
    assert [request["status"] for request in hardened.requests] == [503, 200]
    assert [request["model"] for request in hardened.requests] == ["primary-model", "fallback-model"]
    assert "failing over" in hardened.stderr
    assert "(served by fallback-model)" in hardened.stdout
    model_check = next(check for check in hardened.checks if check.type == "request_model")
    assert model_check.passed
    assert "fallback-model" in model_check.detail


def test_demo_report_to_dict_is_json_serializable(report: DemoReport) -> None:
    data = report.to_dict()
    assert data["kind"] == "demo"
    assert data["version"] == __version__
    assert data["passed"] is True
    assert data["summary"] == {"total": 4, "naive_passed": 0, "hardened_passed": 4}
    assert [drill["id"] for drill in data["drills"]] == list(DRILL_IDS)
    for drill in data["drills"]:
        assert drill["name"] == drill["id"]
        assert set(drill) == {"id", "name", "description", "naive_agent", "hardened_agent"}
        assert drill["naive_agent"]["passed"] is False
        assert drill["hardened_agent"]["passed"] is True
        assert drill["hardened_agent"]["label"] == f"{drill['id']} / hardened"
        assert isinstance(drill["hardened_agent"]["requests"], list)
        assert isinstance(drill["hardened_agent"]["checks"], list)
        assert "exit_code" in drill["naive_agent"]
    round_tripped = json.loads(json.dumps(data))
    assert round_tripped["summary"]["hardened_passed"] == 4


def test_demo_html_runs(report: DemoReport) -> None:
    runs = demo_html_runs(report)
    assert len(runs) == 8
    assert [run["label"] for run in runs] == [
        "rate-limit-429 — naive-agent",
        "rate-limit-429 — hardened-agent",
        "stream-cut — naive-agent",
        "stream-cut — hardened-agent",
        "corrupt-tool-call — naive-agent",
        "corrupt-tool-call — hardened-agent",
        "failover-503 — naive-agent",
        "failover-503 — hardened-agent",
    ]
    assert [run["passed"] for run in runs] == [False, True] * 4
    # Input report entries are not mutated by flattening.
    assert report.entries[0].naive.label == "rate-limit-429 / naive"


def test_bundled_drill_files_exist() -> None:
    for drill_id in DRILL_IDS:
        assert (DRILLS_DIR / f"{drill_id}.json").is_file()
        assert load_drill(drill_id).name == drill_id
    with pytest.raises(FileNotFoundError, match="unknown built-in drill"):
        load_drill("does-not-exist")


def test_demo_agent_usage_errors(monkeypatch, capsys) -> None:
    assert agent_main([]) == 2
    assert agent_main(["naive", "extra"]) == 2
    assert agent_main(["bogus"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage: python -m outagedrill.demo_agent {naive|hardened}" in captured.err

    monkeypatch.setenv("OUTAGEDRILL_DEMO_MODE", "not-a-mode")
    assert agent_main(["hardened"]) == 2
    assert "unknown OUTAGEDRILL_DEMO_MODE: not-a-mode" in capsys.readouterr().err


def test_demo_agent_unknown_modes(capsys) -> None:
    assert run_naive("unknown") == 2
    assert run_hardened("unknown") == 2
    err = capsys.readouterr().err
    assert err.count("unknown demo mode: unknown") == 2


def test_demo_agent_without_proxy_fails_cleanly(monkeypatch, capsys) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OUTAGEDRILL_DEMO_MODE", "rate-limit-429")
    assert agent_main(["naive"]) == 1
    assert "OPENAI_BASE_URL is not set" in capsys.readouterr().err


def test_demo_agent_module_entrypoint() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "outagedrill.demo_agent"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=30,
    )
    assert proc.returncode == 2
    assert "usage: python -m outagedrill.demo_agent" in proc.stderr
