"""Command line interface for OutageDrill."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .demo import demo_html_runs, run_demo
from .plan import PlanError, default_plan, load_plan_file
from .proxy import create_server, server_base_url
from .report import (
    render_demo_text,
    render_html,
    render_run_text,
    supports_color,
)
from .runner import RunError, RunResult, run_plan

_EPILOG = """\
examples:
  outagedrill demo
  outagedrill validate outagedrill/drills/rate-limit-429.json
  outagedrill run outagedrill/drills/rate-limit-429.json -- python my_agent.py
  outagedrill start outagedrill/drills/stream-cut.json --port 8787
  outagedrill start plan.json --upstream https://api.openai.com/v1

exit codes (run):
  0  every wire check passed
  1  the command ran but at least one check failed
  2  usage or harness error (bad plan, command not found, ...)
"""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="outagedrill",
        description="Deterministic outage drills for LLM apps: inject 429s, 5xxs, cut streams, and corrupt tool calls, then grade the client's recovery.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"outagedrill {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    # demo ---------------------------------------------------------------------
    demo = sub.add_parser(
        "demo",
        help="run built-in drills against a naive and a hardened demo agent",
        description="Run four built-in outage drills against a naive and a hardened demo agent. No API key or network required.",
    )
    demo.add_argument("--json", dest="json_path", metavar="PATH", help="write the full demo results as JSON")
    demo.add_argument("--html", dest="html_path", metavar="PATH", help="write a standalone HTML report")
    demo.add_argument("--no-color", action="store_true", help="disable ANSI colours")
    demo.add_argument("--verbose", action="store_true", help="also list passing checks for the hardened agent")

    # validate -----------------------------------------------------------------
    validate = sub.add_parser("validate", help="validate one or more drill plan files")
    validate.add_argument("plans", nargs="+", metavar="PLAN", help="path to a JSON drill plan")

    # start --------------------------------------------------------------------
    start = sub.add_parser(
        "start",
        help="start the fault-injecting proxy for manual testing",
        description="Start the local fault-injecting proxy and leave it running until Ctrl+C.",
    )
    start.add_argument("plan", nargs="?", metavar="PLAN", help="JSON drill plan (default: no faults, pass everything through)")
    start.add_argument("--mock", action="store_true", help="answer with the built-in mock model (default if --upstream is omitted)")
    start.add_argument("--upstream", metavar="URL", help="forward normal responses to this upstream base URL, e.g. https://api.openai.com/v1")
    start.add_argument("--host", default="127.0.0.1", help="interface to bind (default: 127.0.0.1)")
    start.add_argument("--port", type=int, default=8787, help="port to listen on (default: 8787)")
    start.add_argument("--quiet", action="store_true", help="do not print a line per proxied request")
    start.add_argument("--no-color", action="store_true", help="disable ANSI colours")

    # run ----------------------------------------------------------------------
    run = sub.add_parser(
        "run",
        usage="outagedrill run [options] PLAN -- COMMAND [ARGS...]",
        help="run a command through a scripted drill and grade it",
        description=(
            "Run COMMAND with OPENAI_BASE_URL, ANTHROPIC_BASE_URL, and OUTAGEDRILL_URL pointing at a "
            "temporary proxy configured by PLAN, then evaluate the plan's wire checks. "
            "Put options before the '--' separator; everything after it is the command."
        ),
        epilog=(
            "example:\n"
            "  outagedrill run outagedrill/drills/rate-limit-429.json -- python my_agent.py\n"
            "  outagedrill run plan.json --json report.json --html report.html -- python my_agent.py --flag"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    run.add_argument("plan", metavar="PLAN", help="path to a JSON drill plan")
    run.add_argument("--mock", action="store_true", help="use the built-in mock model (default)")
    run.add_argument("--upstream", metavar="URL", help="forward pass-through steps to a real upstream base URL")
    run.add_argument("--timeout", type=float, metavar="SECONDS", help="override the plan's timeout_seconds")
    run.add_argument("--cwd", metavar="DIR", help="working directory for COMMAND")
    run.add_argument("--json", dest="json_path", metavar="PATH", help="write a JSON report to PATH")
    run.add_argument("--html", dest="html_path", metavar="PATH", help="write a standalone HTML report to PATH")
    run.add_argument("--quiet", action="store_true", help="do not stream COMMAND's stdout/stderr (the report still prints)")
    run.add_argument("--verbose", action="store_true", help="include captured command output in the terminal report")
    run.add_argument("--no-color", action="store_true", help="disable ANSI colours")

    return parser


def _write_text(path: str, content: str) -> None:
    target = Path(path)
    if target.parent and str(target.parent) not in {"", "."}:
        target.parent.mkdir(parents=True, exist_ok=True)
    # Write LF on every platform so generated reports are byte-identical and diff cleanly.
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def _write_json(path: str, data: Any) -> None:
    _write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _color_enabled(args: argparse.Namespace) -> bool:
    return (not getattr(args, "no_color", False)) and supports_color(sys.stdout)


def _cmd_demo(args: argparse.Namespace) -> int:
    color = _color_enabled(args)
    report = run_demo()
    print(render_demo_text(report, color=color, verbose=args.verbose))

    if args.json_path:
        _write_json(args.json_path, report.to_dict())
        print(f"\nJSON report: {args.json_path}")
    if args.html_path:
        title = "OutageDrill demo report"
        subtitle = (
            "The same four outages, replayed against a happy-path agent and an agent that validates "
            "the wire, backs off, retries, and fails over. Built-in mock model only — no API key, no network."
        )
        verdict = (
            f"naive-agent passed {report.naive_passed}/{report.total} · "
            f"hardened-agent passed {report.hardened_passed}/{report.total}"
        )
        verdict += " — contrast confirmed" if report.passed else " — expected naive to fail every drill"
        html_doc = render_html(
            demo_html_runs(report),
            title=title,
            subtitle=subtitle,
            verdict_text=verdict,
            verdict_ok=report.passed,
        )
        _write_text(args.html_path, html_doc)
        print(f"HTML report: {args.html_path}")

    return 0 if report.passed else 1


def _cmd_validate(args: argparse.Namespace) -> int:
    failed = False
    for path in args.plans:
        try:
            plan = load_plan_file(path)
        except PlanError as exc:
            print(f"INVALID  {exc}", file=sys.stderr)
            failed = True
            continue
        step_preview = ", ".join(step.fault for step in plan.steps) or "no faults"
        print(
            f"OK  {path}  [{plan.name}]  {len(plan.steps)} step(s) ({step_preview}), "
            f"{len(plan.checks)} check(s), timeout {plan.timeout_seconds:g}s"
        )
    return 1 if failed else 0


def _request_line(event: dict[str, Any], color: bool) -> str:
    index = event.get("index")
    method = event.get("method", "POST")
    path = str(event.get("path", "")).split("?", 1)[0]
    status = event.get("status")
    status_text = str(status) if status is not None else "?"
    if color:
        if isinstance(status, int) and 200 <= status < 300:
            code = "\x1b[32m"
        elif isinstance(status, int) and 400 <= status < 500:
            code = "\x1b[33m"
        else:
            code = "\x1b[31m"
        status_text = f"{code}{status_text}\x1b[0m"
    ms = event.get("duration_ms")
    ms_text = f"{float(ms):.0f}ms" if isinstance(ms, (int, float)) else "—"
    label = event.get("label") or event.get("fault") or ""
    injected = bool(event.get("injected"))
    if color and injected:
        label = f"\x1b[36m{label}\x1b[0m"
    return f"[{index}] {method} {path} -> {status_text}  {label}  ({ms_text})"


def _cmd_start(args: argparse.Namespace) -> int:
    color = _color_enabled(args)
    if args.mock and args.upstream:
        print("outagedrill: error: --mock and --upstream cannot be used together", file=sys.stderr)
        return 2
    try:
        plan = load_plan_file(args.plan) if args.plan else default_plan()
    except PlanError as exc:
        print(f"outagedrill: error: {exc}", file=sys.stderr)
        return 2
    mode = "upstream" if args.upstream else "mock"
    on_event = None if args.quiet else (lambda event: print(_request_line(event, color), flush=True))

    try:
        server = create_server(
            plan,
            mode=mode,
            upstream=args.upstream,
            host=args.host,
            port=args.port,
            on_event=on_event,
        )
    except (PlanError, ValueError, OSError) as exc:
        print(f"outagedrill: error: {exc}", file=sys.stderr)
        return 2

    base = server_base_url(server)
    steps = len(plan.steps)
    lines = [
        f"OutageDrill proxy listening on {base}",
        f"  plan : {plan.name} ({steps} scripted step(s), {len(plan.checks)} check(s))",
    ]
    if mode == "mock":
        lines.append("  mode : built-in mock model (no API key needed)")
    else:
        lines.append(
            f"  mode : upstream {args.upstream} "
            "(pass-through steps are forwarded; client auth headers are forwarded too)"
        )
    lines += [
        "",
        "Point a client at the proxy:",
        f"  OPENAI_BASE_URL={base}/v1",
        f"  ANTHROPIC_BASE_URL={base}",
    ]
    if mode == "mock":
        lines.append("  OPENAI_API_KEY=outagedrill-local   # only if your client insists on a non-empty key")
    else:
        lines.append("  (keep using your real provider API key; OutageDrill forwards it unchanged)")
    lines += [
        "",
        f"Management: GET {base}/__outagedrill/health · GET {base}/__outagedrill/stats",
        "Press Ctrl+C to stop.",
    ]
    print("\n".join(lines), flush=True)

    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        print("")
    finally:
        server.server_close()
        state = server.state
        print(f"Stopped. Observed {len(state.records())} request(s), {state.stats()['injected_count']} injected fault(s).")
    return 0


def _cmd_run(args: argparse.Namespace, command: list[str]) -> int:
    color = _color_enabled(args)
    if args.mock and args.upstream:
        print("outagedrill: error: --mock and --upstream cannot be used together", file=sys.stderr)
        return 2
    if args.timeout is not None and args.timeout <= 0:
        print("outagedrill: error: --timeout must be greater than 0", file=sys.stderr)
        return 2

    try:
        plan = load_plan_file(args.plan)
    except PlanError as exc:
        print(f"outagedrill: error: {exc}", file=sys.stderr)
        return 2

    result: RunResult
    try:
        result = run_plan(
            plan,
            command,
            upstream=args.upstream,
            timeout=args.timeout,
            cwd=args.cwd,
            stream_output=not args.quiet,
        )
    except (PlanError, RunError) as exc:
        print(f"outagedrill: error: {exc}", file=sys.stderr)
        return 2

    if not args.quiet:
        print("")
    print(render_run_text(result, color=color, verbose=args.verbose))

    if args.json_path:
        payload = {"kind": "run", "version": __version__, **result.to_dict()}
        _write_json(args.json_path, payload)
        print(f"\nJSON report: {args.json_path}")
    if args.html_path:
        verdict = (
            "Passed — the client survived every injected failure"
            if result.passed
            else "Failed — the client did not satisfy every wire check"
        )
        html_doc = render_html(
            [result.to_dict()],
            title=f"Drill report: {plan.name}",
            subtitle=plan.description,
            verdict_text=verdict,
            verdict_ok=result.passed,
        )
        _write_text(args.html_path, html_doc)
        print(f"HTML report: {args.html_path}")

    return 0 if result.passed else 1


def _configure_stdio() -> None:
    """Prefer UTF-8 output so box/arrow glyphs work in redirected streams."""

    for stream in (sys.stdout, sys.stderr):
        try:
            if not isinstance(stream, io.TextIOWrapper):
                continue
            encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
            if encoding != "utf8":
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Returns a process exit code."""

    _configure_stdio()
    args_list = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()

    if not args_list:
        parser.print_help()
        return 2

    # `run` needs manual splitting so that everything after `--` belongs to the child.
    if args_list[0] == "run":
        tail = args_list[1:]
        if "--" in tail:
            split_at = tail.index("--")
            left, command = tail[:split_at], tail[split_at + 1 :]
        else:
            left, command = tail, []
        args = parser.parse_args(["run", *left])
        if not command:
            print(
                "outagedrill: error: 'run' needs a command after '--' "
                "(for example: outagedrill run plan.json -- python my_agent.py)",
                file=sys.stderr,
            )
            return 2
        return _cmd_run(args, command)

    args = parser.parse_args(args_list)
    if args.command == "demo":
        return _cmd_demo(args)
    if args.command == "validate":
        return _cmd_validate(args)
    if args.command == "start":
        return _cmd_start(args)
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
