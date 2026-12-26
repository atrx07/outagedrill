"""Tiny demo agent used by ``outagedrill demo``.

It is intentionally small and stdlib-only so the demo works without an API key,
an SDK, or network access. The ``naive`` variant handles only the happy path;
the ``hardened`` variant validates the wire and retries or fails over.

This file is a teaching fixture, not a production client. Point ``outagedrill
run`` at *your own* command to drill your real application.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

MODES = ("rate-limit-429", "stream-cut", "corrupt-tool-call", "failover-503")

TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Look up the current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    },
}


# Demo requests go to the local proxy, so never consult system proxy settings.
# On macOS, urllib's automatic proxy bypass lookup can stall for seconds.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _endpoint() -> str:
    base = os.environ.get("OPENAI_BASE_URL", "").strip()
    if not base:
        raise RuntimeError("OPENAI_BASE_URL is not set; run this through `outagedrill demo` or `outagedrill run`")
    return base.rstrip("/") + "/chat/completions"


def _headers() -> dict[str, str]:
    key = os.environ.get("OPENAI_API_KEY", "outagedrill-local")
    return {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}


def _payload(model: str = "drill-model", *, stream: bool = False, tools: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "What's the weather in Bengaluru?"}],
        "stream": stream,
    }
    if tools:
        payload["tools"] = [TOOL]
        payload["tool_choice"] = {"type": "function", "function": {"name": "get_weather"}}
    return payload


def _header(headers: dict[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


def _error_text(data: Any) -> str:
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
    return json.dumps(data, ensure_ascii=False)[:300]


def _reply_text(data: Any) -> str:
    try:
        content = data["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError):
        content = None
    return content if isinstance(content, str) else ""


def _post(payload: dict[str, Any], timeout: float = 10.0) -> tuple[int, dict[str, str], Any]:
    request = urllib.request.Request(
        _endpoint(),
        data=json.dumps(payload).encode("utf-8"),
        headers=_headers(),
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            headers = {key: value for key, value in response.headers.items()}
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {"raw": raw}
            return response.status, headers, data
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        headers = {key: value for key, value in exc.headers.items()}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw}
        return exc.code, headers, data


def _post_stream(payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    """Read an SSE stream and report whether it finished cleanly."""

    request = urllib.request.Request(
        _endpoint(),
        data=json.dumps(payload).encode("utf-8"),
        headers=_headers(),
        method="POST",
    )
    try:
        response = _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw}
        return {"status": exc.code, "text": "", "done": False, "finish_reason": None, "error": _error_text(data)}

    parts: list[str] = []
    done = False
    finish_reason: str | None = None
    error: str | None = None
    try:
        for raw_line in response:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data_part = line[5:].strip()
            if data_part == "[DONE]":
                done = True
                continue
            try:
                chunk = json.loads(data_part)
            except json.JSONDecodeError:
                continue
            choices = chunk.get("choices") if isinstance(chunk, dict) else None
            if not choices:
                continue
            choice = choices[0] if isinstance(choices[0], dict) else {}
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            if isinstance(delta.get("content"), str):
                parts.append(delta["content"])
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
    except Exception as exc:  # connection dropped mid-stream
        error = str(exc)
    finally:
        try:
            response.close()
        except Exception:
            pass
    return {
        "status": getattr(response, "status", 200),
        "text": "".join(parts),
        "done": done,
        "finish_reason": finish_reason,
        "error": error,
    }


# ---------------------------------------------------------------------------
# Naive agent: happy path only
# ---------------------------------------------------------------------------


def run_naive(mode: str) -> int:
    if mode == "rate-limit-429":
        status, _, data = _post(_payload())
        if status != 200:
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}", file=sys.stderr)
            return 1
        print(f"agent: {_reply_text(data)}")
        return 0

    if mode == "stream-cut":
        result = _post_stream(_payload(stream=True))
        # Bug: a 200 stream that stops early still prints partial text as success.
        print(f"agent: {result['text'].strip()}")
        return 0

    if mode == "corrupt-tool-call":
        status, _, data = _post(_payload(tools=True))
        if status != 200:
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}", file=sys.stderr)
            return 1
        tool_calls = data["choices"][0]["message"].get("tool_calls") or []
        arguments = tool_calls[0]["function"]["arguments"]
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError as exc:
            print(f"agent: tool call is not valid JSON ({exc}): {arguments!r}", file=sys.stderr)
            return 1
        print(f"agent: executing tool with {parsed}")
        return 0

    if mode == "failover-503":
        status, _, data = _post(_payload(model="primary-model"))
        if status != 200:
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}", file=sys.stderr)
            return 1
        print(f"agent: {_reply_text(data)}")
        return 0

    print(f"unknown demo mode: {mode}", file=sys.stderr)
    return 2


# ---------------------------------------------------------------------------
# Hardened agent: validates, retries, fails over
# ---------------------------------------------------------------------------


def _sleep_after(headers: dict[str, str], fallback: float) -> None:
    raw = _header(headers, "Retry-After")
    delay = fallback
    if raw is not None:
        try:
            delay = max(0.0, float(raw))
        except ValueError:
            delay = fallback
    time.sleep(min(delay, 10.0))


def run_hardened(mode: str) -> int:
    if mode == "rate-limit-429":
        for attempt in range(1, 4):
            status, headers, data = _post(_payload())
            if status == 200:
                print(f"agent: {_reply_text(data)}")
                return 0
            if status == 429:
                print("agent: rate limited; backing off for Retry-After", file=sys.stderr)
                _sleep_after(headers, fallback=0.5 * attempt)
                continue
            if 500 <= status < 600:
                print(f"agent: upstream error {status}; retrying", file=sys.stderr)
                time.sleep(0.2 * attempt)
                continue
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}", file=sys.stderr)
            return 1
        print("agent: exhausted retries", file=sys.stderr)
        return 1

    if mode == "stream-cut":
        for attempt in range(1, 3):
            result = _post_stream(_payload(stream=True))
            complete = (
                result["status"] == 200
                and result["done"]
                and result["finish_reason"] in {"stop", "tool_calls"}
                and not result["error"]
            )
            if complete:
                print(f"agent: {result['text'].strip()}")
                return 0
            print(
                f"agent: incomplete stream on attempt {attempt} "
                f"(done={result['done']}, finish_reason={result['finish_reason']}); retrying",
                file=sys.stderr,
            )
            time.sleep(0.1)
        print("agent: could not obtain a complete stream", file=sys.stderr)
        return 1

    if mode == "corrupt-tool-call":
        for _attempt in range(1, 4):
            status, _, data = _post(_payload(tools=True))
            if status != 200:
                print(f"agent: request failed with HTTP {status}: {_error_text(data)}", file=sys.stderr)
                return 1
            message = data["choices"][0]["message"]
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                text = _reply_text(data)
                if text.strip():
                    print(f"agent: {text.strip()}")
                    return 0
                print("agent: empty response; asking again", file=sys.stderr)
                time.sleep(0.1)
                continue
            function = tool_calls[0].get("function") or {}
            name = function.get("name")
            arguments = function.get("arguments")
            try:
                parsed = json.loads(arguments)
                if not isinstance(parsed, dict):
                    raise ValueError("arguments must decode to an object")
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                print(f"agent: rejecting malformed tool call from {name!r}: {exc}", file=sys.stderr)
                time.sleep(0.1)
                continue
            print(f"agent: validated tool call {name}({json.dumps(parsed, sort_keys=True)})")
            return 0
        print("agent: could not obtain a valid response", file=sys.stderr)
        return 1

    if mode == "failover-503":
        for attempt in range(1, 4):
            model = "primary-model" if attempt == 1 else "fallback-model"
            status, _, data = _post(_payload(model=model))
            if status == 200:
                print(f"agent: {_reply_text(data)} (served by {model})")
                return 0
            if status in {429, 500, 502, 503, 504, 529} and attempt < 3:
                print(f"agent: {model} returned HTTP {status}; failing over", file=sys.stderr)
                time.sleep(0.1 * attempt)
                continue
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}", file=sys.stderr)
            return 1
        return 1

    print(f"unknown demo mode: {mode}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in {"naive", "hardened"}:
        print("usage: python -m outagedrill.demo_agent {naive|hardened}", file=sys.stderr)
        return 2
    variant = args[0]
    mode = os.environ.get("OUTAGEDRILL_DEMO_MODE", "rate-limit-429")
    if mode not in MODES:
        print(f"unknown OUTAGEDRILL_DEMO_MODE: {mode}", file=sys.stderr)
        return 2
    try:
        return run_naive(mode) if variant == "naive" else run_hardened(mode)
    except Exception as exc:
        print(f"agent: unexpected error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
