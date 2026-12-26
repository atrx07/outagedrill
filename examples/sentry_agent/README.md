# Sentry-traced example agent

An optional example that runs OutageDrill's four drills with
[Sentry Agent Tracing](https://docs.sentry.io/product/insights/agents/)
manual spans. It lives outside the core package on purpose: OutageDrill
itself stays zero-dependency, and this example only needs `sentry-sdk`
if you want real traces sent to Sentry.

The agent is the same teaching fixture as `outagedrill/demo_agent.py` —
`naive` handles only the happy path, `hardened` honours `Retry-After`,
detects cut streams, validates tool arguments, and fails over — plus
instrumentation:

| Span | When | Key attributes |
| --- | --- | --- |
| `gen_ai.invoke_agent` | once per run (root/segment) | `gen_ai.agent.name`, `gen_ai.conversation.id` (`<drill>-<variant>-<id>`), `outagedrill.drill`, `outagedrill.variant` |
| `gen_ai.chat` | per model request attempt | `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `http.response.status_code`, `outagedrill.attempt` |
| `gen_ai.execute_tool` | when acting on a tool call | `gen_ai.tool.name`, `gen_ai.tool.call.arguments`, `outagedrill.tool_arguments_valid` |

Retries and the failover are separate `chat` spans, so a 429-then-200
shows the `Retry-After` wait as the gap between spans. A corrupt tool
call produces an error `execute_tool` span recording the invalid
arguments — the broken call is visible in the trace instead of being a
mysterious crash.

## Run it keyless (no Sentry account)

Tracing no-ops without a DSN; spans are still logged locally.

```console
python -m pip install -e .          # from the repo root
python examples/sentry_agent/run_drills.py
```

That runs all 8 combinations (4 drills × naive/hardened) through the
real `outagedrill run` CLI and writes `results.md` / `results.json`
plus per-run wire reports and span logs next to this file.

Single drill, by hand:

```console
OUTAGEDRILL_DEMO_MODE=rate-limit-429 \
  python -m outagedrill run outagedrill/drills/rate-limit-429.json \
  -- python examples/sentry_agent/agent.py hardened
```

## Send real traces to Sentry

1. Create a free Sentry account and a Python project
   (the free Developer plan includes Agent Tracing).
2. Install the SDK: `python -m pip install -r examples/sentry_agent/requirements.txt`
3. Put the project DSN in your environment — never in code, chat, or commits:

   ```console
   export SENTRY_DSN="https://…@….ingest.sentry.io/…"   # your DSN, from Sentry project settings
   python examples/sentry_agent/run_drills.py
   ```

4. In Sentry, open the AI/Agents (Conversations) view: each drill run is
   its own conversation, e.g. `corrupt-tool-call-hardened-95063d10`.

Environment variables:

| Variable | Meaning |
| --- | --- |
| `SENTRY_DSN` | Enables live tracing. Unset = local span log only. |
| `SENTRY_TRACES_SAMPLE_RATE` | Sample rate, default `1.0`. |
| `SENTRY_ENVIRONMENT` | Sentry environment tag, default `outagedrill`. |
| `OUTAGEDRILL_DEMO_MODE` | Which drill the agent is answering (set by `run_drills.py`). |
| `AGENT_SPAN_LOG` | Path for the local JSONL span log. |
| `CONVERSATION_ID` | Override the generated conversation ID. |
| `AGENT_NAME` | Agent name on spans, default `outagedrill-sentry-agent`. |

Built against sentry-sdk 3.x (streamed spans, per current Sentry Agent Tracing docs); the tracer also tolerates 2.x `set_data` spans.
