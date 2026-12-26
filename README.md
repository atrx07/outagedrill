# OutageDrill

**Deterministic outage drills for LLM apps.** A tiny local proxy injects 429s, 5xxs, cut streams, and malformed tool calls on the wire — then grades whether your client actually recovered.

[![CI](https://github.com/atrx07/outagedrill/actions/workflows/ci.yml/badge.svg)](https://github.com/atrx07/outagedrill/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Zero dependencies](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Your agent passes its tests in a world where every API call returns `200 OK` on the first try. Production is not that world. OutageDrill lets you replay the bad days — deterministically, locally, without API keys or network access — and measure the difference between an agent that *looks* resilient and one that actually is.

```console
$ outagedrill demo
OutageDrill demo — 4 drills × 2 agents, no API key, no network

  [1/4] rate-limit-429
        The first call is rate limited with Retry-After: 1. A resilient client waits and retries instead of surfacing the 429.
        naive-agent     FAIL  exit 1 · 1 request · 0.14s · HTTP 429
          FAIL  the agent completes successfully: observed exit code 1 (expected 0)
          FAIL  the 429 is retried, without a retry storm: observed 1 request(s) (expected 2..3)
          FAIL  the client honours Retry-After: 1: no request after request 1 (observed 1 request(s))
        hardened-agent  PASS  exit 0 · 2 requests · 1.16s · HTTP 429 → 200

  [2/4] stream-cut
        The first streaming response stops after two content chunks without [DONE]. A resilient client notices the incomplete stream and retries.
        naive-agent     FAIL  exit 0 · 1 request · 0.13s · HTTP 200
          FAIL  the incomplete stream is retried: observed 1 request(s) (expected 2..3)
        hardened-agent  PASS  exit 0 · 2 requests · 0.26s · HTTP 200 → 200

  [3/4] corrupt-tool-call
        The first response is a finished tool call whose arguments are truncated, invalid JSON. A resilient client validates tool arguments before executing them and asks again.
        naive-agent     FAIL  exit 1 · 1 request · 0.13s · HTTP 200
          FAIL  the agent completes successfully: observed exit code 1 (expected 0)
          FAIL  the malformed tool call is retried: observed 1 request(s) (expected 2..3)
        hardened-agent  PASS  exit 0 · 2 requests · 0.25s · HTTP 200 → 200

  [4/4] failover-503
        The primary model is unavailable with HTTP 503. A resilient client switches to its fallback model instead of failing.
        naive-agent     FAIL  exit 1 · 1 request · 0.13s · HTTP 503
          FAIL  the agent completes successfully: observed exit code 1 (expected 0)
          FAIL  a second request is made: observed 1 request(s) (expected 2..3)
          FAIL  the client fails over to fallback-model: request 2 was not made (observed 1 request(s))
        hardened-agent  PASS  exit 0 · 2 requests · 0.25s · HTTP 503 → 200

Result: naive-agent passed 0/4 · hardened-agent passed 4/4 — drills found the gaps and the fixes
```

The same demo rendered as a polished, self-contained page: [`docs/demo-report.html`](docs/demo-report.html) — or [view it live](https://atrx07.github.io/outagedrill/) (raw data in [`docs/demo-report.json`](docs/demo-report.json)).

> Timings above come from one real run; they vary by a few milliseconds between machines.

---

## Why another chaos tool?

Chaos engineering tools inject infrastructure failures. LLM clients have a *different* failure surface: a `200 OK` stream that silently stops before `[DONE]`, a tool call whose JSON arguments are cut off, a rate limit that only works if the client respects `Retry-After`, a fallback that was never wired up. Those bugs live in the client's handling of the wire protocol.

OutageDrill focuses narrowly on that layer:

- **Wire-level, not vibes-level.** It looks at what your process actually sent over HTTP: status codes, request count, the gap between a response finishing and the next request starting, and which `model` was requested. Your agent can exit 0 while still being wrong — the `stream-cut` naive agent does exactly that.
- **Deterministic and offline by default.** A scripted plan is consumed one step per request. The built-in mock model answers with realistic OpenAI and Anthropic payloads, so every run is reproducible without keys, quotas, flaky networks, or token spend.
- **Works with your real client.** Point `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` at the proxy and run your command unchanged. No SDK lock-in, no monkeypatching, no code changes.
- **Zero dependencies.** Pure Python standard library. A single `pip install` (or a `git clone`) is the whole setup.

## Quickstart

OutageDrill requires Python 3.10+ and is not on PyPI yet.

```console
git clone https://github.com/atrx07/outagedrill.git
cd outagedrill
python -m pip install -e ".[dev]"
outagedrill demo
```

Or install straight from GitHub without cloning:

```console
pipx install "git+https://github.com/atrx07/outagedrill.git"
outagedrill demo
```

`outagedrill demo` runs four built-in outages against two tiny teaching agents (a happy-path `naive` one and a validating, retrying, failing-over `hardened` one) using only the built-in mock model. It expects `naive` to fail every drill and `hardened` to pass every drill, so a successful demo is itself a smoke test of your installation.

The demo works offline. Everything is loopback HTTP.

## Drill your own agent

### 1. Write a plan

A plan is a JSON file with scripted steps and the wire checks your client must pass. Save this as `retry-plan.json`:

```json
{
  "version": 1,
  "name": "retry-after-429",
  "description": "The first call is rate limited for 1 second.",
  "steps": [
    { "fault": "rate_limit", "retry_after": 1 }
  ],
  "checks": [
    { "type": "exit_code", "equals": 0 },
    { "type": "request_count", "min": 2, "max": 3 },
    { "type": "min_gap", "after_request": 1, "seconds": 0.9 }
  ],
  "timeout_seconds": 30
}
```

Validate it before running anything:

```console
$ outagedrill validate retry-plan.json
OK  retry-plan.json  [retry-after-429]  1 step(s) (rate_limit), 3 check(s), timeout 30s
```

### 2. Run your command through it

```console
outagedrill run retry-plan.json -- python my_agent.py
```

Everything after `--` is your command. OutageDrill starts a temporary proxy on an ephemeral loopback port, runs your command with these environment variables injected, and evaluates the plan's checks when it exits:

| Variable | Value |
| --- | --- |
| `OPENAI_BASE_URL` | `http://127.0.0.1:<port>/v1` |
| `ANTHROPIC_BASE_URL` | `http://127.0.0.1:<port>` |
| `OUTAGEDRILL_URL` | `http://127.0.0.1:<port>` |
| `OUTAGEDRILL_PLAN` | plan name (for your own logging) |
| `OUTAGEDRILL_MODE` | `mock` or `upstream` |

`OPENAI_API_KEY` and `ANTHROPIC_API_KEY` are set to a dummy value only if not already present. In mock mode the dummy value is all you need.

The hardened demo agent is a ready-made client for the built-in rate-limit plan:

```console
$ OUTAGEDRILL_DEMO_MODE=rate-limit-429 outagedrill run outagedrill/drills/rate-limit-429.json -- python -m outagedrill.demo_agent hardened
agent: rate limited; backing off for Retry-After
agent: Mock reply from OutageDrill.

PASS  rate-limit-429  mode=mock · duration=1.12s · requests=2 · exit=0
  The first call is rate limited with Retry-After: 1. A resilient client waits and retries instead of surfacing the 429.

  requests
  #  time   status  fault       model        path
  1  0.12s  429     rate_limit  drill-model  /v1/chat/completions
  2  1.12s  200     pass        drill-model  /v1/chat/completions

  checks
  PASS  the agent completes successfully: observed exit code 0 (expected 0)
  PASS  the 429 is retried, without a retry storm: observed 2 request(s) (expected 2..3)
  PASS  the client honours Retry-After: 1: observed 1.00s between requests 1 and 2 (expected >= 0.9s)
```

On Windows PowerShell, set the variable first: `$env:OUTAGEDRILL_DEMO_MODE="rate-limit-429"; ...`.

### 3. Save evidence

```console
outagedrill run retry-plan.json --json report.json --html report.html -- python my_agent.py
```

`--json` writes the full machine-readable result. `--html` writes a single-file report with no scripts and no external assets, ready to attach to a PR or an incident review.

### Exit codes (`run` and `demo`)

| Code | Meaning |
| --- | --- |
| `0` | Every wire check passed. |
| `1` | The command ran, but at least one check failed (or the demo's naive/hardened contrast was not confirmed). |
| `2` | Usage or harness error: bad plan, bad flags, command not found, invalid working directory, unreachable upstream configuration, … |

For `run`, the child's own exit code is reported but does not decide the outcome by itself — only the checks do. A command that exits 0 without making the required requests still fails. To make the exit code matter, include an `exit_code` check (it is the default when `checks` is omitted).

## Built-in demos and drills

The four bundled plans live in [`outagedrill/drills/`](outagedrill/drills) and are plain, readable JSON you can copy and adapt:

| Drill | Injected fault | What the hardened agent must do | Example checks |
| --- | --- | --- | --- |
| [`rate-limit-429.json`](outagedrill/drills/rate-limit-429.json) | `rate_limit` with `Retry-After: 1` | Sleep for `Retry-After`, then retry — without a retry storm. | exit 0, 2–3 requests, ≥ 0.9 s gap after request 1 |
| [`stream-cut.json`](outagedrill/drills/stream-cut.json) | `stream_cut` after 2 content chunks | Detect the missing `[DONE]` / finish event and retry. | exit 0, 2–3 requests |
| [`corrupt-tool-call.json`](outagedrill/drills/corrupt-tool-call.json) | `corrupt_tool_call` (truncated arguments) | Treat tool arguments as untrusted input, reject invalid JSON, ask again. | exit 0, 2–3 requests |
| [`failover-503.json`](outagedrill/drills/failover-503.json) | `server_error` 503 on the primary | Switch to `fallback-model` instead of giving up. | exit 0, 2–3 requests, request 2 uses `fallback-model` |

`outagedrill/demo_agent.py` is the teaching fixture behind `outagedrill demo`. It is deliberately small and stdlib-only so the demo has no dependencies. **It is not a production client or a reference architecture** — it exists to make the wire checks legible. Drill your own command instead.

## Fault catalog

Each incoming `POST` consumes the next step in the plan, in order. Once the steps are exhausted, every further request gets a normal response. Every step accepts an optional `label` (shown in reports and logs).

| `fault` | Default | What the client receives | Options |
| --- | --- | --- | --- |
| `pass` | — | A normal mock completion, or forwarding to the upstream. | none |
| `rate_limit` | 429 | HTTP 429 in the provider's error envelope with a `Retry-After` header. | `status` (must be 429), `retry_after` (seconds, default `1`, `0`–`3600`), `message` |
| `server_error` | 503 | HTTP error in the provider's envelope. | `status` ∈ {500, 502, 503, 504, 529}, `retry_after` (optional header), `message` |
| `context_overflow` | 400 | HTTP 400 with code `context_length_exceeded` (OpenAI) / `invalid_request_error` (Anthropic). | `message` |
| `timeout` | 504 | Waits `seconds`, then returns an HTTP error — the shape of a slow failure. | `seconds` (default `2`, `0`–`120`), `status` ∈ {408, 503, 504}, `message` |
| `delay` | 200 | Waits `seconds`, then behaves like `pass`. | `seconds` (default `1`, `0`–`60`) |
| `stream_cut` | 200 | **Streaming:** sends only the first `after_chunks` meaningful SSE events (text/tool-call deltas), then ends the response with no finish event and no `[DONE]` / `message_stop`. **Non-streaming:** drops the TCP connection with no response. | `after_chunks` (default `2`, `1`–`200`) |
| `corrupt_tool_call` | 200 | A "successful" tool-call response whose `arguments` are truncated, invalid JSON. `truncated` returns a finished call with bad arguments; `midstream` sends one partial tool-call delta and stops. | `mode` ∈ {`truncated`, `midstream`}, `tool_name` (defaults to the tool named by `tool_choice`, else the first declared tool, else `lookup`) |
| `empty_content` | 200 | A well-formed response with empty assistant text (streams finish cleanly, with no content deltas). | none |

Notes:

- **Provider-shaped errors.** OpenAI requests get `{"error": {"message", "type", "param", "code"}}`; Anthropic requests get `{"type": "error", "error": {"type", "message"}}`. The two protocols are detected from the request path (`/chat/completions` vs `/messages`).
- **What counts as a "meaningful" SSE event.** Only events that carry actual output: a non-empty content delta or a tool-call delta. Role announcements, `message_start`, and pings are relayed without counting toward `after_chunks`; completion events are never relayed on a cut stream.
- **`stream_cut` never hangs and never finishes cleanly.** For streaming, the proxy closes the response after the cut, and never forwards the completion signal (`finish_reason`, `message_delta`/`message_stop`, or `[DONE]`) — even when the response has fewer meaningful chunks than `after_chunks`, the cut lands where the ending would begin. For non-streaming it closes the socket immediately (the record's status is `"dropped"`).
- **`corrupt_tool_call` always produces invalid JSON**, even when the request declared no tools — in that case it invents a `lookup` tool call so the fault still has something to corrupt.
- **Unknown fields are rejected.** Typos fail validation loudly instead of being silently ignored. See [`docs/PLAN_FORMAT.md`](docs/PLAN_FORMAT.md) for the complete schema.

## Checks

Checks run after the command exits (or is killed by the timeout). All checks must pass for the run to pass.

| `type` | Fields | Passes when |
| --- | --- | --- |
| `exit_code` | `equals` **or** `in` | The child's exit code matches. A timed-out command has no exit code and fails. |
| `request_count` | `min` and/or `max` | The number of requests that reached the proxy is inside the bounds. |
| `min_gap` | `after_request`, `seconds` | Request `after_request + 1` did not start until at least `seconds` after request `after_request` finished its response. Fails if the later request never happened. |
| `max_duration` | `seconds` | The whole run finished within `seconds`. A command killed by the timeout always fails. |
| `request_model` | `at`, plus `equals` **or** `in` | The `at`-th request's JSON `model` field matches. Fails if that request never happened. |

Every check also accepts an optional `description` used in reports. If `checks` is omitted, the plan defaults to a single `exit_code == 0` check; an explicit empty list is invalid.

`min_gap` is measured from the end of the previous response to the start of the next request — so waiting `Retry-After` is distinguished from merely firing another request quickly. Requests are numbered from 1.

## Interactive mode: `outagedrill start`

Sometimes you want to poke at the proxy by hand, or leave it running while you point an SDK or a REPL at it:

```console
# Built-in mock model, no faults
outagedrill start

# Scripted faults from a plan, mock model answers pass-through steps
outagedrill start outagedrill/drills/stream-cut.json --port 8787

# Scripted faults around a real provider
outagedrill start plan.json --upstream https://api.openai.com/v1
```

The plan is the first positional argument. Without `--upstream`, the proxy runs in mock mode. It prints the exact environment variables to export, logs one line per request as it finishes, and stops cleanly on Ctrl+C with a summary.

Two management endpoints are always available:

| Endpoint | Returns |
| --- | --- |
| `GET /__outagedrill/health` | `{"ok": true, "service": "outagedrill", "version", "plan", "mode"}` |
| `GET /__outagedrill/stats` | Request count, injected-fault count, faults grouped by type, and the same per-request records that appear in reports |

By default it binds `127.0.0.1:8787`. Use `--host` and `--port` to change that, and `--quiet` to suppress per-request log lines. A plan is optional; without one, everything passes through.

## Upstream mode: faults around a real provider

Mock mode proves your client handles the protocol. Upstream mode proves it against your real provider stack — while OutageDrill still scripts the failures.

```console
outagedrill run plan.json --upstream https://api.openai.com/v1 -- python my_agent.py
outagedrill run plan.json --upstream https://api.anthropic.com -- python my_agent.py
```

How it behaves:

- **Pass-through steps are forwarded.** `pass`, and `delay` after its sleep, send the request to the upstream and relay the response (JSON or SSE) back.
- **Faults are generated locally.** `rate_limit`, `server_error`, `context_overflow`, `timeout`, `corrupt_tool_call`, `empty_content`, and the cut half of `stream_cut` never contact the upstream, so they cost no tokens and stay deterministic. A `stream_cut` against a streaming upstream response relays the upstream SSE stream and cuts it after the requested number of meaningful events.
- **Your credentials go straight through.** `Authorization`, `x-api-key`, `anthropic-version`, and other end-to-end headers are forwarded to the configured upstream and are never written to records or reports. Hop-by-hop headers are stripped, `Accept-Encoding` is forced to `identity`, and the body is forwarded byte-for-byte.
- **Path mapping.** The incoming path is appended to the upstream base. A trailing `/v1` on the base is de-duplicated, so `https://api.openai.com/v1` + `/v1/chat/completions` → `/v1/chat/completions`, and `https://api.anthropic.com` + `/v1/messages` → `/v1/messages`. A gateway prefix such as `https://gateway.example.com/openai/v1` is preserved.
- **Non-scripted endpoints still work.** Paths other than chat/messages (for example `/v1/embeddings` or `/v1/files`) are forwarded raw and recorded with protocol `unknown`; they still consume a step if one is scripted.
- **Upstream base URLs** must be `http(s)://host[:port][/path]` with no credentials, query string, or fragment. The proxy connects directly (no system proxy settings); an unreachable or slow upstream (60 s limit) becomes a `502` error envelope.
- **Use a test key.** In upstream mode the child's real keys are used against the provider you configured. Prefer a low-quota test key when drilling against production APIs.

Mock mode, by contrast, implements only the chat completions and messages endpoints. Other paths return a `404` in the provider's error envelope; malformed JSON returns `400`. Neither consumes a scripted step.

## Reports and privacy

- **Terminal output** is designed to be readable at a glance: one line per request with status, fault, model, and path, followed by each check with its observed value. Add `--verbose` to include captured stdout/stderr, `--no-color` (or `NO_COLOR=1`) to disable ANSI, and `--quiet` to stop streaming the child's output live.
- **JSON** (`--json PATH`) contains the full run: command, exit code, duration, request records, checks with details, stdout, stderr, and the plan's mode. Demo JSON nests the naive and hardened runs per drill.
- **HTML** (`--html PATH`) is a standalone, dependency-free document with inline CSS, no JavaScript, no external fonts or images, and full escaping of all untrusted content. It includes summary statistics, the request timeline, pass/fail checks, and collapsed captured output. Open [`docs/demo-report.html`](docs/demo-report.html) in a browser to see it.
- **What is recorded.** For each request: method, path, detected protocol, `model`, streaming flag, message count, declared tool names, timing, status, fault, and a response preview of at most 240 characters. Defaults render prompts and API keys nowhere; request bodies are never stored, and the proxy never logs headers. The response preview can contain upstream output, so treat reports with the same care as any test artifact.

## How it works

```mermaid
flowchart LR
    CMD["your command<br/>python my_agent.py"] -->|"POST /v1/chat/completions<br/>or /v1/messages"| P
    subgraph P["outagedrill (loopback proxy)"]
        direction TB
        D["protocol detection<br/>(OpenAI / Anthropic)"] --> S["step N of the plan"]
        S -->|"pass / delay"| M["mock model"]
        S -->|"pass / delay"| U["upstream relay"]
        S -->|"fault"| F["fault generator<br/>429 · 5xx · cut · corrupt"]
    end
    M --> R["request records"]
    U --> R
    F --> R
    R --> E["checks: exit code,<br/>count, gap, duration, model"]
    E --> OUT["text · JSON · HTML"]
```

1. `run_plan` starts `ThreadingHTTPServer` on `127.0.0.1:0` in a background thread.
2. The child process is launched with the proxy's base URLs in its environment; its stdout/stderr are streamed and captured.
3. Each incoming `POST` is validated, assigned the next step, served (mock, upstream, or fault), and recorded with monotonic timestamps.
4. When the child exits or `timeout_seconds` elapses, the proxy shuts down and `evaluate_checks` grades the records. Reports render the result.

| Module | Responsibility |
| --- | --- |
| `outagedrill/plan.py` | Plan schema, strict validation, defaults, upstream URL parsing and path mapping |
| `outagedrill/protocol.py` | Provider detection, tool inspection, provider-shaped errors, mock and corrupted payloads, SSE frames |
| `outagedrill/proxy.py` | HTTP server, step state, fault execution, SSE relay/cut, upstream forwarding, record keeping |
| `outagedrill/runner.py` | Process lifecycle, env injection, timeouts, check evaluation |
| `outagedrill/report.py` | Terminal, JSON, and self-contained HTML rendering |
| `outagedrill/demo.py`, `demo_agent.py` | Built-in demo orchestration and the naive/hardened teaching agents |
| `outagedrill/cli.py` | `demo`, `validate`, `start`, and `run` subcommands |

## Limitations and design notes

- **Loopback plain HTTP.** Clients must be willing to use an `http://` base URL override. OutageDrill does not intercept TLS; upstream connections are made by the proxy itself.
- **One step per request, in arrival order.** Plans are scripts, not policies. With concurrent clients, step assignment follows whichever request the proxy accepts first. If a request never arrives, later steps simply stay unused.
- **Mock coverage is deliberate.** Only OpenAI chat completions and Anthropic messages have structured mocks and faults. Embeddings, the Responses API, files, and other endpoints are forwarded raw in upstream mode and get a 404 in mock mode.
- **The mock is not an LLM.** It returns `Mock reply from OutageDrill.` (customisable with `mock.text`) in provider-shaped JSON or SSE, with realistic IDs and usage fields. The default text streams as four content chunks; `stream_cut` uses them to demonstrate partial delivery.
- **SDK compatibility is by protocol, not by test matrix.** Any client that honours `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` should work. The repository's tests exercise stdlib HTTP clients and its own demo agents; SDK-specific retry layers should be verified with your own drill plans.
- **No body logging.** Request payloads and headers are never persisted. Only the metadata listed above and a 240-character response preview are recorded. Request bodies are capped at 20 MiB.
- **`stream_cut` on a non-streaming request is a blunt instrument.** It drops the connection, which most clients surface as a connection error. That is intentional — a server that dies mid-response is a real failure mode — but it is not a graceful protocol error.
- **Timings are real.** `min_gap`, `delay`, and `timeout` use wall-clock sleeps. Budget a second or two per drill that waits on `Retry-After`.

## Roadmap

Ideas that fit the project's scope, roughly in order of usefulness:

- A pytest plugin/fixture so drill plans can be asserted inside an existing test suite.
- Structured mocks for OpenAI Responses and embeddings endpoints, plus an Anthropic token-counting endpoint.
- Richer timing checks (for example, total backoff budget or maximum retry rate).
- Per-step matching on request attributes (path, model, streaming, tool use) instead of pure arrival order.
- Optional record/replay of sanitized upstream responses for fully offline upstream-mode drills.
- More bundled drills (token exhaustion, slowloris streams, alternating success/failure flakiness).
- Packaging on PyPI and a standalone binary via PyInstaller.

Open an issue if one of these would help you — or if you have a failure mode that OutageDrill should be able to reproduce.

## Development

```console
python -m pip install -e ".[dev]"
python -m pytest
```

The suite covers plan validation, protocol payloads, mock and upstream proxying, checks, process running, reports, the CLI, and the end-to-end demo; it runs on Linux, macOS, and Windows against Python 3.10 through 3.14 in CI. Contributions are welcome — see [`CONTRIBUTING.md`](CONTRIBUTING.md) for the layout and guidelines. The format reference lives in [`docs/PLAN_FORMAT.md`](docs/PLAN_FORMAT.md).

## License

MIT © 2026 Arppith Andrews. See [`LICENSE`](LICENSE).
