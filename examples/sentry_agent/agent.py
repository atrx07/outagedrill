"""Sentry-traced example agent for OutageDrill's four drills.

This is an *optional example*, deliberately kept outside OutageDrill's
zero-dependency core. It is the same teaching agent as
``outagedrill/demo_agent.py`` (naive = happy path only, hardened = validates,
retries, fails over), plus manual Sentry Agent Tracing spans:

- one ``gen_ai.invoke_agent`` span per run, with a conversation ID per drill;
- one ``gen_ai.chat`` span per model request attempt (retries and the
  failover are separate spans, token usage attached from the response);
- one ``gen_ai.execute_tool`` span when the agent acts on a tool call,
  including when the tool call is broken.

Tracing is optional and keyless by default:

- ``SENTRY_DSN`` unset (or ``sentry-sdk`` not installed): spans are recorded
  locally only. Set ``AGENT_SPAN_LOG=/path/spans.jsonl`` to keep them.
- ``SENTRY_DSN`` set and ``pip install sentry-sdk`` done: real traces are
  sent to Sentry. The DSN is read from the environment only — never hardcode
  it, never paste it into chat or commits.

Run it through OutageDrill (from the repo root):

    OUTAGEDRILL_DEMO_MODE=rate-limit-429 \
      python -m outagedrill run outagedrill/drills/rate-limit-429.json \
      -- python examples/sentry_agent/agent.py hardened

or run all eight drill/variant combinations with ``run_drills.py``.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Iterator

MODES = ("rate-limit-429", "stream-cut", "corrupt-tool-call", "failover-503")
AGENT_NAME = os.environ.get("AGENT_NAME", "outagedrill-sentry-agent")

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

# Drill traffic goes to the local proxy; never consult system proxy settings.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------------------
# Tracing: Sentry when configured, local span log always
# ---------------------------------------------------------------------------


class Span:
    """A span handle that works with or without a live Sentry SDK.

    Supports sentry-sdk 3.x (streamed spans: ``start_span(name=, attributes=)``
    with ``sentry.op`` as an attribute, ok/error status) and 2.x
    (``start_span(op=, name=)`` + ``set_data``). Detailed status is always
    kept in the local span log and as a span attribute.
    """

    def __init__(self, tracer: "Tracer", op: str, name: str) -> None:
        self._tracer = tracer
        self.op = op
        self.name = name
        self.data: dict[str, Any] = {}
        self.status = "ok"
        self._sentry_span: Any = None
        self._started = 0.0

    def set_data(self, key: str, value: Any) -> None:
        if value is None:
            return
        self.data[key] = value
        if self._sentry_span is not None:
            self._tracer._set_attr(self._sentry_span, key, value)

    def set_status(self, status: str) -> None:
        self.status = status

    def __enter__(self) -> "Span":
        self._started = time.monotonic()
        if self._tracer.sentry is not None:
            self._sentry_span = self._tracer._start_span(
                self.op, self.name, dict(self.data))
            self._sentry_span.__enter__()
        return self

    def __exit__(self, *exc: Any) -> None:
        duration_ms = round((time.monotonic() - self._started) * 1000, 2)
        if exc and exc[0] is not None and self.status == "ok":
            self.status = "internal_error"
        if self._sentry_span is not None:
            self._tracer._finish_span(self._sentry_span, self.status)
            self._sentry_span.__exit__(*exc)
        self._tracer.record({
            "op": self.op,
            "name": self.name,
            "status": self.status,
            "duration_ms": duration_ms,
            "data": self.data,
        })


class Tracer:
    """Sentry SDK if DSN + package are present; local JSONL span log either way."""

    def __init__(self) -> None:
        self.sentry: Any = None
        self.live = False
        dsn = os.environ.get("SENTRY_DSN", "").strip()
        if dsn:
            try:
                import sentry_sdk
            except ImportError:
                print("agent: SENTRY_DSN set but sentry-sdk is not installed; "
                      "tracing locally only (pip install sentry-sdk)",
                      file=sys.stderr)
            else:
                init_kwargs: dict[str, Any] = {
                    "dsn": dsn,
                    "traces_sample_rate": float(
                        os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "1.0")),
                    "environment": os.environ.get(
                        "SENTRY_ENVIRONMENT", "outagedrill"),
                }
                if int(str(getattr(sentry_sdk, "VERSION", "0")).split(".")[0]) >= 3:
                    # SDK 3.x: opt in to gen_ai input/output capture.
                    init_kwargs["data_collection"] = {
                        "gen_ai": {"inputs": True, "outputs": True}}
                sentry_sdk.init(**init_kwargs)
                self.sentry = sentry_sdk
                self.live = True
        self._log_path = os.environ.get("AGENT_SPAN_LOG", "").strip()
        if self._log_path:
            # Fresh log per run so run_drills.py can attribute spans exactly.
            with contextlib.suppress(OSError):
                os.unlink(self._log_path)

    # -- sentry-sdk version compat -------------------------------------
    def _sdk_major(self) -> int:
        version = getattr(self.sentry, "VERSION", "0") or "0"
        try:
            return int(str(version).split(".")[0])
        except ValueError:
            return 0

    def _start_span(self, op: str, name: str, data: dict[str, Any]) -> Any:
        if self._sdk_major() >= 3:
            attributes = {"sentry.op": op, **data}
            return self.sentry.start_span(name=name, attributes=attributes)
        span = self.sentry.start_span(op=op, name=name)
        return span

    def _set_attr(self, span: Any, key: str, value: Any) -> None:
        if hasattr(span, "set_attribute"):
            # Streamed-span attributes must be scalars; stringify the rest.
            if not isinstance(value, (str, int, float, bool)):
                value = json.dumps(value)
            span.set_attribute(key, value)
        elif hasattr(span, "set_data"):
            span.set_data(key, value)

    def _finish_span(self, span: Any, status: str) -> None:
        if status != "ok":
            self._set_attr(span, "outagedrill.span_status", status)
        if hasattr(span, "set_status"):
            span.set_status(status)
        elif status != "ok":
            try:
                from sentry_sdk.traces import SpanStatus
                span.status = SpanStatus.ERROR
            except Exception:
                pass

    @contextlib.contextmanager
    def transaction(self, op: str, name: str) -> Iterator[Span]:
        """Root span for the run (a segment/transaction when Sentry is live)."""
        span = Span(self, op, name)
        with span:
            yield span

    def span(self, op: str, name: str) -> Span:
        return Span(self, op, name)

    def record(self, entry: dict[str, Any]) -> None:
        if not self._log_path:
            return
        with open(self._log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def flush(self) -> None:
        if self.sentry is not None:
            self.sentry.flush(timeout=5)


TRACER = Tracer()
CONVERSATION_ID = ""  # set per run in main()


def _chat_span(model: str, attempt: int) -> Span:
    span = TRACER.span("gen_ai.chat", f"chat {model}")
    span.data.update({
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "openai",
        "gen_ai.request.model": model,
        "gen_ai.conversation.id": CONVERSATION_ID,
        "gen_ai.agent.name": AGENT_NAME,
        "gen_ai.input.messages": json.dumps([{
            "role": "user",
            "parts": [{"type": "text",
                       "content": "What's the weather in Bengaluru?"}],
        }]),
        "outagedrill.attempt": attempt,
    })
    return span


def _finish_chat_span(span: Span, status: int, data: Any) -> None:
    span.set_data("http.response.status_code", status)
    if isinstance(data, dict):
        usage = data.get("usage") or {}
        span.set_data("gen_ai.usage.input_tokens", usage.get("prompt_tokens"))
        span.set_data("gen_ai.usage.output_tokens", usage.get("completion_tokens"))
        span.set_data("gen_ai.usage.total_tokens", usage.get("total_tokens"))
        span.set_data("gen_ai.response.model", data.get("model"))
        span.set_data("gen_ai.response.id", data.get("id"))
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            finish = choices[0].get("finish_reason")
            if finish:
                span.set_data("gen_ai.response.finish_reasons",
                              json.dumps([finish]))
            text = _reply_text(data)
            if text:
                span.set_data("gen_ai.output.messages", json.dumps([{
                    "role": "assistant",
                    "parts": [{"type": "text", "content": text}],
                }]))
    if status != 200:
        span.set_status("internal_error")


# ---------------------------------------------------------------------------
# Wire client (same shape as outagedrill/demo_agent.py)
# ---------------------------------------------------------------------------


def _endpoint() -> str:
    base = os.environ.get("OPENAI_BASE_URL", "").strip()
    if not base:
        raise RuntimeError(
            "OPENAI_BASE_URL is not set; run this through `outagedrill run`")
    return base.rstrip("/") + "/chat/completions"


def _headers() -> dict[str, str]:
    key = os.environ.get("OPENAI_API_KEY", "outagedrill-local")
    return {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}


def _payload(model: str = "drill-model", *, stream: bool = False,
             tools: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "What's the weather in Bengaluru?"}],
        "stream": stream,
    }
    if tools:
        payload["tools"] = [TOOL]
        payload["tool_choice"] = {"type": "function",
                                  "function": {"name": "get_weather"}}
    return payload


def _header(headers: dict[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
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


def _post(payload: dict[str, Any],
          timeout: float = 10.0) -> tuple[int, dict[str, str], Any]:
    request = urllib.request.Request(
        _endpoint(), data=json.dumps(payload).encode("utf-8"),
        headers=_headers(), method="POST")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            headers = dict(response.headers.items())
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {"raw": raw}
            return response.status, headers, data
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        headers = dict(exc.headers.items())
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw}
        return exc.code, headers, data


def _post_stream(payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    """Read an SSE stream and report whether it finished cleanly."""
    request = urllib.request.Request(
        _endpoint(), data=json.dumps(payload).encode("utf-8"),
        headers=_headers(), method="POST")
    try:
        response = _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw}
        return {"status": exc.code, "text": "", "done": False,
                "finish_reason": None, "error": _error_text(data), "usage": None}

    parts: list[str] = []
    done = False
    finish_reason: str | None = None
    error: str | None = None
    usage: Any = None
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
            if isinstance(chunk, dict) and chunk.get("usage"):
                usage = chunk["usage"]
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
        with contextlib.suppress(Exception):
            response.close()
    return {"status": getattr(response, "status", 200), "text": "".join(parts),
            "done": done, "finish_reason": finish_reason, "error": error,
            "usage": usage}


def _execute_tool(name: str, arguments: Any) -> str:
    """Fake tool execution, traced. Broken arguments are recorded, not run."""
    with TRACER.span("gen_ai.execute_tool", f"execute_tool {name}") as span:
        span.set_data("gen_ai.operation.name", "execute_tool")
        span.set_data("gen_ai.tool.name", name)
        span.set_data("gen_ai.agent.name", AGENT_NAME)
        span.set_data("gen_ai.conversation.id", CONVERSATION_ID)
        if isinstance(arguments, str):
            span.set_data("gen_ai.tool.call.arguments", arguments[:500])
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError as exc:
                span.set_data("outagedrill.tool_arguments_valid", False)
                span.set_data("error.type", "invalid_tool_arguments")
                span.set_status("invalid_argument")
                raise ValueError(f"tool call is not valid JSON ({exc})") from exc
        else:
            parsed = arguments
        if not isinstance(parsed, dict):
            span.set_data("outagedrill.tool_arguments_valid", False)
            span.set_status("invalid_argument")
            raise ValueError("arguments must decode to an object")
        span.set_data("outagedrill.tool_arguments_valid", True)
        span.set_data("gen_ai.tool.call.arguments",
                      json.dumps(parsed, sort_keys=True)[:500])
        city = parsed.get("city", "Bengaluru")
        result = f"sunny, 29°C in {city} (mock tool result)"
        span.set_data("gen_ai.tool.call.result", result)
        return result


# ---------------------------------------------------------------------------
# Naive agent: happy path only
# ---------------------------------------------------------------------------


def run_naive(mode: str) -> int:
    if mode == "rate-limit-429":
        with _chat_span("drill-model", 1) as span:
            status, _, data = _post(_payload())
            _finish_chat_span(span, status, data)
        if status != 200:
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}",
                  file=sys.stderr)
            return 1
        print(f"agent: {_reply_text(data)}")
        return 0

    if mode == "stream-cut":
        with _chat_span("drill-model", 1) as span:
            result = _post_stream(_payload(stream=True))
            _finish_chat_span(span, result["status"], {"usage": result["usage"]})
            span.set_data("outagedrill.stream_done", result["done"])
            if not result["done"]:
                span.set_status("internal_error")
            span.set_data("gen_ai.response.finish_reasons",
                          [result["finish_reason"]] if result["finish_reason"] else [])
        # Bug (kept from the demo): a cut stream still prints as success.
        print(f"agent: {result['text'].strip()}")
        return 0

    if mode == "corrupt-tool-call":
        with _chat_span("drill-model", 1) as span:
            status, _, data = _post(_payload(tools=True))
            _finish_chat_span(span, status, data)
        if status != 200:
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}",
                  file=sys.stderr)
            return 1
        tool_calls = data["choices"][0]["message"].get("tool_calls") or []
        function = tool_calls[0]["function"]
        try:
            result = _execute_tool(function.get("name") or "get_weather",
                                   function.get("arguments"))
        except ValueError as exc:
            print(f"agent: {exc}: {function.get('arguments')!r}", file=sys.stderr)
            return 1
        print(f"agent: {result}")
        return 0

    if mode == "failover-503":
        with _chat_span("primary-model", 1) as span:
            status, _, data = _post(_payload(model="primary-model"))
            _finish_chat_span(span, status, data)
        if status != 200:
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}",
                  file=sys.stderr)
            return 1
        print(f"agent: {_reply_text(data)}")
        return 0

    print(f"unknown demo mode: {mode}", file=sys.stderr)
    return 2


# ---------------------------------------------------------------------------
# Hardened agent: validates, retries, fails over
# ---------------------------------------------------------------------------


def _sleep_after(headers: dict[str, str], fallback: float) -> float:
    raw = _header(headers, "Retry-After")
    delay = fallback
    if raw is not None:
        with contextlib.suppress(ValueError):
            delay = max(0.0, float(raw))
    delay = min(delay, 10.0)
    time.sleep(delay)
    return delay


def run_hardened(mode: str) -> int:
    if mode == "rate-limit-429":
        for attempt in range(1, 4):
            with _chat_span("drill-model", attempt) as span:
                status, headers, data = _post(_payload())
                _finish_chat_span(span, status, data)
                if status == 429:
                    span.set_data("http.response.header.retry_after",
                                  _header(headers, "Retry-After"))
            if status == 200:
                print(f"agent: {_reply_text(data)}")
                return 0
            if status == 429:
                print("agent: rate limited; backing off for Retry-After",
                      file=sys.stderr)
                _sleep_after(headers, fallback=0.5 * attempt)
                continue
            if 500 <= status < 600:
                print(f"agent: upstream error {status}; retrying", file=sys.stderr)
                time.sleep(0.2 * attempt)
                continue
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}",
                  file=sys.stderr)
            return 1
        print("agent: exhausted retries", file=sys.stderr)
        return 1

    if mode == "stream-cut":
        for attempt in range(1, 3):
            with _chat_span("drill-model", attempt) as span:
                result = _post_stream(_payload(stream=True))
                _finish_chat_span(span, result["status"],
                                  {"usage": result["usage"]})
                span.set_data("outagedrill.stream_done", result["done"])
                if not result["done"]:
                    span.set_status("internal_error")
            if not result["done"]:
                span.set_status("internal_error")
                span.set_data("gen_ai.response.finish_reasons",
                              [result["finish_reason"]]
                              if result["finish_reason"] else [])
            complete = (result["status"] == 200 and result["done"]
                        and result["finish_reason"] in {"stop", "tool_calls"}
                        and not result["error"])
            if complete:
                print(f"agent: {result['text'].strip()}")
                return 0
            print(f"agent: incomplete stream on attempt {attempt} "
                  f"(done={result['done']}, "
                  f"finish_reason={result['finish_reason']}); retrying",
                  file=sys.stderr)
            time.sleep(0.1)
        print("agent: could not obtain a complete stream", file=sys.stderr)
        return 1

    if mode == "corrupt-tool-call":
        for attempt in range(1, 4):
            with _chat_span("drill-model", attempt) as span:
                status, _, data = _post(_payload(tools=True))
                _finish_chat_span(span, status, data)
            if status != 200:
                print(f"agent: request failed with HTTP {status}: "
                      f"{_error_text(data)}", file=sys.stderr)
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
            try:
                result = _execute_tool(function.get("name") or "get_weather",
                                       function.get("arguments"))
            except ValueError as exc:
                print(f"agent: rejecting malformed tool call from "
                      f"{function.get('name')!r}: {exc}", file=sys.stderr)
                time.sleep(0.1)
                continue
            print(f"agent: validated tool call -> {result}")
            return 0
        print("agent: could not obtain a valid response", file=sys.stderr)
        return 1

    if mode == "failover-503":
        for attempt in range(1, 4):
            model = "primary-model" if attempt == 1 else "fallback-model"
            with _chat_span(model, attempt) as span:
                status, _, data = _post(_payload(model=model))
                _finish_chat_span(span, status, data)
            if status == 200:
                print(f"agent: {_reply_text(data)} (served by {model})")
                return 0
            if status in {429, 500, 502, 503, 504, 529} and attempt < 3:
                print(f"agent: {model} returned HTTP {status}; failing over",
                      file=sys.stderr)
                time.sleep(0.1 * attempt)
                continue
            print(f"agent: request failed with HTTP {status}: {_error_text(data)}",
                  file=sys.stderr)
            return 1
        return 1

    print(f"unknown demo mode: {mode}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    global CONVERSATION_ID
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in {"naive", "hardened"}:
        print("usage: python examples/sentry_agent/agent.py {naive|hardened}",
              file=sys.stderr)
        return 2
    variant = args[0]
    mode = os.environ.get("OUTAGEDRILL_DEMO_MODE", "rate-limit-429")
    if mode not in MODES:
        print(f"unknown OUTAGEDRILL_DEMO_MODE: {mode}", file=sys.stderr)
        return 2
    CONVERSATION_ID = os.environ.get("CONVERSATION_ID") or (
        f"{mode}-{variant}-{uuid.uuid4().hex[:8]}")
    if TRACER.sentry is not None:
        # Group this run in Sentry's Conversations view (SDK 3.x helper;
        # gen_ai.conversation.id attributes below cover 2.x).
        ai = getattr(TRACER.sentry, "ai", None)
        setter = getattr(ai, "set_conversation_id", None)
        if callable(setter):
            with contextlib.suppress(Exception):
                setter(CONVERSATION_ID)
    try:
        with TRACER.transaction(
                "gen_ai.invoke_agent", f"invoke_agent {AGENT_NAME}") as root:
            root.set_data("gen_ai.operation.name", "invoke_agent")
            root.set_data("gen_ai.agent.name", AGENT_NAME)
            root.set_data("gen_ai.conversation.id", CONVERSATION_ID)
            root.set_data("outagedrill.drill", mode)
            root.set_data("outagedrill.variant", variant)
            code = run_naive(mode) if variant == "naive" else run_hardened(mode)
            if code != 0:
                root.set_status("internal_error")
    except Exception as exc:
        print(f"agent: unexpected error: {exc}", file=sys.stderr)
        code = 1
    TRACER.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
