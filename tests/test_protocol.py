from __future__ import annotations

import json

import pytest

from outagedrill.protocol import (
    ANTHROPIC,
    OPENAI,
    UNKNOWN,
    choose_tool_name,
    corrupt_tool_frames,
    corrupt_tool_json,
    detect_protocol,
    empty_frames,
    empty_json,
    estimate_tokens,
    extract_tool_names,
    join_frames,
    make_error,
    make_truncated_args,
    meaningful_sse_event,
    mock_text_frames,
    mock_text_json,
    request_meta,
    split_text,
    terminal_sse_event,
)

OPENAI_TOOLS_BODY = {
    "model": "gpt-test",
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
        },
        {
            "type": "function",
            "function": {
                "name": "list_alerts",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ],
}

ANTHROPIC_TOOLS_BODY = {
    "model": "claude-test",
    "tools": [
        {
            "name": "search_docs",
            "description": "Search docs",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                "required": ["query", "limit"],
            },
        }
    ],
}


def parse_sse(lines: list[str]) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        if line.startswith("data: "):
            payload = line[6:].strip()
            if payload != "[DONE]":
                events.append(json.loads(payload))
    return events


@pytest.mark.parametrize(
    "path, protocol",
    [
        ("/v1/chat/completions", OPENAI),
        ("/chat/completions", OPENAI),
        ("/v1/chat/completions?x=1", OPENAI),
        ("/v1/messages", ANTHROPIC),
        ("/messages", ANTHROPIC),
        ("/v1/messages/", ANTHROPIC),
        ("/v1/responses", UNKNOWN),
        ("/v1/embeddings", UNKNOWN),
        ("/", UNKNOWN),
    ],
)
def test_detect_protocol(path: str, protocol: str) -> None:
    assert detect_protocol(path) == protocol


def test_split_text_and_estimate_tokens() -> None:
    parts = split_text("Mock reply from OutageDrill.")
    assert parts == ["Mock ", "reply ", "from ", "OutageDrill."]
    assert "".join(parts) == "Mock reply from OutageDrill."
    assert split_text("") == []
    assert split_text("  leading") == ["  ", "leading"]
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("a" * 20) == 5


def test_extract_tool_names_and_choice() -> None:
    assert extract_tool_names(OPENAI_TOOLS_BODY, OPENAI) == ["get_weather", "list_alerts"]
    assert extract_tool_names({"functions": [{"name": "legacy_fn"}]}, OPENAI) == ["legacy_fn"]
    assert extract_tool_names(ANTHROPIC_TOOLS_BODY, ANTHROPIC) == ["search_docs"]
    assert extract_tool_names({"tools": [{"name": "flat"}], "functions": [{"name": "fn"}]}, OPENAI) == ["flat", "fn"]
    assert extract_tool_names({"tools": "nope"}, OPENAI) == []

    assert choose_tool_name(OPENAI_TOOLS_BODY, OPENAI) == "get_weather"
    assert choose_tool_name(ANTHROPIC_TOOLS_BODY, ANTHROPIC) == "search_docs"
    assert choose_tool_name(OPENAI_TOOLS_BODY, OPENAI, "override") == "override"
    assert choose_tool_name({"tools": [{"function": {"name": "a"}}, {"function": {"name": "b"}}], "tool_choice": {"type": "function", "function": {"name": "b"}}}, OPENAI) == "b"
    assert choose_tool_name({"tools": [], "tool_choice": {"name": "chosen"}}, ANTHROPIC) == "chosen"
    assert choose_tool_name({}, OPENAI) == "lookup"


@pytest.mark.parametrize(
    "body, protocol, expected_prefix",
    [
        (OPENAI_TOOLS_BODY, OPENAI, '{"city":"e'),
        (ANTHROPIC_TOOLS_BODY, ANTHROPIC, '{"query":"example'),
        ({}, OPENAI, "{"),
        ({"tools": [{"type": "function", "function": {"name": "noop", "parameters": {"type": "object"}}}]}, OPENAI, "{"),
        (
            {
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "nested",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "mode": {"enum": ["fast", "slow"]},
                                    "flags": {"type": "array"},
                                    "config": {"type": "object", "properties": {"on": {"type": "boolean"}}},
                                },
                                "required": ["mode", "flags", "config"],
                            },
                        },
                    }
                ]
            },
            OPENAI,
            '{"mode":"fast","flags":',
        ),
    ],
)
def test_make_truncated_args_is_invalid_json(body: dict, protocol: str, expected_prefix: str) -> None:
    args = make_truncated_args(body, protocol, choose_tool_name(body, protocol))
    assert args.startswith(expected_prefix)
    with pytest.raises(json.JSONDecodeError):
        json.loads(args)


def test_mock_text_json_openai_and_anthropic() -> None:
    openai_payload = json.loads(mock_text_json(OPENAI, "drill-1", "gpt-test", "Hello there.", OPENAI_TOOLS_BODY))
    assert openai_payload["id"] == "chatcmpl-drill-1"
    assert openai_payload["object"] == "chat.completion"
    assert openai_payload["model"] == "gpt-test"
    assert openai_payload["choices"][0]["message"] == {"role": "assistant", "content": "Hello there."}
    assert openai_payload["choices"][0]["finish_reason"] == "stop"
    assert openai_payload["usage"]["total_tokens"] == (
        openai_payload["usage"]["prompt_tokens"] + openai_payload["usage"]["completion_tokens"]
    )
    # Deterministic bytes.
    assert mock_text_json(OPENAI, "drill-1", "gpt-test", "Hello there.", OPENAI_TOOLS_BODY) == mock_text_json(
        OPENAI, "drill-1", "gpt-test", "Hello there.", OPENAI_TOOLS_BODY
    )

    anthropic_payload = json.loads(mock_text_json(ANTHROPIC, "drill-2", "claude-test", "Hi.", ANTHROPIC_TOOLS_BODY))
    assert anthropic_payload["id"] == "msg_drill-2"
    assert anthropic_payload["type"] == "message"
    assert anthropic_payload["content"] == [{"type": "text", "text": "Hi."}]
    assert anthropic_payload["stop_reason"] == "end_turn"
    assert anthropic_payload["usage"]["input_tokens"] > 0


def test_mock_text_frames_openai() -> None:
    frames = mock_text_frames(OPENAI, "drill-3", "gpt-test", "Mock reply from OutageDrill.")
    assert [frame.kind for frame in frames].count("content") == 4
    raw = join_frames(frames).decode("utf-8")
    assert raw.endswith("data: [DONE]\n\n")
    lines = raw.splitlines(keepends=True)
    events = parse_sse(lines)
    deltas = [event["choices"][0]["delta"] for event in events]
    assert deltas[0] == {"role": "assistant", "content": ""}
    text = "".join(delta.get("content", "") for delta in deltas)
    assert text == "Mock reply from OutageDrill."
    assert events[-1]["choices"][0]["finish_reason"] == "stop"
    assert all(event["id"] == "chatcmpl-drill-3" for event in events)


def test_mock_text_frames_anthropic() -> None:
    frames = mock_text_frames(ANTHROPIC, "drill-4", "claude-test", "Mock reply from OutageDrill.")
    raw = join_frames(frames).decode("utf-8")
    assert "event: message_start\n" in raw
    assert "event: content_block_delta\n" in raw
    assert raw.endswith("event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
    assert raw.count("event: content_block_delta") == 4
    assert [frame.kind for frame in frames].count("content") == 4
    assert sum(1 for frame in frames if frame.meaningful) == 4


def test_empty_payloads() -> None:
    openai_payload = json.loads(empty_json(OPENAI, "drill-5", "gpt-test"))
    assert openai_payload["choices"][0]["message"]["content"] == ""
    assert openai_payload["choices"][0]["finish_reason"] == "stop"

    anthropic_payload = json.loads(empty_json(ANTHROPIC, "drill-5", "claude-test"))
    assert anthropic_payload["content"] == [{"type": "text", "text": ""}]

    openai_frames = empty_frames(OPENAI, "drill-5", "gpt-test")
    assert not any(frame.meaningful for frame in openai_frames)
    assert b"data: [DONE]" in join_frames(openai_frames)

    anthropic_frames = empty_frames(ANTHROPIC, "drill-5", "claude-test")
    assert not any(frame.meaningful for frame in anthropic_frames)
    assert b"message_stop" in join_frames(anthropic_frames)


def test_corrupt_tool_frames_openai_truncated_and_midstream() -> None:
    args = make_truncated_args(OPENAI_TOOLS_BODY, OPENAI, "get_weather")
    frames = corrupt_tool_frames(OPENAI, "drill-6", "gpt-test", "get_weather", args, "truncated")
    raw = join_frames(frames).decode("utf-8")
    assert raw.endswith("data: [DONE]\n\n")
    events = parse_sse(raw.splitlines(keepends=True))
    assert events[-1]["choices"][0]["finish_reason"] == "tool_calls"
    chunks = [event["choices"][0]["delta"]["tool_calls"][0] for event in events if event["choices"][0]["delta"].get("tool_calls")]
    assert chunks[0]["function"]["name"] == "get_weather"
    rebuilt = "".join(chunk["function"]["arguments"] for chunk in chunks)
    assert rebuilt == args
    with pytest.raises(json.JSONDecodeError):
        json.loads(rebuilt)

    mid_frames = corrupt_tool_frames(OPENAI, "drill-7", "gpt-test", "get_weather", args, "midstream")
    mid_raw = join_frames(mid_frames).decode("utf-8")
    assert "[DONE]" not in mid_raw
    assert '"finish_reason":"tool_calls"' not in mid_raw
    mid_events = parse_sse(mid_raw.splitlines(keepends=True))
    mid_chunks = [event["choices"][0]["delta"]["tool_calls"][0] for event in mid_events if event["choices"][0]["delta"].get("tool_calls")]
    assert len(mid_chunks) == 1
    assert "".join(c["function"]["arguments"] for c in mid_chunks) == args[: max(1, len(args) // 2)]


def test_corrupt_tool_frames_anthropic_truncated_and_midstream() -> None:
    args = make_truncated_args(ANTHROPIC_TOOLS_BODY, ANTHROPIC, "search_docs")
    frames = corrupt_tool_frames(ANTHROPIC, "drill-8", "claude-test", "search_docs", args, "truncated")
    raw = join_frames(frames).decode("utf-8")
    assert raw.startswith("event: message_start")
    assert raw.endswith('event: message_stop\ndata: {"type":"message_stop"}\n\n')
    deltas = [
        json.loads(line[6:])["delta"]["partial_json"]
        for line in raw.splitlines()
        if line.startswith("data: ") and '"input_json_delta"' in line
    ]
    assert "".join(deltas) == args
    with pytest.raises(json.JSONDecodeError):
        json.loads("".join(deltas))

    mid_frames = corrupt_tool_frames(ANTHROPIC, "drill-8", "claude-test", "search_docs", args, "midstream")
    mid_raw = join_frames(mid_frames).decode("utf-8")
    assert "message_stop" not in mid_raw
    assert "content_block_stop" not in mid_raw
    assert mid_raw.count("input_json_delta") == 1


def test_corrupt_tool_json() -> None:
    args = make_truncated_args(OPENAI_TOOLS_BODY, OPENAI, "get_weather")
    openai_payload = json.loads(corrupt_tool_json(OPENAI, "drill-9", "gpt-test", "get_weather", args, OPENAI_TOOLS_BODY))
    message = openai_payload["choices"][0]["message"]
    assert openai_payload["choices"][0]["finish_reason"] == "tool_calls"
    assert message["tool_calls"][0]["function"] == {"name": "get_weather", "arguments": args}
    assert message["content"] is None

    anthropic_payload = json.loads(corrupt_tool_json(ANTHROPIC, "drill-9", "claude-test", "search_docs", args, ANTHROPIC_TOOLS_BODY))
    block = anthropic_payload["content"][0]
    assert block["type"] == "tool_use"
    assert block["name"] == "search_docs"
    assert block["input"] == args
    assert isinstance(block["input"], str)
    assert anthropic_payload["stop_reason"] == "tool_use"


def test_make_error_shapes() -> None:
    openai_429 = json.loads(make_error(OPENAI, 429, "slow down"))
    assert openai_429["error"]["type"] == "rate_limit_error"
    assert openai_429["error"]["code"] == "rate_limit_exceeded"
    openai_400 = json.loads(make_error(OPENAI, 400, "too long", code="context_length_exceeded"))
    assert openai_400["error"]["code"] == "context_length_exceeded"
    openai_503 = json.loads(make_error(OPENAI, 503, "down"))
    assert openai_503["error"]["type"] == "server_error"
    assert make_error(UNKNOWN, 500, "x") == make_error(OPENAI, 500, "x")

    anthropic_429 = json.loads(make_error(ANTHROPIC, 429, "slow down"))
    assert anthropic_429 == {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}
    assert json.loads(make_error(ANTHROPIC, 400, "bad"))["error"]["type"] == "invalid_request_error"
    assert json.loads(make_error(ANTHROPIC, 529, "busy"))["error"]["type"] == "overloaded_error"
    assert json.loads(make_error(ANTHROPIC, 503, "busy"))["error"]["type"] == "overloaded_error"
    assert json.loads(make_error(ANTHROPIC, 500, "down"))["error"]["type"] == "api_error"


@pytest.mark.parametrize(
    "protocol, event, expected",
    [
        (OPENAI, b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n', False),
        (OPENAI, b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n', True),
        (OPENAI, b'data: {"choices":[{"delta":{"content":""}}]}\n\n', False),
        (OPENAI, b'data: {"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}\n\n', True),
        (OPENAI, b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n', False),
        (OPENAI, b'data: {"choices":[],"usage":{"prompt_tokens":1}}\n\n', False),
        (OPENAI, b"data: [DONE]\n\n", False),
        (ANTHROPIC, b'event: message_start\ndata: {"type":"message_start"}\n\n', False),
        (ANTHROPIC, b'event: content_block_start\ndata: {"type":"content_block_start"}\n\n', False),
        (ANTHROPIC, b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hi"}}\n\n', True),
        (ANTHROPIC, b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":""}}\n\n', False),
        (ANTHROPIC, b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"input_json_delta","partial_json":"{"}}\n\n', True),
        (ANTHROPIC, b'event: message_stop\ndata: {"type":"message_stop"}\n\n', False),
        (UNKNOWN, b"data: anything\n\n", True),
        (UNKNOWN, b"data: [DONE]\n\n", False),
        (UNKNOWN, b": keep-alive\n\n", False),
    ],
)
def test_meaningful_sse_event(protocol: str, event: bytes, expected: bool) -> None:
    assert meaningful_sse_event(protocol, event) is expected


@pytest.mark.parametrize(
    "protocol, event, expected",
    [
        (OPENAI, b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n\n', False),
        (OPENAI, b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n', True),
        (OPENAI, b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n', True),
        (OPENAI, b'data: {"choices":[],"usage":{"total_tokens":3}}\n\n', False),
        (OPENAI, b"data: [DONE]\n\n", True),
        (OPENAI, b": keep-alive\n\n", False),
        (OPENAI, b"data: not-json\n\n", False),
        (OPENAI, b"\xff\xfe", False),
        (ANTHROPIC, b'event: message_start\ndata: {"type":"message_start"}\n\n', False),
        (ANTHROPIC, b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n', False),
        (ANTHROPIC, b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n', True),
        (ANTHROPIC, b'event: message_stop\ndata: {"type":"message_stop"}\n\n', True),
        (ANTHROPIC, b"data: [DONE]\n\n", True),
        (ANTHROPIC, b'data: {"type":"ping"}\n\n', False),
        (UNKNOWN, b"data: [DONE]\n\n", True),
        (UNKNOWN, b'event: response.completed\ndata: {"type":"response.completed"}\n\n', True),
        (UNKNOWN, b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta"}\n\n', False),
        (UNKNOWN, b'event: done\ndata: {"type":"done"}\n\n', True),
        (UNKNOWN, b"data: plain text\n\n", False),
    ],
)
def test_terminal_sse_event(protocol: str, event: bytes, expected: bool) -> None:
    assert terminal_sse_event(protocol, event) is expected


def test_sse_events_from_mock_frames_are_classified() -> None:
    for protocol in (OPENAI, ANTHROPIC):
        frames = mock_text_frames(protocol, "drill-1", "model", "Mock reply from OutageDrill.")
        hits = [terminal_sse_event(protocol, frame.data) for frame in frames]
        assert hits, "mock stream must end with terminal SSE event(s)"
        first = hits.index(True)
        assert all(hits[first:]), "once the completion signal starts, every frame is terminal"
        # Chunks come before the terminal signal, never after it.
        assert any(frame.meaningful for frame in frames[:first])
        for frame in frames[first:]:
            assert frame.kind in {"finish", "done"}
            assert not frame.meaningful


def test_request_meta_is_prompt_free() -> None:
    meta = request_meta(
        {
            "model": "  gpt-test  ",
            "stream": True,
            "messages": [{"role": "user", "content": "TOP SECRET PROMPT"}],
            "tools": OPENAI_TOOLS_BODY["tools"],
        },
        OPENAI,
    )
    assert meta == {
        "model": "gpt-test",
        "stream": True,
        "message_count": 1,
        "tools": ["get_weather", "list_alerts"],
    }
    assert "TOP SECRET" not in json.dumps(meta)
    assert request_meta({}, OPENAI) == {"model": "drill-model", "stream": False, "message_count": 0, "tools": []}
