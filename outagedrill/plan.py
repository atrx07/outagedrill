"""Drill plan schema, validation, and loading.

A plan is a JSON document describing an ordered list of injected faults and the
wire-level checks a client must satisfy. Plans are deliberately simple: the Nth
HTTP request consumes the Nth step, and every request after the last step
behaves normally.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

DEFAULT_MOCK_TEXT = "Mock reply from OutageDrill."

FAULTS: tuple[str, ...] = (
    "pass",
    "rate_limit",
    "server_error",
    "context_overflow",
    "timeout",
    "delay",
    "stream_cut",
    "corrupt_tool_call",
    "empty_content",
)

CHECK_TYPES: tuple[str, ...] = (
    "exit_code",
    "request_count",
    "min_gap",
    "max_duration",
    "request_model",
)


class PlanError(ValueError):
    """Raised when a drill plan is malformed."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_keys(
    raw: Mapping[str, Any],
    allowed: set[str],
    where: str,
    *,
    required: set[str] | None = None,
) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        joined = ", ".join(repr(key) for key in unknown)
        raise PlanError(f"{where}: unknown field(s) {joined}; allowed: {', '.join(sorted(allowed))}")
    missing = sorted((required or set()) - set(raw))
    if missing:
        joined = ", ".join(repr(key) for key in missing)
        raise PlanError(f"{where}: missing required field(s) {joined}")


def _string(
    raw: Mapping[str, Any],
    key: str,
    where: str,
    *,
    default: str | None = None,
    max_len: int = 240,
    allow_empty: bool = False,
) -> str | None:
    if key not in raw:
        return default
    value = raw[key]
    if not isinstance(value, str):
        raise PlanError(f"{where}.{key}: expected a string, got {type(value).__name__}")
    if not allow_empty and not value.strip():
        raise PlanError(f"{where}.{key}: must not be empty")
    if len(value) > max_len:
        raise PlanError(f"{where}.{key}: must be at most {max_len} characters")
    return value


def _int(
    raw: Mapping[str, Any],
    key: str,
    where: str,
    *,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    if key not in raw:
        return default
    value = raw[key]
    if not _is_int(value):
        raise PlanError(f"{where}.{key}: expected an integer, got {value!r}")
    if minimum is not None and value < minimum:
        raise PlanError(f"{where}.{key}: must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise PlanError(f"{where}.{key}: must be <= {maximum}, got {value}")
    return value


def _number(
    raw: Mapping[str, Any],
    key: str,
    where: str,
    *,
    default: float | None = None,
    minimum: float | None = None,
    exclusive_min: float | None = None,
    maximum: float | None = None,
) -> float | None:
    if key not in raw:
        return default
    value = raw[key]
    if not _is_number(value):
        raise PlanError(f"{where}.{key}: expected a number, got {value!r}")
    value = float(value)
    if minimum is not None and value < minimum:
        raise PlanError(f"{where}.{key}: must be >= {minimum:g}, got {value:g}")
    if exclusive_min is not None and value <= exclusive_min:
        raise PlanError(f"{where}.{key}: must be > {exclusive_min:g}, got {value:g}")
    if maximum is not None and value > maximum:
        raise PlanError(f"{where}.{key}: must be <= {maximum:g}, got {value:g}")
    return value


@dataclass(frozen=True)
class MockConfig:
    """Configuration for the built-in mock model."""

    text: str = DEFAULT_MOCK_TEXT


@dataclass(frozen=True)
class Step:
    """One scripted response or fault, consumed by a single incoming request."""

    fault: str = "pass"
    label: str = "pass through"
    status: int | None = None
    retry_after: float | None = None
    seconds: float | None = None
    after_chunks: int | None = None
    mode: str | None = None
    tool_name: str | None = None
    message: str | None = None

    @property
    def injected(self) -> bool:
        return self.fault != "pass"


def _derive_label(step: Step) -> str:
    fault = step.fault
    if fault == "pass":
        return "pass through"
    if fault == "rate_limit":
        return f"rate limit (429, retry-after {step.retry_after:g}s)"
    if fault == "server_error":
        label = f"server error ({step.status})"
        if step.retry_after is not None:
            label += f", retry-after {step.retry_after:g}s"
        return label
    if fault == "context_overflow":
        return "context overflow (400)"
    if fault == "timeout":
        return f"timeout after {step.seconds:g}s ({step.status})"
    if fault == "delay":
        return f"delay {step.seconds:g}s"
    if fault == "stream_cut":
        return f"cut stream after {step.after_chunks} chunks"
    if fault == "corrupt_tool_call":
        return f"corrupt tool call ({step.mode})"
    if fault == "empty_content":
        return "empty content (200)"
    return fault


def parse_step(raw: Any, index: int) -> Step:
    """Validate and normalise one step object."""

    where = f"steps[{index}]"
    if not isinstance(raw, dict):
        raise PlanError(f"{where}: expected an object, got {type(raw).__name__}")

    fault = raw.get("fault", "pass")
    if not isinstance(fault, str) or fault not in FAULTS:
        raise PlanError(f"{where}.fault: expected one of {', '.join(FAULTS)}; got {fault!r}")

    base_keys = {"fault", "label"}
    allowed: dict[str, set[str]] = {
        "pass": base_keys,
        "rate_limit": base_keys | {"status", "retry_after", "message"},
        "server_error": base_keys | {"status", "retry_after", "message"},
        "context_overflow": base_keys | {"message"},
        "timeout": base_keys | {"seconds", "status", "message"},
        "delay": base_keys | {"seconds"},
        "stream_cut": base_keys | {"after_chunks"},
        "corrupt_tool_call": base_keys | {"mode", "tool_name"},
        "empty_content": base_keys,
    }
    _check_keys(raw, allowed[fault], where)

    label = _string(raw, "label", where, max_len=160)
    message = _string(raw, "message", where, max_len=1000)

    status: int | None = None
    retry_after: float | None = None
    seconds: float | None = None
    after_chunks: int | None = None
    mode: str | None = None
    tool_name: str | None = None

    if fault == "rate_limit":
        status = _int(raw, "status", where, default=429)
        if status != 429:
            raise PlanError(f"{where}.status: rate_limit only supports status 429, got {status}")
        retry_after = _number(raw, "retry_after", where, default=1.0, minimum=0.0, maximum=3600.0)
    elif fault == "server_error":
        status = _int(raw, "status", where, default=503, minimum=500)
        if status not in {500, 502, 503, 504, 529}:
            raise PlanError(f"{where}.status: server_error supports 500, 502, 503, 504, or 529; got {status}")
        retry_after = _number(raw, "retry_after", where, default=None, minimum=0.0, maximum=3600.0)
    elif fault == "context_overflow":
        status = 400
    elif fault == "timeout":
        seconds = _number(raw, "seconds", where, default=2.0, minimum=0.0, maximum=120.0)
        status = _int(raw, "status", where, default=504)
        if status not in {408, 503, 504}:
            raise PlanError(f"{where}.status: timeout supports 408, 503, or 504; got {status}")
    elif fault == "delay":
        seconds = _number(raw, "seconds", where, default=1.0, minimum=0.0, maximum=60.0)
    elif fault == "stream_cut":
        after_chunks = _int(raw, "after_chunks", where, default=2, minimum=1, maximum=200)
    elif fault == "corrupt_tool_call":
        raw_mode = raw.get("mode", "truncated")
        if raw_mode not in {"truncated", "midstream"}:
            raise PlanError(f"{where}.mode: expected 'truncated' or 'midstream', got {raw_mode!r}")
        mode = raw_mode
        tool_name = _string(raw, "tool_name", where, max_len=128)
        if tool_name is not None:
            tool_name = tool_name.strip()
            if not tool_name:
                raise PlanError(f"{where}.tool_name: must not be blank")

    step = Step(
        fault=fault,
        label=label or "",
        status=status,
        retry_after=retry_after,
        seconds=seconds,
        after_chunks=after_chunks,
        mode=mode,
        tool_name=tool_name,
        message=message,
    )
    if not step.label:
        step = replace(step, label=_derive_label(step))
    return step


@dataclass(frozen=True)
class CheckSpec:
    """A single wire-level assertion evaluated after the command exits."""

    type: str
    params: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"type": self.type, **self.params}
        if self.description:
            data["description"] = self.description
        return data


def parse_check(raw: Any, index: int) -> CheckSpec:
    where = f"checks[{index}]"
    if not isinstance(raw, dict):
        raise PlanError(f"{where}: expected an object, got {type(raw).__name__}")

    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in CHECK_TYPES:
        raise PlanError(f"{where}.type: expected one of {', '.join(CHECK_TYPES)}; got {kind!r}")

    description = _string(raw, "description", where, default="", max_len=200, allow_empty=True) or ""
    common = {"type", "description"}
    params: dict[str, Any] = {}

    if kind == "exit_code":
        _check_keys(raw, common | {"equals", "in"}, where)
        has_equals = "equals" in raw
        has_in = "in" in raw
        if has_equals == has_in:
            raise PlanError(f"{where}: exit_code needs exactly one of 'equals' or 'in'")
        if has_equals:
            params["equals"] = _int(raw, "equals", where)
        else:
            values = raw["in"]
            if not isinstance(values, list) or not values or not all(_is_int(v) for v in values):
                raise PlanError(f"{where}.in: expected a non-empty list of integers")
            params["in"] = list(values)

    elif kind == "request_count":
        _check_keys(raw, common | {"min", "max"}, where)
        if "min" not in raw and "max" not in raw:
            raise PlanError(f"{where}: request_count needs at least one of 'min' or 'max'")
        low = _int(raw, "min", where, minimum=0)
        high = _int(raw, "max", where, minimum=0)
        if low is not None and high is not None and low > high:
            raise PlanError(f"{where}: 'min' ({low}) cannot exceed 'max' ({high})")
        if low is not None:
            params["min"] = low
        if high is not None:
            params["max"] = high

    elif kind == "min_gap":
        _check_keys(raw, common | {"after_request", "seconds"}, where, required={"after_request", "seconds"})
        params["after_request"] = _int(raw, "after_request", where, minimum=1)
        params["seconds"] = _number(raw, "seconds", where, exclusive_min=0.0, maximum=3600.0)

    elif kind == "max_duration":
        _check_keys(raw, common | {"seconds"}, where, required={"seconds"})
        params["seconds"] = _number(raw, "seconds", where, exclusive_min=0.0, maximum=3600.0)

    elif kind == "request_model":
        _check_keys(raw, common | {"at", "equals", "in"}, where, required={"at"})
        params["at"] = _int(raw, "at", where, minimum=1)
        has_equals = "equals" in raw
        has_in = "in" in raw
        if has_equals == has_in:
            raise PlanError(f"{where}: request_model needs exactly one of 'equals' or 'in'")
        if has_equals:
            params["equals"] = _string(raw, "equals", where, max_len=200)
        else:
            values = raw["in"]
            if (
                not isinstance(values, list)
                or not values
                or not all(isinstance(v, str) and v.strip() for v in values)
            ):
                raise PlanError(f"{where}.in: expected a non-empty list of non-empty strings")
            params["in"] = list(values)

    return CheckSpec(type=kind, params=params, description=description)


@dataclass(frozen=True)
class Plan:
    """A complete, validated drill plan."""

    name: str
    description: str
    steps: tuple[Step, ...]
    checks: tuple[CheckSpec, ...]
    mock: MockConfig = field(default_factory=MockConfig)
    timeout_seconds: float = 30.0

    def step_for(self, request_index: int) -> Step:
        """Return the scripted step for a 1-based request index."""

        if 1 <= request_index <= len(self.steps):
            return self.steps[request_index - 1]
        return Step()


def _parse_mock(raw: Any) -> MockConfig:
    if raw is None:
        return MockConfig()
    if not isinstance(raw, dict):
        raise PlanError(f"mock: expected an object, got {type(raw).__name__}")
    _check_keys(raw, {"text"}, "mock")
    text = _string(raw, "text", "mock", default=DEFAULT_MOCK_TEXT, max_len=4000)
    return MockConfig(text=text or DEFAULT_MOCK_TEXT)


def parse_plan(raw: Any) -> Plan:
    """Validate a decoded JSON object and return a :class:`Plan`."""

    if not isinstance(raw, dict):
        raise PlanError(f"plan: expected a JSON object, got {type(raw).__name__}")

    _check_keys(
        raw,
        {"name", "description", "version", "steps", "checks", "mock", "timeout_seconds"},
        "plan",
    )

    if "version" in raw and raw["version"] != 1:
        raise PlanError(f"plan.version: only schema version 1 is supported, got {raw['version']!r}")

    name = _string(raw, "name", "plan", default="drill", max_len=120) or "drill"
    description = _string(raw, "description", "plan", default="", max_len=1000, allow_empty=True) or ""

    raw_steps = raw.get("steps", [])
    if not isinstance(raw_steps, list):
        raise PlanError(f"plan.steps: expected a list, got {type(raw_steps).__name__}")
    if len(raw_steps) > 2000:
        raise PlanError("plan.steps: at most 2000 steps are supported")
    steps = tuple(parse_step(item, i) for i, item in enumerate(raw_steps))

    if "checks" not in raw:
        checks: tuple[CheckSpec, ...] = (CheckSpec(type="exit_code", params={"equals": 0}),)
    else:
        raw_checks = raw["checks"]
        if not isinstance(raw_checks, list) or not raw_checks:
            raise PlanError("plan.checks: expected a non-empty list (omit 'checks' to require exit code 0)")
        checks = tuple(parse_check(item, i) for i, item in enumerate(raw_checks))

    mock = _parse_mock(raw.get("mock"))
    timeout = _number(raw, "timeout_seconds", "plan", default=30.0, exclusive_min=0.1, maximum=3600.0)

    return Plan(
        name=name,
        description=description,
        steps=steps,
        checks=checks,
        mock=mock,
        timeout_seconds=float(timeout if timeout is not None else 30.0),
    )


def load_plan_file(path: str | Path) -> Plan:
    """Read and validate a JSON plan from disk."""

    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise PlanError(f"{file_path}: plan file not found") from None
    except OSError as exc:
        raise PlanError(f"{file_path}: cannot read plan: {exc}") from None

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PlanError(f"{file_path}: invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}") from None

    try:
        return parse_plan(data)
    except PlanError as exc:
        raise PlanError(f"{file_path}: {exc}") from None


def default_plan() -> Plan:
    """A no-fault plan used when the proxy is started without a plan file."""

    return Plan(
        name="live",
        description="No scripted faults; requests pass through to the mock model or upstream.",
        steps=(),
        checks=(CheckSpec(type="exit_code", params={"equals": 0}),),
    )


# ---------------------------------------------------------------------------
# Upstream URL routing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UpstreamEndpoint:
    scheme: str
    host: str
    port: int
    base_path: str
    original: str


def parse_upstream_url(url: str) -> UpstreamEndpoint:
    """Validate an upstream base URL and split it into connection parts."""

    if not isinstance(url, str) or not url.strip():
        raise PlanError("upstream URL must not be empty")
    raw = url.strip()
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise PlanError(f"upstream URL must start with http:// or https:// and include a host; got {raw!r}")
    if parts.username or parts.password:
        raise PlanError("upstream URL must not contain credentials; clients send their own auth headers")
    if parts.query or parts.fragment:
        raise PlanError("upstream URL must not contain a query string or fragment")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise PlanError(f"upstream URL has an invalid port: {raw!r}") from None
    base_path = parts.path.rstrip("/")
    if base_path == "/":
        base_path = ""
    return UpstreamEndpoint(
        scheme=parts.scheme,
        host=parts.hostname,
        port=port,
        base_path=base_path,
        original=raw.rstrip("/"),
    )


def build_upstream_target(endpoint: UpstreamEndpoint, incoming_path: str, query: str = "") -> str:
    """Map a proxy-side path onto the upstream base path.

    Incoming ``/v1/chat/completions`` is appended to the upstream base. If the
    upstream base already ends in ``/v1``, the duplicate prefix is stripped, so
    both ``https://api.openai.com/v1`` and ``https://api.anthropic.com`` work.
    """

    path = incoming_path if incoming_path.startswith("/") else "/" + incoming_path
    base = endpoint.base_path
    if base.endswith("/v1") and (path == "/v1" or path.startswith("/v1/")):
        suffix = path[3:] or "/"
    else:
        suffix = path
    target = (base + suffix) or "/"
    if query:
        target += "?" + query
    return target
