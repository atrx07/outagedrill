from __future__ import annotations

import json

import pytest

from outagedrill.demo import DRILL_IDS, load_drill
from outagedrill.plan import (
    DEFAULT_MOCK_TEXT,
    CheckSpec,
    PlanError,
    Step,
    build_upstream_target,
    default_plan,
    load_plan_file,
    parse_plan,
    parse_upstream_url,
)


def test_minimal_plan_defaults() -> None:
    plan = parse_plan({})
    assert plan.name == "drill"
    assert plan.steps == ()
    assert plan.mock.text == DEFAULT_MOCK_TEXT
    assert plan.timeout_seconds == 30.0
    assert len(plan.checks) == 1
    assert plan.checks[0].type == "exit_code"
    assert plan.checks[0].params == {"equals": 0}


def test_plan_steps_and_labels() -> None:
    plan = parse_plan(
        {
            "version": 1,
            "name": "everything",
            "description": "all step kinds",
            "timeout_seconds": 12.5,
            "mock": {"text": "All good."},
            "steps": [
                {"fault": "pass"},
                {"fault": "rate_limit"},
                {"fault": "server_error"},
                {"fault": "context_overflow"},
                {"fault": "timeout"},
                {"fault": "delay"},
                {"fault": "stream_cut"},
                {"fault": "corrupt_tool_call"},
                {"fault": "empty_content"},
                {"label": "custom label"},
            ],
        }
    )
    assert plan.name == "everything"
    assert plan.timeout_seconds == 12.5
    assert plan.mock.text == "All good."
    assert [step.fault for step in plan.steps] == [
        "pass",
        "rate_limit",
        "server_error",
        "context_overflow",
        "timeout",
        "delay",
        "stream_cut",
        "corrupt_tool_call",
        "empty_content",
        "pass",
    ]
    assert plan.steps[1].status == 429
    assert plan.steps[1].retry_after == 1.0
    assert "retry-after 1s" in plan.steps[1].label
    assert plan.steps[2].status == 503
    assert plan.steps[3].status == 400
    assert plan.steps[4].seconds == 2.0
    assert plan.steps[4].status == 504
    assert plan.steps[5].seconds == 1.0
    assert plan.steps[6].after_chunks == 2
    assert plan.steps[7].mode == "truncated"
    assert plan.steps[9].label == "custom label"
    assert plan.step_for(1) == plan.steps[0]
    assert plan.step_for(10) == plan.steps[9]
    assert plan.step_for(11) == Step()
    assert plan.step_for(0) == Step()


def test_step_fields_and_overrides() -> None:
    plan = parse_plan(
        {
            "steps": [
                {"fault": "rate_limit", "retry_after": 0.25, "label": "slow down"},
                {"fault": "server_error", "status": 529, "retry_after": 2, "message": "busy"},
                {"fault": "context_overflow", "message": "too big"},
                {"fault": "timeout", "seconds": 0.01, "status": 408},
                {"fault": "delay", "seconds": 0},
                {"fault": "stream_cut", "after_chunks": 5},
                {"fault": "corrupt_tool_call", "mode": "midstream", "tool_name": "  search  "},
            ]
        }
    )
    assert plan.steps[0].retry_after == 0.25
    assert plan.steps[0].label == "slow down"
    assert plan.steps[1].status == 529
    assert plan.steps[1].message == "busy"
    assert plan.steps[2].message == "too big"
    assert plan.steps[3].status == 408
    assert plan.steps[4].seconds == 0.0
    assert plan.steps[5].after_chunks == 5
    assert plan.steps[6].tool_name == "search"
    assert plan.steps[6].mode == "midstream"


@pytest.mark.parametrize(
    "raw, message",
    [
        ({"bogus": 1}, "unknown field"),
        ({"version": 2}, "only schema version 1"),
        ({"name": ""}, "name"),
        ({"name": 5}, "expected a string"),
        ({"steps": {}}, "expected a list"),
        ({"steps": [1]}, "expected an object"),
        ({"steps": [{"fault": "explode"}]}, "expected one of"),
        ({"steps": [{"fault": "pass", "retry_after": 1}]}, "unknown field"),
        ({"steps": [{"fault": "rate_limit", "status": 503}]}, "only supports status 429"),
        ({"steps": [{"fault": "rate_limit", "retry_after": -1}]}, "must be >= 0"),
        ({"steps": [{"fault": "rate_limit", "retry_after": True}]}, "expected a number"),
        ({"steps": [{"fault": "server_error", "status": 501}]}, "server_error supports"),
        ({"steps": [{"fault": "server_error", "status": 418}]}, "must be >= 500"),
        ({"steps": [{"fault": "server_error", "retry_after": "soon"}]}, "expected a number"),
        ({"steps": [{"fault": "context_overflow", "status": 413}]}, "unknown field"),
        ({"steps": [{"fault": "timeout", "status": 500}]}, "timeout supports"),
        ({"steps": [{"fault": "timeout", "seconds": -1}]}, "must be >= 0"),
        ({"steps": [{"fault": "delay", "seconds": 61}]}, "must be <= 60"),
        ({"steps": [{"fault": "stream_cut", "after_chunks": 0}]}, "must be >= 1"),
        ({"steps": [{"fault": "stream_cut", "after_chunks": 1.5}]}, "expected an integer"),
        ({"steps": [{"fault": "corrupt_tool_call", "mode": "chaos"}]}, "expected 'truncated' or 'midstream'"),
        ({"steps": [{"fault": "corrupt_tool_call", "tool_name": "  "}]}, "must not be empty"),
        ({"steps": [{"fault": "empty_content", "seconds": 1}]}, "unknown field"),
        ({"checks": []}, "non-empty list"),
        ({"checks": "exit"}, "non-empty list"),
        ({"checks": [{"type": "nope"}]}, "expected one of"),
        ({"checks": [{"type": "exit_code"}]}, "exactly one of 'equals' or 'in'"),
        ({"checks": [{"type": "exit_code", "equals": 0, "in": [0]}]}, "exactly one"),
        ({"checks": [{"type": "exit_code", "equals": True}]}, "expected an integer"),
        ({"checks": [{"type": "exit_code", "in": []}]}, "non-empty list"),
        ({"checks": [{"type": "request_count"}]}, "at least one of 'min' or 'max'"),
        ({"checks": [{"type": "request_count", "min": 3, "max": 2}]}, "cannot exceed"),
        ({"checks": [{"type": "request_count", "min": -1}]}, "must be >= 0"),
        ({"checks": [{"type": "min_gap", "after_request": 1}]}, "missing required field"),
        ({"checks": [{"type": "min_gap", "after_request": 1, "seconds": 0}]}, "must be > 0"),
        ({"checks": [{"type": "min_gap", "after_request": 0, "seconds": 1}]}, "must be >= 1"),
        ({"checks": [{"type": "max_duration", "seconds": -2}]}, "must be > 0"),
        ({"checks": [{"type": "request_model", "equals": "x"}]}, "missing required field"),
        ({"checks": [{"type": "request_model", "at": 1}]}, "exactly one of 'equals' or 'in'"),
        ({"checks": [{"type": "request_model", "at": 1, "in": []}]}, "non-empty list"),
        ({"checks": [{"type": "request_model", "at": 1, "in": ["ok", "  "]}]}, "non-empty list"),
        ({"mock": {"text": "ok", "extra": 1}}, "unknown field"),
        ({"mock": "hi"}, "expected an object"),
        ({"timeout_seconds": 0.05}, "must be > 0.1"),
        ({"timeout_seconds": 5000}, "must be <= 3600"),
    ],
)
def test_invalid_plans(raw: dict, message: str) -> None:
    with pytest.raises(PlanError, match=message):
        parse_plan(raw)


def test_valid_complex_checks() -> None:
    plan = parse_plan(
        {
            "checks": [
                {"type": "exit_code", "in": [0, 2], "description": "allowed exit codes"},
                {"type": "request_count", "min": 1},
                {"type": "min_gap", "after_request": 2, "seconds": 0.5},
                {"type": "max_duration", "seconds": 9},
                {"type": "request_model", "at": 3, "in": ["a", "b"]},
            ]
        }
    )
    assert [check.type for check in plan.checks] == [
        "exit_code",
        "request_count",
        "min_gap",
        "max_duration",
        "request_model",
    ]
    assert plan.checks[0].to_dict() == {
        "type": "exit_code",
        "in": [0, 2],
        "description": "allowed exit codes",
    }
    assert plan.checks[1].params == {"min": 1}
    assert plan.checks[4].params == {"at": 3, "in": ["a", "b"]}


def test_plan_check_spec_helpers() -> None:
    spec = CheckSpec(type="exit_code", params={"equals": 0})
    assert spec.to_dict() == {"type": "exit_code", "equals": 0}
    assert parse_plan({"checks": [{"type": "request_count", "max": 2}]}).checks[0].params == {"max": 2}


def test_load_plan_file_roundtrip(tmp_path) -> None:
    path = tmp_path / "drill.json"
    path.write_text(json.dumps({"name": "from-disk", "steps": [{"fault": "rate_limit"}]}), encoding="utf-8")
    plan = load_plan_file(path)
    assert plan.name == "from-disk"
    assert plan.steps[0].fault == "rate_limit"


def test_load_plan_file_errors(tmp_path) -> None:
    with pytest.raises(PlanError, match="plan file not found"):
        load_plan_file(tmp_path / "missing.json")

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(PlanError, match="invalid JSON at line 1"):
        load_plan_file(bad_json)

    bad_plan = tmp_path / "bad-plan.json"
    bad_plan.write_text(json.dumps({"steps": [{"fault": "nope"}]}), encoding="utf-8")
    with pytest.raises(PlanError, match="bad-plan.json"):
        load_plan_file(bad_plan)


def test_default_plan_is_pass_through() -> None:
    plan = default_plan()
    assert plan.steps == ()
    assert plan.step_for(1) == Step()
    assert plan.checks[0].type == "exit_code"


def test_upstream_url_parsing() -> None:
    endpoint = parse_upstream_url("https://api.openai.com/v1")
    assert (endpoint.scheme, endpoint.host, endpoint.port, endpoint.base_path) == (
        "https",
        "api.openai.com",
        443,
        "/v1",
    )
    assert parse_upstream_url("http://localhost").port == 80
    assert parse_upstream_url("http://localhost:11434").port == 11434
    assert parse_upstream_url("http://localhost:11434/").base_path == ""
    assert parse_upstream_url("http://gateway.local:8080/openai/v1/").base_path == "/openai/v1"


@pytest.mark.parametrize(
    "url, message",
    [
        ("", "must not be empty"),
        ("api.openai.com/v1", "must start with http"),
        ("ftp://example.com", "must start with http"),
        ("https://", "must start with http"),
        ("https://user:pass@example.com", "must not contain credentials"),
        ("https://example.com/v1?x=1", "must not contain a query"),
        ("https://example.com/v1#frag", "must not contain a query"),
        ("https://example.com:notaport", "invalid port"),
    ],
)
def test_upstream_url_rejects_bad_values(url: str, message: str) -> None:
    with pytest.raises(PlanError, match=message):
        parse_upstream_url(url)


def test_build_upstream_target_mapping() -> None:
    openai = parse_upstream_url("https://api.openai.com/v1")
    anthropic = parse_upstream_url("https://api.anthropic.com")
    prefixed = parse_upstream_url("https://gateway.example.com/proxy")
    assert build_upstream_target(openai, "/v1/chat/completions", "a=1") == "/v1/chat/completions?a=1"
    assert build_upstream_target(openai, "/chat/completions") == "/v1/chat/completions"
    assert build_upstream_target(anthropic, "/v1/messages") == "/v1/messages"
    assert build_upstream_target(prefixed, "/v1/chat/completions") == "/proxy/v1/chat/completions"
    assert build_upstream_target(openai, "/v1") == "/v1/"


@pytest.mark.parametrize("drill_id", DRILL_IDS)
def test_builtin_drills_are_valid(drill_id: str) -> None:
    plan = load_drill(drill_id)
    assert plan.name == drill_id
    assert len(plan.steps) == 1
    assert plan.steps[0].injected
    assert len(plan.checks) >= 2
