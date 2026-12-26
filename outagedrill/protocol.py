"""Wire protocols: request inspection, mock responses, SSE framing, and errors.

OutageDrill speaks two mock protocols directly:

* ``openai``    - Chat Completions (``POST .../chat/completions``)
* ``anthropic`` - Messages (``POST .../messages``)

Everything else can still be forwarded to a real upstream and cut mid-stream,
but the built-in mock model only knows these two shapes.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

OPENAI = "openai"
ANTHROPIC = "anthropic"
UNKNOWN = "unknown"

# Fixed timestamp keeps mock responses byte-for-byte deterministic.
_FIXED_CREATED = 1735689600


@dataclass(frozen=True)
class Frame:
    """One SSE frame with a semantic kind used for stream-cut accounting."""

    kind: str
    data: bytes

    @property
    def meaningful(self) -> bool:
        return self.kind in {"content", "tool"}


def detect_protocol(path: str) -> str:
    clean = path.split("?", 1)[0].rstrip("/")
    if clean.endswith("/chat/completions"):
        return OPENAI
    if clean.endswith("/messages"):
        return ANTHROPIC
    return UNKNOWN


def split_text(text: str) -> list[str]:
    """Split mock text into natural streaming chunks (whitespace kept)."""

    parts = [match.group(0) for match in re.finditer(r"\S+\s*|\s+", text)]
    return [part for part in parts if part]


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _sse_data(value: Any) -> bytes:
    return b"data: " + json_bytes(value) + b"\n\n"


def _sse_event(name: str, value: Any) -> bytes:
    return b"event: " + name.encode("ascii") + b"\ndata: " + json_bytes(value) + b"\n\n"


def join_frames(frames: Iterable[Frame]) -> bytes:
    return b"".join(frame.data for frame in frames)


# ---------------------------------------------------------------------------
# Request inspection
# ---------------------------------------------------------------------------


def extract_tool_names(body: Mapping[str, Any], protocol: str) -> list[str]:
    """Return tool names declared in a request, tolerating partial shapes."""

    names: list[str] = []
    raw_tools = body.get("tools")
    candidates: list[Any] = list(raw_tools) if isinstance(raw_tools, list) else []
    raw_functions = body.get("functions")
    if isinstance(raw_functions, list):
        candidates.extend(raw_functions)

    for item in candidates:
        if not isinstance(item, dict):
            continue
        name: Any = None
        if protocol == ANTHROPIC:
            name = item.get("name")
        else:
            function = item.get("function")
            if isinstance(function, dict):
                name = function.get("name")
            if name is None:
                name = item.get("name")
        if isinstance(name, str) and name.strip() and name not in names:
            names.append(name.strip())
    return names


def _find_tool_schema(body: Mapping[str, Any], protocol: str, tool_name: str) -> dict[str, Any]:
    candidates: list[Any] = []
    for key in ("tools", "functions"):
        raw = body.get(key)
        if isinstance(raw, list):
            candidates.extend(raw)

    fallback: dict[str, Any] | None = None
    for item in candidates:
        if not isinstance(item, dict):
            continue
        if protocol == ANTHROPIC:
            name = item.get("name")
            schema = item.get("input_schema")
        else:
            function = item.get("function") if isinstance(item.get("function"), dict) else item
            name = function.get("name")
            schema = function.get("parameters")
        if not isinstance(schema, dict):
            continue
        if fallback is None:
            fallback = schema
        if name == tool_name:
            return schema
    return fallback or {}


def choose_tool_name(body: Mapping[str, Any], protocol: str, override: str | None = None) -> str:
    if override:
        return override
    tool_choice = body.get("tool_choice")
    if isinstance(tool_choice, dict):
        if protocol == ANTHROPIC:
            name = tool_choice.get("name")
        else:
            function = tool_choice.get("function") if isinstance(tool_choice.get("function"), dict) else {}
            name = tool_choice.get("name") or function.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    names = extract_tool_names(body, protocol)
    return names[0] if names else "lookup"


def request_meta(body: Mapping[str, Any], protocol: str) -> dict[str, Any]:
    """Prompt-free metadata recorded in reports."""

    raw_model = body.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else "drill-model"
    messages = body.get("messages")
    count = len(messages) if isinstance(messages, list) else 0
    return {
        "model": model,
        "stream": bool(body.get("stream")),
        "message_count": count,
        "tools": extract_tool_names(body, protocol),
    }


def _sample_value(schema: Any, depth: int = 0) -> Any:
    if not isinstance(schema, dict) or depth > 4:
        return "example"
    if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
        return schema["enum"][0]
    if "default" in schema:
        return schema["default"]
    for key in ("oneOf", "anyOf", "allOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            return _sample_value(options[0], depth + 1)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((item for item in kind if item != "null"), kind[0] if kind else "string")
    if kind == "integer":
        return 1
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return _sample_object(schema, depth + 1)
    return "example"


def _sample_object(schema: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return {}
    required = schema.get("required")
    keys = [key for key in required if key in properties] if isinstance(required, list) else []
    if not keys:
        keys = list(properties.keys())[:2]
    return {key: _sample_value(properties.get(key), depth + 1) for key in keys}


def make_truncated_args(body: Mapping[str, Any], protocol: str, tool_name: str) -> str:
    """Build JSON arguments for a tool, then cut the string mid-value.

    The result is guaranteed to be invalid JSON while still looking plausible.
    """

    schema = _find_tool_schema(body, protocol, tool_name)
    sample = _sample_object(schema)
    full = json.dumps(sample, ensure_ascii=False, separators=(",", ":"))

    cut = max(1, int(len(full) * 0.6))
    candidate = full[:cut]
    while candidate:
        try:
            json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            return candidate
        candidate = candidate[:-1]
    return "{"


# ---------------------------------------------------------------------------
# Error envelopes
# ---------------------------------------------------------------------------


def make_error(protocol: str, status: int, message: str, *, code: str | None = None) -> bytes:
    """Create a provider-shaped error body."""

    if protocol == ANTHROPIC:
        if status == 429:
            err_type = "rate_limit_error"
        elif status == 400:
            err_type = "invalid_request_error"
        elif status in {529, 503}:
            err_type = "overloaded_error"
        elif status >= 500:
            err_type = "api_error"
        else:
            err_type = "invalid_request_error"
        return json_bytes({"type": "error", "error": {"type": err_type, "message": message}})

    if status == 429:
        err_type, default_code = "rate_limit_error", "rate_limit_exceeded"
    elif status == 400:
        err_type, default_code = "invalid_request_error", "invalid_request"
    elif status == 504:
        err_type, default_code = "server_error", "timeout"
    elif status == 529:
        err_type, default_code = "server_error", "overloaded"
    elif status >= 500:
        err_type, default_code = "server_error", "server_error"
    else:
        err_type, default_code = "invalid_request_error", "invalid_request"
    return json_bytes(
        {
            "error": {
                "message": message,
                "type": err_type,
                "param": None,
                "code": code or default_code,
            }
        }
    )


# ---------------------------------------------------------------------------
# OpenAI Chat Completions shapes
# ---------------------------------------------------------------------------


def _openai_id(request_id: str) -> str:
    return request_id if request_id.startswith("chatcmpl-") else f"chatcmpl-{request_id}"


def _openai_chunk(
    request_id: str,
    model: str,
    delta: dict[str, Any],
    *,
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    choices: list[dict[str, Any]] = []
    if usage is None or delta or finish_reason is not None:
        choices = [{"index": 0, "delta": delta, "finish_reason": finish_reason}]
    chunk: dict[str, Any] = {
        "id": _openai_id(request_id),
        "object": "chat.completion.chunk",
        "created": _FIXED_CREATED,
        "model": model,
        "choices": choices,
    }
    if usage is not None:
        chunk["usage"] = usage
    return chunk


def _openai_usage(body: Mapping[str, Any], text: str) -> dict[str, int]:
    prompt = estimate_tokens(json.dumps(body, ensure_ascii=False, separators=(",", ":")))
    completion = estimate_tokens(text)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def mock_text_json(protocol: str, request_id: str, model: str, text: str, body: Mapping[str, Any]) -> bytes:
    usage = _openai_usage(body, text)
    if protocol == ANTHROPIC:
        return json_bytes(
            {
                "id": request_id if request_id.startswith("msg_") else f"msg_{request_id}",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": usage["prompt_tokens"], "output_tokens": usage["completion_tokens"]},
            }
        )
    return json_bytes(
        {
            "id": _openai_id(request_id),
            "object": "chat.completion",
            "created": _FIXED_CREATED,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }
    )


def mock_text_frames(protocol: str, request_id: str, model: str, text: str) -> list[Frame]:
    parts = split_text(text)
    if protocol == ANTHROPIC:
        msg_id = request_id if request_id.startswith("msg_") else f"msg_{request_id}"
        frames = [
            Frame(
                "meta",
                _sse_event(
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": msg_id,
                            "type": "message",
                            "role": "assistant",
                            "model": model,
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": estimate_tokens(text), "output_tokens": 0},
                        },
                    },
                ),
            ),
            Frame(
                "meta",
                _sse_event(
                    "content_block_start",
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                ),
            ),
        ]
        for part in parts:
            frames.append(
                Frame(
                    "content",
                    _sse_event(
                        "content_block_delta",
                        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": part}},
                    ),
                )
            )
        frames.extend(
            [
                Frame("finish", _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})),
                Frame(
                    "finish",
                    _sse_event(
                        "message_delta",
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                            "usage": {"output_tokens": estimate_tokens(text)},
                        },
                    ),
                ),
                Frame("done", _sse_event("message_stop", {"type": "message_stop"})),
            ]
        )
        return frames

    frames = [Frame("role", _sse_data(_openai_chunk(request_id, model, {"role": "assistant", "content": ""})))]
    for part in parts:
        frames.append(Frame("content", _sse_data(_openai_chunk(request_id, model, {"content": part}))))
    frames.append(Frame("finish", _sse_data(_openai_chunk(request_id, model, {}, finish_reason="stop"))))
    frames.append(Frame("done", b"data: [DONE]\n\n"))
    return frames


def empty_json(protocol: str, request_id: str, model: str) -> bytes:
    return mock_text_json(protocol, request_id, model, "", {})


def empty_frames(protocol: str, request_id: str, model: str) -> list[Frame]:
    if protocol == ANTHROPIC:
        # Keep the structural events but emit no text deltas.
        frames = mock_text_frames(protocol, request_id, model, "")
        return frames
    frames = [Frame("role", _sse_data(_openai_chunk(request_id, model, {"role": "assistant", "content": ""})))]
    frames.append(Frame("finish", _sse_data(_openai_chunk(request_id, model, {}, finish_reason="stop"))))
    frames.append(Frame("done", b"data: [DONE]\n\n"))
    return frames


def _split_two(text: str) -> list[str]:
    if len(text) <= 1:
        return [text]
    middle = max(1, len(text) // 2)
    return [text[:middle], text[middle:]]


def corrupt_tool_frames(
    protocol: str,
    request_id: str,
    model: str,
    tool_name: str,
    args: str,
    mode: str,
) -> list[Frame]:
    parts = _split_two(args)
    if protocol == ANTHROPIC:
        msg_id = request_id if request_id.startswith("msg_") else f"msg_{request_id}"
        frames = [
            Frame(
                "meta",
                _sse_event(
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": msg_id,
                            "type": "message",
                            "role": "assistant",
                            "model": model,
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 0, "output_tokens": 0},
                        },
                    },
                ),
            ),
            Frame(
                "meta",
                _sse_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {
                            "type": "tool_use",
                            "id": f"toolu_{request_id}",
                            "name": tool_name,
                            "input": {},
                        },
                    },
                ),
            ),
        ]
        if mode == "midstream":
            parts = parts[:1]
        for part in parts:
            frames.append(
                Frame(
                    "tool",
                    _sse_event(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "input_json_delta", "partial_json": part},
                        },
                    ),
                )
            )
        if mode == "truncated":
            frames.extend(
                [
                    Frame("finish", _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})),
                    Frame(
                        "finish",
                        _sse_event(
                            "message_delta",
                            {
                                "type": "message_delta",
                                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                                "usage": {"output_tokens": estimate_tokens(args)},
                            },
                        ),
                    ),
                    Frame("done", _sse_event("message_stop", {"type": "message_stop"})),
                ]
            )
        return frames

    call_id = f"call_{request_id.replace('-', '_')}"
    frames = [Frame("role", _sse_data(_openai_chunk(request_id, model, {"role": "assistant", "content": ""})))]
    first: dict[str, Any] = {
        "index": 0,
        "id": call_id,
        "type": "function",
        "function": {"name": tool_name, "arguments": parts[0]},
    }
    frames.append(Frame("tool", _sse_data(_openai_chunk(request_id, model, {"tool_calls": [first]}))))
    if mode == "truncated":
        if len(parts) > 1:
            second = {"index": 0, "function": {"arguments": parts[1]}}
            frames.append(Frame("tool", _sse_data(_openai_chunk(request_id, model, {"tool_calls": [second]}))))
        frames.append(Frame("finish", _sse_data(_openai_chunk(request_id, model, {}, finish_reason="tool_calls"))))
        frames.append(Frame("done", b"data: [DONE]\n\n"))
    return frames


def corrupt_tool_json(
    protocol: str,
    request_id: str,
    model: str,
    tool_name: str,
    args: str,
    body: Mapping[str, Any],
) -> bytes:
    usage = _openai_usage(body, args)
    if protocol == ANTHROPIC:
        msg_id = request_id if request_id.startswith("msg_") else f"msg_{request_id}"
        return json_bytes(
            {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [
                    {
                        "type": "tool_use",
                        "id": f"toolu_{request_id}",
                        "name": tool_name,
                        # Deliberately wrong type: the wire format expects an object.
                        "input": args,
                    }
                ],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {"input_tokens": usage["prompt_tokens"], "output_tokens": usage["completion_tokens"]},
            }
        )
    return json_bytes(
        {
            "id": _openai_id(request_id),
            "object": "chat.completion",
            "created": _FIXED_CREATED,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"call_{request_id.replace('-', '_')}",
                                "type": "function",
                                "function": {"name": tool_name, "arguments": args},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": usage,
        }
    )


# ---------------------------------------------------------------------------
# Upstream SSE inspection
# ---------------------------------------------------------------------------


def _sse_parts(event_bytes: bytes) -> tuple[str, str | None]:
    """Split an SSE event into its ``event:`` name and joined ``data:`` payload."""

    text = event_bytes.decode("utf-8", errors="replace")
    event_name = ""
    data_lines: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if not data_lines:
        return event_name, None
    return event_name, "\n".join(data_lines).strip()


def meaningful_sse_event(protocol: str, event_bytes: bytes) -> bool:
    """Return True when an upstream SSE event carries user-visible output."""

    event_name, payload = _sse_parts(event_bytes)
    if not payload or payload == "[DONE]":
        return False
    try:
        obj = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return protocol == UNKNOWN
    if not isinstance(obj, dict):
        return protocol == UNKNOWN

    if protocol == ANTHROPIC:
        kind = obj.get("type") or event_name
        if kind == "content_block_delta":
            delta = obj.get("delta")
            if isinstance(delta, dict):
                return any(bool(delta.get(key)) for key in ("text", "partial_json", "thinking"))
        return False

    if protocol == OPENAI:
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            return False
        choice = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return False
        for key in ("content", "tool_calls", "function_call", "reasoning_content", "reasoning"):
            value = delta.get(key)
            if value:
                # An empty string role-frame is not meaningful, a non-empty string is.
                if isinstance(value, str):
                    return bool(value)
                return True
        return False

    # Unknown protocol: any concrete data event counts.
    return True


def terminal_sse_event(protocol: str, event_bytes: bytes) -> bool:
    """Return True for an SSE event that carries the stream's completion signal.

    These are the events a ``stream_cut`` must withhold so the client never sees
    a finished stream: OpenAI ``finish_reason`` chunks and ``data: [DONE]``,
    Anthropic ``message_delta`` (which carries ``stop_reason``) and
    ``message_stop``. A ``content_block_stop`` only closes one block and is not
    treated as terminal on its own.
    """

    event_name, payload = _sse_parts(event_bytes)
    if not payload:
        return False
    if payload == "[DONE]":
        return True
    try:
        obj = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return False
    if not isinstance(obj, dict):
        return False

    if protocol == ANTHROPIC:
        kind = obj.get("type") or event_name
        return kind in {"message_delta", "message_stop"}

    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict) and choice.get("finish_reason"):
                return True
    if protocol == UNKNOWN:
        kind = obj.get("type") or event_name
        if not isinstance(kind, str):
            return False
        return kind in {"done", "completed", "failed"} or kind.endswith((".completed", ".done", ".failed"))
    return False


def frame_has_content(frame: Frame) -> bool:  # pragma: no cover - convenience helper
    return frame.meaningful


__all__ = [
    "ANTHROPIC",
    "Frame",
    "OPENAI",
    "UNKNOWN",
    "choose_tool_name",
    "corrupt_tool_frames",
    "corrupt_tool_json",
    "detect_protocol",
    "empty_frames",
    "empty_json",
    "estimate_tokens",
    "extract_tool_names",
    "join_frames",
    "json_bytes",
    "make_error",
    "make_truncated_args",
    "meaningful_sse_event",
    "mock_text_frames",
    "mock_text_json",
    "request_meta",
    "terminal_sse_event",
]
