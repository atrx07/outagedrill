# Plan format (schema version 1)

A **drill plan** is a JSON document with two lists: scripted outage `steps` and wire `checks` to grade the client afterwards. Plans are validated strictly: unknown fields, wrong types, and out-of-range values are rejected by `outagedrill validate` and by `outagedrill run` before any process is started.

Start from one of the bundled plans in [`outagedrill/drills/`](../outagedrill/drills) and adapt it.

## Top-level object

| Field | Type | Default | Rules |
| --- | --- | --- | --- |
| `version` | integer | `1` | Optional. Only `1` is accepted. |
| `name` | string | `"drill"` | Non-empty, at most 120 characters. Shown in reports. |
| `description` | string | `""` | Optional, at most 1000 characters. Shown in reports. |
| `steps` | array of step objects | `[]` | At most 2000 steps. See below. |
| `checks` | array of check objects | `[{"type": "exit_code", "equals": 0}]` | If present, must be a **non-empty** list. A default `exit_code == 0` check is used only when the field is omitted. |
| `mock` | object | `{}` | Configures the built-in mock model. Only `text` (string, non-empty, at most 4000 characters) is allowed; default `"Mock reply from OutageDrill."`. |
| `timeout_seconds` | number | `30` | Overall budget for the child command; must be `> 0.1` and `<= 3600`. `outagedrill run --timeout` overrides it. |

No other top-level fields are allowed.

```json
{
  "version": 1,
  "name": "retry-after-429",
  "description": "The first call is rate limited for 1 second.",
  "timeout_seconds": 20,
  "mock": { "text": "Recovered." },
  "steps": [
    { "fault": "rate_limit", "retry_after": 1 }
  ],
  "checks": [
    { "type": "exit_code", "equals": 0 },
    { "type": "request_count", "min": 2, "max": 3 },
    { "type": "min_gap", "after_request": 1, "seconds": 0.9 }
  ]
}
```

## Steps

Each step describes what the proxy does with **one** incoming `POST`.

- Requests are numbered from `1`. Request *N* consumes step *N*.
- Once every step has been consumed, further requests behave as `pass`.
- `fault` defaults to `"pass"`; an empty object `{}` is therefore a pass-through step, and `{"label": "after recovery"}` is a labelled pass-through step.
- `label` (optional, non-empty, at most 160 characters) overrides the automatic label shown in logs and reports.
- The allowed fields depend on `fault`. Supplying a field that belongs to another fault is an error.
- An explicit `status` must be one of the fault's supported statuses, even when that status is the default.

### Fault reference

| `fault` | Allowed fields | Defaults and constraints |
| --- | --- | --- |
| `pass` | `fault`, `label` | Answers normally (mock model, or forwarded upstream). |
| `rate_limit` | `fault`, `label`, `status`, `retry_after`, `message` | `status` must be `429`. `retry_after`: number `0`–`3600`, default `1` (sent as the `Retry-After` header). `message`: optional string up to 1000 characters. |
| `server_error` | `fault`, `label`, `status`, `retry_after`, `message` | `status` must be one of `500`, `502`, `503`, `504`, `529`; default `503`. `retry_after`: optional number `0`–`3600`, sent as a header when present. `message`: optional. |
| `context_overflow` | `fault`, `label`, `message` | Always HTTP `400`. OpenAI responses carry code `context_length_exceeded`; Anthropic responses carry type `invalid_request_error`. `message`: optional. |
| `timeout` | `fault`, `label`, `seconds`, `status`, `message` | Sleeps `seconds` (number `0`–`120`, default `2`) **before** responding with an error. `status` must be one of `408`, `503`, `504`; default `504`. `message`: optional. |
| `delay` | `fault`, `label`, `seconds` | Sleeps `seconds` (number `0`–`60`, default `1`), then behaves like `pass`. |
| `stream_cut` | `fault`, `label`, `after_chunks` | `after_chunks`: integer `1`–`200`, default `2`. For streaming requests, only the first `after_chunks` *meaningful* SSE events are sent, then the response ends without a finish event and without `[DONE]`/`message_stop`. The completion signal is never forwarded, even if the response has fewer meaningful events than `after_chunks`: the cut simply happens where the ending would begin. For non-streaming requests, the TCP connection is dropped with no response. |
| `corrupt_tool_call` | `fault`, `label`, `mode`, `tool_name` | `mode`: `"truncated"` (default) or `"midstream"`. `tool_name`: optional non-blank string up to 128 characters. |
| `empty_content` | `fault`, `label` | A valid HTTP 200 response whose assistant text is empty. |

`status` values are integers; booleans are not accepted as integers or numbers. `seconds` and `retry_after` accept integers or floats.

### Meaningful SSE events

`stream_cut` counts only events that carry output:

- OpenAI chat completions: a `choices[0].delta` with non-empty string `content`, or a non-empty `tool_calls` array. The initial role-only chunk and chunks with only `finish_reason` or usage do not count.
- Anthropic messages: `content_block_delta` events carrying non-empty `text_delta` text or a non-empty `input_json_delta` partial JSON. `message_start`, `content_block_start`, `content_block_stop`, `message_delta`, `message_stop`, and ping events do not count.
- A final `data: [DONE]` line is never counted.

A cut stream therefore looks like a successful HTTP 200 that simply stops early: the client sees content but no completion signal. A `stream_cut` never leaks a clean ending: if the response has fewer meaningful events than `after_chunks`, everything up to and including the completion signal is withheld instead.

### `corrupt_tool_call` in detail

The fault always emits invalid JSON in the tool call's arguments, built by sampling the tool's declared schema and truncating the serialized object.

- **Tool selection.** If `tool_name` is set, that name is used. Otherwise the proxy prefers the tool named by the request's `tool_choice` (OpenAI `function.name` / Anthropic `name`), then the first declared tool (OpenAI `tools[].function.name` or legacy `functions[].name`; Anthropic `tools[].name`). If the request declares no tools, the synthetic name `lookup` is used.
- **`mode: "truncated"`** (default) returns a normal, completed tool-call response (`finish_reason: "tool_calls"` on OpenAI, `stop_reason: "tool_use"` on Anthropic, streaming or not) whose arguments are the truncated JSON prefix. The call *looks* finished; only validating the arguments reveals the corruption. Some prefixes are deliberately tiny (for example `{` when the schema reveals no usable properties).
- **`mode: "midstream"`** behaves like a broken stream: the streamed response sends a single tool-call delta containing the first half of the corrupted arguments (at least one character) and then stops, with no finishing event and no `[DONE]`/`message_stop`.
- A non-streaming request always receives the full truncated-argument payload, regardless of `mode` (the mode only affects how much of it is sent while streaming).

When a tool call asks for arguments as a JSON string (OpenAI), the malformed text is carried in `function.arguments`; Anthropic `tool_use` blocks carry the malformed text as the string value of `input` rather than a valid object.

### Where faults are executed

| Mode | `pass`, `delay` after sleep | Errors (`rate_limit`, `server_error`, `context_overflow`, `timeout`) and `empty_content`, `corrupt_tool_call`, `stream_cut` |
| --- | --- | --- |
| mock | Built-in mock model answers. | Generated locally. |
| upstream | Forwarded to the configured upstream; the response is relayed back (for `stream_cut`, see below). | Generated locally; the upstream is never contacted. |

For `stream_cut` in upstream mode with a streaming request, the upstream call *is* made and its SSE response is relayed, but relay stops after `after_chunks` meaningful events and the downstream connection is left without a finish signal. For a non-streaming request, `stream_cut` drops the connection without contacting the upstream.

### What consumes a step

A step is consumed only when a request is accepted for handling:

- **Mock mode:** `POST /chat/completions`, `/v1/chat/completions`, `/messages`, and `/v1/messages` with a valid JSON object body. Unknown paths return `404`, unreadable or non-object JSON returns `400`, and neither consumes a step.
- **Upstream mode:** every `POST`, including unknown paths and bodies that are not valid JSON (forwarded raw). If the client disconnects after the request is accepted, the step stays consumed.

Only `POST` is scripted or recorded. `GET` serves the two management endpoints above; any other `GET` path returns `404` in both modes, and methods other than `GET` and `POST` return `501`. None of those reach the upstream or consume a step.

## Checks

All checks are evaluated after the child exits or the timeout kills it. The run passes only if the command was not killed **and** every check passes. Each check accepts an optional `description` (string, up to 200 characters) that replaces the generated sentence in reports. Unknown fields are rejected.

### `exit_code`

Exactly one of `equals` or `in`:

```json
{ "type": "exit_code", "equals": 0 }
{ "type": "exit_code", "in": [0, 2], "description": "clean exit or a handled usage error" }
```

- `equals`: an integer.
- `in`: a non-empty list of integers.
- A command killed by the timeout has no exit code and fails this check.

### `request_count`

At least one of `min` or `max`:

```json
{ "type": "request_count", "min": 2, "max": 3 }
```

- Both bounds are integers `>= 0`; `min` must not exceed `max`.
- Counts every request recorded by the proxy during the run.

### `min_gap`

Both `after_request` and `seconds` are required:

```json
{ "type": "min_gap", "after_request": 1, "seconds": 0.9, "description": "the client honours Retry-After" }
```

- `after_request`: integer `>= 1`.
- `seconds`: number `> 0` and `<= 3600`.
- The gap is `started_at(request after_request + 1) − finished_at(request after_request)`, measured on the proxy's monotonic clock: from the moment the previous response finished being sent to the moment the next request arrived.
- The check fails if request `after_request + 1` was never made, and also if the observed gap is negative (for example, overlapping/concurrent requests). The detail line always shows the observed gap.

### `max_duration`

`seconds` is required:

```json
{ "type": "max_duration", "seconds": 10 }
```

- `seconds`: number `> 0` and `<= 3600`.
- The run must finish (command exit, not timeout kill) within `seconds`, measured around process execution.

### `request_model`

`at` is required, plus exactly one of `equals` or `in`:

```json
{ "type": "request_model", "at": 1, "equals": "primary-model" }
{ "type": "request_model", "at": 2, "in": ["fallback-model", "backup-model"] }
```

- `at`: integer `>= 1`, the 1-based request number.
- `equals`: non-empty string up to 200 characters.
- `in`: non-empty list of non-empty strings.
- The value compared is the request's JSON `model` field (whitespace-trimmed). If the request omitted it or it was blank, the recorded model is `"drill-model"`. A request in upstream mode with an unknown path and a body that could not be parsed as JSON records `"unknown"`.
- The check fails if request `at` was never made.

## Upstream URLs

When `--upstream URL` is used with `run` or `start`, the URL must:

- start with `http://` or `https://` and include a host;
- use a valid port if one is given (default `80` for HTTP, `443` for HTTPS);
- not contain a username or password (clients send their own authorization headers);
- not contain a query string or fragment.

The incoming request path is appended to the base path:

| Upstream base | Incoming path | Forwarded path |
| --- | --- | --- |
| `https://api.openai.com/v1` | `/v1/chat/completions` | `/v1/chat/completions` |
| `https://api.openai.com/v1` | `/chat/completions` | `/v1/chat/completions` |
| `https://api.anthropic.com` | `/v1/messages` | `/v1/messages` |
| `https://gateway.example.com/openai/v1` | `/v1/chat/completions` | `/openai/v1/chat/completions` |
| `http://127.0.0.1:11434` | `/v1/chat/completions` | `/v1/chat/completions` |

A duplicate `/v1` is stripped only when the base path ends in `/v1` and the incoming path is `/v1` or starts with `/v1/`. Any query string on the incoming request is preserved.

## Complete example

A two-request drill: the primary model is overloaded, so the client must back off briefly and retry on its fallback model; the second response is cut mid-stream, so it must detect that and make one more, successful call.

```json
{
  "version": 1,
  "name": "overloaded-then-cut",
  "description": "Fail over after a 529, then recover from a cut stream.",
  "timeout_seconds": 20,
  "steps": [
    {
      "fault": "server_error",
      "status": 529,
      "retry_after": 0.5,
      "message": "Overloaded, try your fallback."
    },
    {
      "fault": "stream_cut",
      "after_chunks": 1
    }
  ],
  "checks": [
    { "type": "exit_code", "equals": 0, "description": "the client finishes successfully" },
    { "type": "request_count", "min": 3, "max": 4, "description": "bounded retries" },
    { "type": "request_model", "at": 1, "equals": "primary-model" },
    { "type": "request_model", "at": 2, "in": ["fallback-model", "backup-model"] },
    { "type": "min_gap", "after_request": 1, "seconds": 0.45, "description": "honours the 529 Retry-After" },
    { "type": "max_duration", "seconds": 15 }
  ]
}
```

Validate with `outagedrill validate plan.json` and run with `outagedrill run plan.json -- <command>`.
