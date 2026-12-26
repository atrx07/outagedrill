# Contributing to OutageDrill

Thanks for considering a contribution! OutageDrill is a small, focused tool, and the best contributions keep it that way: a dependency-free proxy that makes LLM clients measurably more resilient.

## Ground rules

- Be kind and constructive. Assume good faith.
- Keep runtime dependencies at **zero**. The package must work with a plain CPython install, no third-party libraries.
- Support Python 3.10+ on Linux, macOS, and Windows. Avoid POSIX-only APIs and shell-specific code in the package.
- Never log or store request bodies, headers, or API keys in records or reports. Only metadata and short response previews belong in drill output.
- If you report a bug, include the OS, Python version (`python --version`), `outagedrill --version`, the exact plan JSON, the command you ran, and the output you expected versus what you saw. **Redact any real API keys and prompts** before pasting logs or reports.

## Development setup

```console
git clone https://github.com/atrx07/outagedrill.git
cd outagedrill
python -m pip install -e ".[dev]"
python -m pytest
outagedrill demo
```

The test suite should take a few seconds and needs no network access beyond loopback. It covers plan validation, protocol payload builders, the proxy in mock and upstream modes (against a local fake upstream), checks, the process runner, reports, the CLI, and the end-to-end demo.

Useful manual smoke checks:

```console
outagedrill validate outagedrill/drills/rate-limit-429.json outagedrill/drills/stream-cut.json outagedrill/drills/corrupt-tool-call.json outagedrill/drills/failover-503.json
outagedrill demo --json docs/demo-report.json --html docs/demo-report.html --no-color
```

Regenerate `docs/demo-report.json` and `docs/demo-report.html` when you change report rendering or the demo output.

## Project layout

| Path | What lives there |
| --- | --- |
| `outagedrill/plan.py` | Plan schema, strict validation, defaults, upstream URL parsing and path mapping |
| `outagedrill/protocol.py` | Protocol detection, tool inspection, provider error envelopes, mock/corrupt payloads, SSE frames |
| `outagedrill/proxy.py` | HTTP server, step state, fault execution, SSE relay/cut, upstream forwarding, request records |
| `outagedrill/runner.py` | Subprocess lifecycle, environment injection, timeouts, check evaluation |
| `outagedrill/report.py` | Terminal, JSON, and self-contained HTML rendering |
| `outagedrill/demo.py`, `outagedrill/demo_agent.py` | Built-in demo orchestration and teaching agents |
| `outagedrill/cli.py`, `outagedrill/__main__.py` | `demo`, `validate`, `start`, and `run` subcommands |
| `outagedrill/drills/*.json` | Bundled drill plans shipped as package data |
| `tests/` | pytest suite (standard library + pytest only) |
| `docs/` | Format reference, generated demo reports, and the GitHub Pages landing redirect (`index.html`) |

## Making changes

### Adding or improving a drill

Bundled plans are ordinary JSON files in `outagedrill/drills/`. Copy an existing one, give it a unique `name`, and run `outagedrill validate` on it.

`outagedrill demo` runs only the four drills listed in `DRILL_IDS` in `outagedrill/demo.py`, paired with the naive and hardened agents. Adding a new demo drill means:

1. Adding the JSON file to `outagedrill/drills/`.
2. Teaching `outagedrill/demo_agent.py` the new `OUTAGEDRILL_DEMO_MODE` (naive fails, hardened recovers).
3. Adding the ID to `DRILL_IDS`.
4. Updating the demo expectations in `tests/test_demo.py`, `tests/test_cli.py`, and the demo claims in `README.md` (the counts appear in a few places).

If the drill is an example for others rather than part of the demo, it can live under `docs/examples/` instead.

### Adding a fault

1. Add the name to `FAULTS` in `outagedrill/plan.py` and extend `parse_step` with its allowed keys, defaults, bounds, and derived label.
2. Implement its wire behaviour in `outagedrill/protocol.py` (payload builders) and `outagedrill/proxy.py` (`_serve_mock`, `_serve_upstream`, or `_serve_local_error`).
3. Decide whether it is generated locally in upstream mode or forwarded. Document that in the README's fault catalog and `docs/PLAN_FORMAT.md`.
4. Add tests: step validation, payload shape for OpenAI and Anthropic (streaming and non-streaming where relevant), proxy behaviour in mock mode, and upstream-mode behaviour if it differs.

### Adding a check

1. Add the name to `CHECK_TYPES` in `outagedrill/plan.py` and validate its parameters in `parse_check`.
2. Add a description template in `describe_check` and evaluation logic in `evaluate_checks` in `outagedrill/runner.py`.
3. Add tests for passing, failing, and missing-data cases in `tests/test_runner.py`, and document the check in `README.md` and `docs/PLAN_FORMAT.md`.

### Changing reports or the CLI

- HTML output must remain self-contained: inline CSS only, no JavaScript, no external resources, and every dynamic value escaped with `html.escape`.
- Terminal output should stay readable without colour, and colour must be disabled by `--no-color`, `NO_COLOR`, `TERM=dumb`, or a non-TTY stream.
- Keep exit codes stable: `0` pass, `1` failed checks, `2` usage or harness error.
- Update `docs/demo-report.*` if the demo output changes.

## Style and tests

- Follow the existing style: type hints with `from __future__ import annotations`, dataclasses for data, small focused functions, and docstrings on public helpers.
- Keep functions testable without real network access or sleeps longer than necessary. Use short timeouts in tests and close servers in fixtures.
- Tests must pass on Windows, macOS, and Linux. Use `sys.executable` (not `python`), `tmp_path`, and `os.pathsep` where relevant.
- Run `python -m pytest` before opening a pull request and make sure CI is green.
- Use clear, imperative commit messages (for example `Add max_gap check` or `Fix stream_cut on Anthropic tool calls`).

## Pull requests

- Keep each PR focused on one change and describe the motivation and behaviour change.
- Note any user-visible changes to the plan schema, CLI, or reports, and update the docs in the same PR.
- If you are unsure whether a feature fits, open an issue first — small, sharp additions are preferred over broad ones.

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
