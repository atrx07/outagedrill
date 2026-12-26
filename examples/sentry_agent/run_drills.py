"""Run the Sentry example agent through all four OutageDrill drills.

For each drill x variant (naive/hardened) this shells out to the real
OutageDrill CLI, so the wire grading is OutageDrill's own, not a re-implementation:

    python -m outagedrill run outagedrill/drills/<drill>.json --json <report> \
        -- python examples/sentry_agent/agent.py <variant>

It then merges each run's wire report with the agent's local span log
(tokens, span outcomes) and writes results.json + results.md next to this file.

Works with no SENTRY_DSN (tracing no-ops, span log still written). Set
SENTRY_DSN in the environment to also send real traces to Sentry; the DSN is
passed through to the agent subprocess and never printed.

Usage (from the repo root, OutageDrill installed or on PYTHONPATH):
    python examples/sentry_agent/run_drills.py [--out-dir DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

DRILLS = ("rate-limit-429", "stream-cut", "corrupt-tool-call", "failover-503")
VARIANTS = ("naive", "hardened")

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]


def _plan_path(drill: str) -> Path:
    candidates = [
        REPO_ROOT / "outagedrill" / "drills" / f"{drill}.json",
        Path.cwd() / "outagedrill" / "drills" / f"{drill}.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SystemExit(f"drill plan not found for {drill!r}; run from the repo root")


def _span_summary(span_log: Path) -> dict[str, Any]:
    spans: list[dict[str, Any]] = []
    if span_log.is_file():
        for line in span_log.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                spans.append(json.loads(line))
    input_tokens = sum(
        int(s["data"].get("gen_ai.usage.input_tokens") or 0)
        for s in spans
        if s.get("op", "").endswith("chat")
    )
    output_tokens = sum(
        int(s["data"].get("gen_ai.usage.output_tokens") or 0)
        for s in spans
        if s.get("op", "").endswith("chat")
    )
    return {
        "span_count": len(spans),
        "spans": [
            {"op": s.get("op"), "name": s.get("name"), "status": s.get("status"),
             "duration_ms": s.get("duration_ms")}
            for s in spans
        ],
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "conversation_id": next(
            (s["data"].get("gen_ai.conversation.id") for s in spans
             if s["data"].get("gen_ai.conversation.id")),
            None,
        ),
    }


def run_one(drill: str, variant: str, out_dir: Path) -> dict[str, Any]:
    report_path = out_dir / f"{drill}-{variant}.report.json"
    span_log = out_dir / f"{drill}-{variant}.spans.jsonl"
    env = dict(os.environ)
    env["OUTAGEDRILL_DEMO_MODE"] = drill
    env["AGENT_SPAN_LOG"] = str(span_log)
    env.setdefault("AGENT_NAME", "outagedrill-sentry-agent")
    command = [
        sys.executable, "-m", "outagedrill", "run", str(_plan_path(drill)),
        "--json", str(report_path), "--quiet",
        "--", sys.executable, str(HERE / "agent.py"), variant,
    ]
    started = time.monotonic()
    proc = subprocess.run(command, env=env, capture_output=True, text=True,
                          cwd=str(REPO_ROOT))
    wall = time.monotonic() - started
    if not report_path.is_file():
        raise SystemExit(
            f"outagedrill run produced no report for {drill}/{variant} "
            f"(exit {proc.returncode})\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    requests = report.get("requests") or []
    gap = None
    if len(requests) >= 2:
        gap = round(requests[1]["started_at"] - requests[0]["finished_at"], 3)
    models = [r.get("model") for r in requests]
    return {
        "drill": drill,
        "variant": variant,
        "passed": bool(report.get("passed")),
        "exit_code": report.get("exit_code"),
        "harness_exit_code": proc.returncode,
        "duration_seconds": report.get("duration_seconds"),
        "wall_seconds": round(wall, 3),
        "request_count": len(requests),
        "statuses": [r.get("status") for r in requests],
        "faults": [r.get("fault") for r in requests],
        "models": models,
        "fallback_used": "fallback-model" in models,
        "retry_after_gap_seconds": gap,
        "checks": [
            {"description": c.get("description"), "passed": c.get("passed"),
             "detail": c.get("detail")}
            for c in report.get("checks") or []
        ],
        "agent_stdout": (report.get("stdout") or "").strip(),
        "agent_stderr": (report.get("stderr") or "").strip(),
        **_span_summary(span_log),
    }


def render_markdown(rows: list[dict[str, Any]], sentry_live: bool) -> str:
    lines = [
        "# Sentry × OutageDrill — drill results",
        "",
        f"Mode: {'live Sentry traces (SENTRY_DSN set)' if sentry_live else 'mock / no DSN (tracing no-op, local span log)'}",
        "",
        "| Drill | Variant | Result | Exit | Requests | Statuses | Duration | Gap after req 1 | Fallback | Tokens (in/out) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(
            "| {drill} | {variant} | {result} | {exit} | {n} | {statuses} | "
            "{dur:.2f}s | {gap} | {fb} | {tin}/{tout} |".format(
                drill=r["drill"], variant=r["variant"],
                result="PASS" if r["passed"] else "FAIL",
                exit=r["exit_code"], n=r["request_count"],
                statuses=" → ".join(str(s) for s in r["statuses"]),
                dur=r["duration_seconds"] or 0,
                gap=f"{r['retry_after_gap_seconds']:.2f}s"
                if r["retry_after_gap_seconds"] is not None else "—",
                fb="yes" if r["fallback_used"] else "no",
                tin=r["input_tokens"], tout=r["output_tokens"],
            )
        )
    naive = sum(r["passed"] for r in rows if r["variant"] == "naive")
    hardened = sum(r["passed"] for r in rows if r["variant"] == "hardened")
    lines += ["", f"Naive passed {naive}/4 · hardened passed {hardened}/4.", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", default=str(HERE),
                        help="where to write reports/results (default: this directory)")
    args = parser.parse_args(argv)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = [run_one(drill, variant, out_dir)
            for drill in DRILLS for variant in VARIANTS]
    sentry_live = bool(os.environ.get("SENTRY_DSN", "").strip())
    (out_dir / "results.json").write_text(
        json.dumps({"sentry_live": sentry_live, "runs": rows}, indent=2) + "\n",
        encoding="utf-8")
    markdown = render_markdown(rows, sentry_live)
    (out_dir / "results.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    hardened_ok = all(r["passed"] for r in rows if r["variant"] == "hardened")
    return 0 if hardened_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
