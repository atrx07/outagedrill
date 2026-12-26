from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import pytest

from outagedrill.plan import DEFAULT_MOCK_TEXT

OPENAI_BODY = {"model": "gpt-test", "messages": [{"role": "user", "content": "Hello there, secret prompt"}]}
STREAM_BODY = {**OPENAI_BODY, "stream": True}
TOOLS_BODY = {
    "model": "gpt-test",
    "messages": [{"role": "user", "content": "Weather?"}],
    "tools": [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}, "days": {"type": "integer"}},
                    "required": ["city"],
                },
            },
        }
    ],
}
ANTHROPIC_BODY = {
    "model": "claude-test",
    "max_tokens": 32,
    "messages": [{"role": "user", "content": "Hello"}],
}
ANTHROPIC_TOOLS_BODY = {
    "model": "claude-test",
    "max_tokens": 32,
    "messages": [{"role": "user", "content": "Find docs"}],
    "tools": [
        {
            "name": "search_docs",
            "description": "Search documentation",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        }
    ],
}

UPSTREAM_EVENTS: list[bytes] = [
    b'data: {"id":"up-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}\n\n',
    b'data: {"id":"up-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"alpha "},"finish_reason":null}]}\n\n',
    b'data: {"id":"up-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"beta "},"finish_reason":null}]}\n\n',
    b'data: {"id":"up-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"gamma "},"finish_reason":null}]}\n\n',
    b'data: {"id":"up-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"delta"},"finish_reason":null}]}\n\n',
    b'data: {"id":"up-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    b"data: [DONE]\n\n",
]


class FakeUpstream:
    def __init__(self, mode: str = "json") -> None:
        self.mode = mode
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length)
                outer.requests.append(
                    {
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "body": body,
                    }
                )
                self.close_connection = True
                if outer.mode == "json":
                    payload = json.dumps(
                        {
                            "id": "upstream-1",
                            "object": "chat.completion",
                            "model": "upstream-model",
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "from upstream"}, "finish_reason": "stop"}],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("X-Upstream", "yes")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                elif outer.mode == "json_echo":
                    try:
                        parsed = json.loads(body.decode("utf-8"))
                        text = parsed.get("input") or parsed.get("messages", [{}])[-1].get("content", "")
                    except Exception:
                        text = "?"
                    payload = json.dumps({"id": "resp-1", "object": "response", "echo": text}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                elif outer.mode == "sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Upstream", "yes")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        for event in UPSTREAM_EVENTS:
                            self.wfile.write(event)
                            self.wfile.flush()
                            time.sleep(0.002)
                    except (ConnectionError, OSError):
                        # The proxy may cut the stream on purpose mid-relay.
                        pass
                elif outer.mode == "error":
                    payload = json.dumps(
                        {"error": {"message": "upstream says slow down", "type": "rate_limit_error", "code": "rate_limit_exceeded"}}
                    ).encode("utf-8")
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Retry-After", "7")
                    self.send_header("X-Upstream", "yes")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                else:  # pragma: no cover
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def upstream_factory() -> Callable[[str], FakeUpstream]:
    created: list[FakeUpstream] = []

    def _make(mode: str = "json") -> FakeUpstream:
        upstream = FakeUpstream(mode)
        created.append(upstream)
        return upstream

    yield _make
    for upstream in created:
        upstream.close()


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_mock_openai_nonstream_and_stats(proxy) -> None:
    status, headers, data = proxy.json_request(OPENAI_BODY, headers={"Authorization": "Bearer super-secret"})
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    assert data["id"] == "chatcmpl-drill-1"
    assert data["object"] == "chat.completion"
    assert data["model"] == "gpt-test"
    assert data["choices"][0]["message"] == {"role": "assistant", "content": DEFAULT_MOCK_TEXT}
    assert data["choices"][0]["finish_reason"] == "stop"
    assert data["usage"]["total_tokens"] == data["usage"]["prompt_tokens"] + data["usage"]["completion_tokens"]

    code, stats = proxy.get_json("/__outagedrill/stats")
    assert code == 200
    assert stats["ok"] is True
    assert stats["mode"] == "mock"
    assert stats["request_count"] == 1
    assert stats["injected_count"] == 0
    assert stats["by_fault"] == {"pass": 1}
    record = stats["requests"][0]
    assert record["index"] == 1
    assert record["path"] == "/v1/chat/completions"
    assert record["protocol"] == "openai"
    assert record["model"] == "gpt-test"
    assert record["stream"] is False
    assert record["message_count"] == 1
    assert record["fault"] == "pass"
    assert record["injected"] is False
    assert record["status"] == 200
    assert record["upstream"] is False
    assert record["duration_ms"] is not None and record["finished_at"] >= record["started_at"]
    serialized = json.dumps(stats)
    assert "super-secret" not in serialized
    assert "secret prompt" not in serialized
    assert "Hello there" not in serialized

    code, health = proxy.get_json("/__outagedrill/health")
    assert code == 200
    assert health["ok"] is True
    assert health["service"] == "outagedrill"
    assert health["mode"] == "mock"
    assert health["version"]


def test_mock_default_model_when_missing(proxy) -> None:
    status, _, data = proxy.json_request({"messages": [{"role": "user", "content": "hi"}]})
    assert status == 200
    assert data["model"] == "drill-model"
    assert proxy.server.state.records()[0]["model"] == "drill-model"


def test_mock_openai_stream(proxy) -> None:
    status, headers, lines = proxy.stream(OPENAI_BODY)
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["cache-control"] == "no-cache"
    nonempty = [line for line in lines if line.strip()]
    assert nonempty[-1].strip() == "data: [DONE]"
    events = [json.loads(line[6:]) for line in lines if line.startswith("data: {")]
    deltas = [event["choices"][0]["delta"] for event in events]
    assert deltas[0] == {"role": "assistant", "content": ""}
    assert "".join(delta.get("content", "") for delta in deltas) == DEFAULT_MOCK_TEXT
    assert events[-1]["choices"][0]["finish_reason"] == "stop"
    assert all(event["id"] == "chatcmpl-drill-1" for event in events)
    record = proxy.server.state.records()[0]
    assert record["stream"] is True
    assert record["status"] == 200


def test_mock_anthropic_nonstream_and_stream(proxy) -> None:
    status, _, data = proxy.json_request(ANTHROPIC_BODY, path="/v1/messages")
    assert status == 200
    assert data["id"] == "msg_drill-1"
    assert data["type"] == "message"
    assert data["role"] == "assistant"
    assert data["model"] == "claude-test"
    assert data["content"] == [{"type": "text", "text": DEFAULT_MOCK_TEXT}]
    assert data["stop_reason"] == "end_turn"
    assert data["usage"]["input_tokens"] > 0

    status, headers, lines = proxy.stream(ANTHROPIC_BODY, path="/v1/messages")
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    raw = "".join(lines)
    assert "event: message_start" in raw
    assert raw.count("event: content_block_delta") == 4
    assert raw.endswith('event: message_stop\ndata: {"type":"message_stop"}\n\n')
    delta_events = [json.loads(line[6:]) for line in lines if line.startswith("data: ") and "content_block_delta" in line]
    text = "".join(event["delta"]["text"] for event in delta_events)
    assert text == DEFAULT_MOCK_TEXT

    records = proxy.server.state.records()
    assert [record["protocol"] for record in records] == ["anthropic", "anthropic"]
    assert [record["model"] for record in records] == ["claude-test", "claude-test"]


def test_unknown_endpoint_and_bad_json_do_not_consume_steps(make_proxy) -> None:
    proxy = make_proxy({"name": "strict", "steps": [{"fault": "rate_limit", "retry_after": 0}]})

    status, _, data = proxy.json_request({"model": "x", "input": "hi"}, path="/v1/responses")
    assert status == 404
    assert "mock model only implements" in data["error"]["message"]
    assert proxy.get_json("/nope")[0] == 404
    assert proxy.get_json("/__outagedrill/stats")[1]["request_count"] == 0

    status, _, data = proxy.json_request(raw_body=b"{not json")
    assert status == 400
    assert data["error"]["type"] == "invalid_request_error"

    status, _, data = proxy.json_request(raw_body=b"")
    assert status == 400
    assert data["error"]["type"] == "invalid_request_error"

    status, _, data = proxy.json_request([1, 2, 3])
    assert status == 400

    # None of the invalid requests consumed the scripted 429.
    status, _, data = proxy.json_request(OPENAI_BODY)
    assert status == 429
    assert proxy.server.state.records()[0]["fault"] == "rate_limit"


def test_rate_limit_shapes_headers_and_step_order(make_proxy) -> None:
    proxy = make_proxy(
        {
            "name": "limits",
            "steps": [
                {"fault": "rate_limit", "retry_after": 1.5, "message": "custom slowdown"},
                {"fault": "rate_limit", "retry_after": 0},
            ],
        }
    )
    status, headers, data = proxy.json_request(OPENAI_BODY)
    assert status == 429
    assert headers["retry-after"] == "1.5"
    assert data == {
        "error": {
            "message": "custom slowdown",
            "type": "rate_limit_error",
            "param": None,
            "code": "rate_limit_exceeded",
        }
    }

    status, headers, data = proxy.json_request(ANTHROPIC_BODY, path="/v1/messages")
    assert status == 429
    assert headers["retry-after"] == "0"
    assert data["type"] == "error"
    assert data["error"]["type"] == "rate_limit_error"
    assert "Rate limit reached" in data["error"]["message"]

    status, _, data = proxy.json_request(OPENAI_BODY)
    assert status == 200
    assert data["choices"][0]["message"]["content"] == DEFAULT_MOCK_TEXT

    stats = proxy.get_json("/__outagedrill/stats")[1]
    assert stats["request_count"] == 3
    assert stats["injected_count"] == 2
    assert stats["by_fault"] == {"rate_limit": 2, "pass": 1}
    assert [record["status"] for record in stats["requests"]] == [429, 429, 200]
    assert [record["retry_after"] for record in stats["requests"]] == [1.5, 0.0, None]


def test_server_error_context_overflow_timeout_and_delay(make_proxy) -> None:
    proxy = make_proxy(
        {
            "name": "errors",
            "steps": [
                {"fault": "server_error", "status": 529, "retry_after": 2},
                {"fault": "context_overflow", "message": "prompt is too long"},
                {"fault": "timeout", "seconds": 0.06, "status": 408},
                {"fault": "delay", "seconds": 0.06},
            ],
        }
    )

    status, headers, data = proxy.json_request(OPENAI_BODY)
    assert status == 529
    assert headers["retry-after"] == "2"
    assert data["error"]["code"] == "overloaded"
    assert data["error"]["type"] == "server_error"
    assert "Injected upstream outage (HTTP 529)" in data["error"]["message"]

    status, headers, data = proxy.json_request(OPENAI_BODY)
    assert status == 400
    assert "retry-after" not in headers
    assert data["error"]["code"] == "context_length_exceeded"
    assert data["error"]["message"] == "prompt is too long"

    started = time.perf_counter()
    status, headers, data = proxy.json_request(ANTHROPIC_BODY, path="/v1/messages")
    elapsed = time.perf_counter() - started
    assert status == 408
    assert elapsed >= 0.05
    assert headers["content-type"].startswith("application/json")
    assert data == {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "Upstream request timed out after 0.06s.",
        },
    }

    started = time.perf_counter()
    status, _, data = proxy.json_request(OPENAI_BODY)
    elapsed = time.perf_counter() - started
    assert status == 200
    assert elapsed >= 0.05
    assert data["choices"][0]["message"]["content"] == DEFAULT_MOCK_TEXT

    records = proxy.server.state.records()
    assert [record["status"] for record in records] == [529, 400, 408, 200]
    assert [record["fault"] for record in records] == ["server_error", "context_overflow", "timeout", "delay"]
    assert all(record["injected"] for record in records)


def test_stream_cut_openai_anthropic_and_recovery(make_proxy) -> None:
    proxy = make_proxy(
        {
            "name": "cuts",
            "mock": {"text": "One two three four."},
            "steps": [
                {"fault": "stream_cut", "after_chunks": 2},
                {"fault": "stream_cut", "after_chunks": 1},
            ],
        }
    )
    status, headers, lines = proxy.stream(OPENAI_BODY)
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    raw = "".join(lines)
    assert "[DONE]" not in raw
    assert '"finish_reason":"stop"' not in raw
    content = [
        json.loads(line[6:])["choices"][0]["delta"].get("content", "")
        for line in lines
        if line.startswith("data: {")
    ]
    assert "".join(content) == "One two "

    status, _, lines = proxy.stream(ANTHROPIC_BODY, path="/v1/messages")
    raw = "".join(lines)
    assert status == 200
    assert raw.count("event: content_block_delta") == 1
    assert "message_stop" not in raw
    assert "content_block_stop" not in raw

    # Third request passes through untouched.
    status, _, lines = proxy.stream(OPENAI_BODY)
    raw = "".join(lines)
    assert status == 200
    assert raw.endswith("data: [DONE]\n\n")
    assert '"finish_reason":"stop"' in raw

    records = proxy.server.state.records()
    assert [record["status"] for record in records] == [200, 200, 200]
    assert [record["fault"] for record in records] == ["stream_cut", "stream_cut", "pass"]


def test_stream_cut_with_fewer_chunks_than_requested_still_withholds_finish(make_proxy) -> None:
    proxy = make_proxy(
        {
            "name": "short-cut",
            "mock": {"text": "Onlyone"},
            "steps": [
                {"fault": "stream_cut", "after_chunks": 10},
                {"fault": "stream_cut", "after_chunks": 10},
            ],
        }
    )
    status, _, lines = proxy.stream(STREAM_BODY)
    raw = "".join(lines)
    assert status == 200
    assert "Onlyone" in raw
    assert '"finish_reason":"stop"' not in raw
    assert "[DONE]" not in raw
    record = proxy.server.state.records()[0]
    assert record["status"] == 200
    assert record["response_preview"] == "stream cut after 1 content chunk(s)"

    status, _, lines = proxy.stream({**ANTHROPIC_BODY, "stream": True}, path="/v1/messages")
    raw = "".join(lines)
    assert status == 200
    assert "Onlyone" in raw
    assert raw.count("event: content_block_delta") == 1
    assert "content_block_stop" not in raw
    assert "message_delta" not in raw
    assert "message_stop" not in raw
    record = proxy.server.state.records()[1]
    assert record["response_preview"] == "stream cut after 1 content chunk(s)"


def test_stream_cut_nonstream_drops_connection_then_recovers(make_proxy) -> None:
    proxy = make_proxy({"name": "drops", "steps": [{"fault": "stream_cut", "after_chunks": 2}]})
    outcome = proxy.drop_request(OPENAI_BODY)
    assert not outcome.startswith("status:")
    record = proxy.server.state.records()[0]
    assert record["status"] == "dropped"
    assert record["fault"] == "stream_cut"
    status, _, data = proxy.json_request(OPENAI_BODY)
    assert status == 200
    assert data["choices"][0]["message"]["content"] == DEFAULT_MOCK_TEXT


def test_corrupt_tool_call_nonstream_stream_and_midstream(make_proxy) -> None:
    proxy = make_proxy(
        {
            "name": "tools",
            "steps": [
                {"fault": "corrupt_tool_call"},
                {"fault": "corrupt_tool_call", "mode": "midstream"},
            ],
        }
    )
    status, _, data = proxy.json_request(TOOLS_BODY)
    assert status == 200
    choice = data["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["function"]["name"] == "get_weather"
    assert call["function"]["arguments"].startswith('{"city":"e')
    with pytest.raises(json.JSONDecodeError):
        json.loads(call["function"]["arguments"])

    status, _, lines = proxy.stream(TOOLS_BODY)
    raw = "".join(lines)
    assert status == 200
    assert "[DONE]" not in raw
    assert '"finish_reason":"tool_calls"' not in raw
    tool_chunks = [
        json.loads(line[6:])["choices"][0]["delta"]["tool_calls"][0]
        for line in lines
        if line.startswith("data: {") and json.loads(line[6:])["choices"][0]["delta"].get("tool_calls")
    ]
    assert len(tool_chunks) == 1
    assert tool_chunks[0]["function"]["name"] == "get_weather"
    args_part = tool_chunks[0]["function"]["arguments"]
    assert args_part == '{"cit'
    assert '{"city":"ex'.startswith(args_part)

    # Third request is a normal mock response.
    status, _, lines = proxy.stream(TOOLS_BODY)
    assert status == 200
    assert "".join(lines).endswith("data: [DONE]\n\n")

    records = proxy.server.state.records()
    assert [record["fault"] for record in records] == ["corrupt_tool_call", "corrupt_tool_call", "pass"]
    assert [record["status"] for record in records] == [200, 200, 200]
    assert records[0]["tools"] == ["get_weather"]
    assert records[0]["label"] == "corrupt tool call (truncated)"
    assert records[1]["label"] == "corrupt tool call (midstream)"


def test_corrupt_tool_call_anthropic_streaming(make_proxy) -> None:
    proxy = make_proxy(
        {
            "name": "tools-a",
            "steps": [
                {"fault": "corrupt_tool_call", "mode": "truncated"},
                {"fault": "corrupt_tool_call", "mode": "midstream"},
            ],
        }
    )
    status, _, lines = proxy.stream(ANTHROPIC_TOOLS_BODY, path="/v1/messages")
    raw = "".join(lines)
    assert status == 200
    assert "search_docs" in raw
    assert raw.endswith('event: message_stop\ndata: {"type":"message_stop"}\n\n')
    partials = [
        json.loads(line[6:])["delta"]["partial_json"]
        for line in lines
        if line.startswith("data: ") and "input_json_delta" in line
    ]
    with pytest.raises(json.JSONDecodeError):
        json.loads("".join(partials))

    status, _, lines = proxy.stream(ANTHROPIC_TOOLS_BODY, path="/v1/messages")
    raw = "".join(lines)
    assert status == 200
    assert "message_stop" not in raw
    assert raw.count("input_json_delta") == 1

    status, _, data = proxy.json_request(ANTHROPIC_TOOLS_BODY, path="/v1/messages")
    assert status == 200
    assert data["content"] == [{"type": "text", "text": DEFAULT_MOCK_TEXT}]


def test_empty_content_openai_anthropic_and_custom_text(make_proxy) -> None:
    proxy = make_proxy(
        {
            "name": "empty",
            "mock": {"text": "Custom mock text."},
            "steps": [{"fault": "empty_content"}, {"fault": "pass"}, {"fault": "empty_content"}],
        }
    )
    status, _, data = proxy.json_request(OPENAI_BODY)
    assert status == 200
    assert data["choices"][0]["message"]["content"] == ""

    status, _, data = proxy.json_request(OPENAI_BODY)
    assert data["choices"][0]["message"]["content"] == "Custom mock text."

    status, _, lines = proxy.stream(ANTHROPIC_BODY, path="/v1/messages")
    raw = "".join(lines)
    assert status == 200
    assert "event: content_block_delta" not in raw
    assert "event: message_stop" in raw


def test_on_event_callback_receives_finished_snapshot(make_proxy) -> None:
    events: list[dict[str, Any]] = []
    proxy = make_proxy({"name": "events", "steps": [{"fault": "rate_limit", "retry_after": 0}]}, on_event=events.append)
    assert proxy.json_request(OPENAI_BODY)[0] == 429
    assert proxy.json_request(OPENAI_BODY)[0] == 200
    assert [event["status"] for event in events] == [429, 200]
    assert [event["fault"] for event in events] == ["rate_limit", "pass"]
    assert all(event["finished_at"] is not None for event in events)


def _delay_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    from outagedrill.proxy import DrillState

    original_finish = DrillState.finish

    def slow_finish(self: Any, *args: Any, **kwargs: Any) -> None:
        # Record finalization must happen before the response is delivered; a
        # response sent first would arrive while this sleep is still running.
        time.sleep(0.2)
        original_finish(self, *args, **kwargs)

    monkeypatch.setattr(DrillState, "finish", slow_finish)


def test_mock_record_is_finished_before_response_arrives(make_proxy, monkeypatch) -> None:
    _delay_finish(monkeypatch)
    proxy = make_proxy({"name": "ordering", "steps": []})
    status, _, data = proxy.json_request(OPENAI_BODY)
    assert status == 200
    assert data["id"] == "chatcmpl-drill-1"
    record = proxy.server.state.records()[0]
    assert record["status"] == 200
    assert record["upstream"] is False
    assert record["finished_at"] is not None


def test_upstream_record_is_finished_before_response_arrives(make_proxy, upstream_factory, monkeypatch) -> None:
    _delay_finish(monkeypatch)
    upstream = upstream_factory("json")
    proxy = make_proxy({"name": "ordering", "steps": []}, mode="upstream", upstream=upstream.base_url)
    status, _, data = proxy.json_request(ANTHROPIC_BODY, path="/v1/messages")
    assert status == 200
    assert data["id"] == "upstream-1"
    assert upstream.requests[0]["path"] == "/v1/messages"
    record = proxy.server.state.records()[0]
    assert record["status"] == 200
    assert record["upstream"] is True
    assert record["finished_at"] is not None


def test_server_bind_skips_reverse_dns(make_proxy, monkeypatch) -> None:
    def fail_getfqdn(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("server bind must not perform a reverse-DNS lookup")

    monkeypatch.setattr(socket, "getfqdn", fail_getfqdn)
    proxy = make_proxy({"name": "no-dns", "steps": []})
    status, health = proxy.get_json("/__outagedrill/health")
    assert status == 200
    assert health["plan"] == "no-dns"
    assert proxy.server.server_name == "127.0.0.1"
    assert proxy.server.server_port == proxy.port


# ---------------------------------------------------------------------------
# Upstream mode
# ---------------------------------------------------------------------------


def test_upstream_nonstream_forwarding(make_proxy, upstream_factory) -> None:
    upstream = upstream_factory("json")
    proxy = make_proxy({"name": "forward", "steps": []}, mode="upstream", upstream=upstream.base_url + "/v1")
    payload = {**OPENAI_BODY, "temperature": 0.25, "extra_field": {"keep": True}}
    status, headers, data = proxy.json_request(
        payload,
        path="/v1/chat/completions?trace=abc",
        headers={"Authorization": "Bearer real-key-123", "X-Custom": "custom-value"},
    )
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    assert headers["x-upstream"] == "yes"
    assert data["id"] == "upstream-1"
    assert data["choices"][0]["message"]["content"] == "from upstream"

    assert len(upstream.requests) == 1
    forwarded = upstream.requests[0]
    assert forwarded["path"] == "/v1/chat/completions?trace=abc"
    assert json.loads(forwarded["body"]) == payload
    assert forwarded["headers"]["authorization"] == "Bearer real-key-123"
    assert forwarded["headers"]["x-custom"] == "custom-value"
    assert forwarded["headers"]["accept-encoding"] == "identity"
    assert forwarded["headers"]["content-type"] == "application/json"

    record = proxy.server.state.records()[0]
    assert record["status"] == 200
    assert record["upstream"] is True
    assert record["fault"] == "pass"
    assert record["model"] == "gpt-test"
    assert "from upstream" in record["response_preview"]
    assert "real-key-123" not in json.dumps(proxy.get_json("/__outagedrill/stats")[1])


def test_upstream_anthropic_path_without_v1_base(make_proxy, upstream_factory) -> None:
    upstream = upstream_factory("json")
    proxy = make_proxy({"name": "anthropic", "steps": []}, mode="upstream", upstream=upstream.base_url)
    status, _, data = proxy.json_request(
        ANTHROPIC_BODY,
        path="/v1/messages",
        headers={"x-api-key": "sk-ant-test", "anthropic-version": "2023-06-01"},
    )
    assert status == 200
    assert data["id"] == "upstream-1"
    forwarded = upstream.requests[0]
    assert forwarded["path"] == "/v1/messages"
    assert forwarded["headers"]["x-api-key"] == "sk-ant-test"
    assert forwarded["headers"]["anthropic-version"] == "2023-06-01"
    record = proxy.server.state.records()[0]
    assert record["protocol"] == "anthropic"
    assert record["upstream"] is True


def test_upstream_forwards_unknown_endpoints_raw(make_proxy, upstream_factory) -> None:
    upstream = upstream_factory("json_echo")
    proxy = make_proxy({"name": "raw", "steps": []}, mode="upstream", upstream=upstream.base_url + "/v1")

    raw = b'{"model":"resp-model","input":"raw input"}'
    status, _, data = proxy.json_request(raw_body=raw, path="/v1/responses?beta=1")
    assert status == 200
    assert data["echo"] == "raw input"
    assert upstream.requests[0]["path"] == "/v1/responses?beta=1"
    assert upstream.requests[0]["body"] == raw

    status, _, _ = proxy.json_request(raw_body=b"not-json-at-all", path="/v1/files")
    assert status == 200
    assert upstream.requests[1]["path"] == "/v1/files"
    assert upstream.requests[1]["body"] == b"not-json-at-all"

    records = proxy.server.state.records()
    assert records[0]["protocol"] == "unknown"
    assert records[0]["model"] == "resp-model"
    assert records[1]["protocol"] == "unknown"
    assert records[1]["model"] == "unknown"


def test_upstream_error_response_is_relayed_unchanged(make_proxy, upstream_factory) -> None:
    upstream = upstream_factory("error")
    proxy = make_proxy({"name": "relay-error", "steps": []}, mode="upstream", upstream=upstream.base_url + "/v1")
    status, headers, data = proxy.json_request(OPENAI_BODY)
    assert status == 429
    assert headers["retry-after"] == "7"
    assert headers["x-upstream"] == "yes"
    assert data["error"]["message"] == "upstream says slow down"
    record = proxy.server.state.records()[0]
    assert record["status"] == 429
    assert record["upstream"] is True
    assert record["injected"] is False
    assert record["fault"] == "pass"


def test_upstream_unreachable_returns_502(make_proxy) -> None:
    dead_port = _unused_port()
    proxy = make_proxy(
        {"name": "unreachable", "steps": []},
        mode="upstream",
        upstream=f"http://127.0.0.1:{dead_port}/v1",
        upstream_timeout=0.5,
    )
    status, headers, data = proxy.json_request(OPENAI_BODY)
    assert status == 502
    assert headers["content-type"].startswith("application/json")
    assert data["error"]["type"] == "server_error"
    assert "could not reach upstream" in data["error"]["message"]
    record = proxy.server.state.records()[0]
    assert record["status"] == 502
    assert record["upstream"] is True
    assert record["error"]


def test_upstream_stream_passthrough_and_stream_cut(make_proxy, upstream_factory) -> None:
    upstream = upstream_factory("sse")
    proxy = make_proxy(
        {"name": "upstream-cut", "steps": [{"fault": "stream_cut", "after_chunks": 3}]},
        mode="upstream",
        upstream=upstream.base_url + "/v1",
    )

    status, headers, lines = proxy.stream(OPENAI_BODY)
    raw = "".join(lines)
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["x-upstream"] == "yes"
    content = "".join(
        json.loads(line[6:])["choices"][0]["delta"].get("content", "")
        for line in lines
        if line.startswith("data: {")
    )
    assert content == "alpha beta gamma "
    assert '"content":"delta"' not in raw
    assert "gamma delta" not in raw
    assert "[DONE]" not in raw

    status, _, lines = proxy.stream(OPENAI_BODY)
    raw = "".join(lines)
    assert status == 200
    content = "".join(
        json.loads(line[6:])["choices"][0]["delta"].get("content", "")
        for line in lines
        if line.startswith("data: {")
    )
    assert content == "alpha beta gamma delta"
    assert '"finish_reason":"stop"' in raw
    assert raw.endswith("data: [DONE]\n\n")

    assert [request["path"] for request in upstream.requests] == [
        "/v1/chat/completions",
        "/v1/chat/completions",
    ]
    records = proxy.server.state.records()
    assert [record["fault"] for record in records] == ["stream_cut", "pass"]
    assert [record["upstream"] for record in records] == [True, True]
    assert [record["status"] for record in records] == [200, 200]


def test_upstream_stream_cut_more_chunks_than_upstream_sends_still_withholds_finish(
    make_proxy, upstream_factory
) -> None:
    upstream = upstream_factory("sse")
    proxy = make_proxy(
        {"name": "upstream-cut-short", "steps": [{"fault": "stream_cut", "after_chunks": 50}]},
        mode="upstream",
        upstream=upstream.base_url + "/v1",
    )
    status, _, lines = proxy.stream(STREAM_BODY)
    raw = "".join(lines)
    assert status == 200
    content = "".join(
        json.loads(line[6:])["choices"][0]["delta"].get("content", "")
        for line in lines
        if line.startswith("data: {")
    )
    assert content == "alpha beta gamma delta"
    assert '"finish_reason":"stop"' not in raw
    assert "[DONE]" not in raw
    record = proxy.server.state.records()[0]
    assert record["status"] == 200
    assert record["fault"] == "stream_cut"
    assert record["upstream"] is True
    assert record["response_preview"] == "stream cut after 4 upstream chunk(s)"


def test_upstream_stream_cut_drops_nonstream_without_calling_upstream(make_proxy, upstream_factory) -> None:
    upstream = upstream_factory("json")
    proxy = make_proxy(
        {"name": "upstream-drop", "steps": [{"fault": "stream_cut"}]},
        mode="upstream",
        upstream=upstream.base_url + "/v1",
    )
    outcome = proxy.drop_request(OPENAI_BODY)
    assert not outcome.startswith("status:")
    assert upstream.requests == []
    record = proxy.server.state.records()[0]
    assert record["status"] == "dropped"
    assert record["fault"] == "stream_cut"

    status, _, data = proxy.json_request(OPENAI_BODY)
    assert status == 200
    assert data["id"] == "upstream-1"
    assert len(upstream.requests) == 1


def test_upstream_local_faults_do_not_contact_upstream(make_proxy, upstream_factory) -> None:
    upstream = upstream_factory("json")
    proxy = make_proxy(
        {
            "name": "local-overrides",
            "steps": [
                {"fault": "rate_limit", "retry_after": 0},
                {"fault": "corrupt_tool_call"},
                {"fault": "empty_content"},
                {"fault": "context_overflow"},
            ],
        },
        mode="upstream",
        upstream=upstream.base_url + "/v1",
    )
    assert proxy.json_request(OPENAI_BODY)[0] == 429

    status, _, data = proxy.json_request(TOOLS_BODY)
    assert status == 200
    assert data["choices"][0]["finish_reason"] == "tool_calls"

    status, _, data = proxy.json_request(OPENAI_BODY)
    assert status == 200
    assert data["choices"][0]["message"]["content"] == ""

    assert proxy.json_request(OPENAI_BODY)[0] == 400
    assert upstream.requests == []

    status, _, data = proxy.json_request(OPENAI_BODY)
    assert status == 200
    assert data["id"] == "upstream-1"
    assert len(upstream.requests) == 1

    records = proxy.server.state.records()
    assert [record["upstream"] for record in records] == [False, False, False, False, True]


def test_upstream_delay_then_forward(make_proxy, upstream_factory) -> None:
    upstream = upstream_factory("json")
    proxy = make_proxy(
        {"name": "slow", "steps": [{"fault": "delay", "seconds": 0.05}]},
        mode="upstream",
        upstream=upstream.base_url + "/v1",
    )
    started = time.perf_counter()
    status, _, data = proxy.json_request(OPENAI_BODY)
    elapsed = time.perf_counter() - started
    assert status == 200
    assert data["id"] == "upstream-1"
    assert elapsed >= 0.045
    assert len(upstream.requests) == 1
    assert proxy.server.state.records()[0]["fault"] == "delay"


def test_upstream_mode_requires_upstream_and_mock_rejects_it() -> None:
    from outagedrill.plan import default_plan
    from outagedrill.proxy import DrillState

    with pytest.raises(ValueError, match="requires an upstream URL"):
        DrillState(default_plan(), mode="upstream", upstream=None)
    with pytest.raises(ValueError, match="only valid in upstream mode"):
        DrillState(default_plan(), mode="mock", upstream="http://127.0.0.1:1/v1")
    with pytest.raises(ValueError, match="mode must be"):
        DrillState(default_plan(), mode="weird")
