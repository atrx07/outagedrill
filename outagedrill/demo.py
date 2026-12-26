"""Built-in demo drills: a naive agent versus a hardened agent, no API key needed."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .plan import Plan, load_plan_file
from .runner import RunResult, run_plan

DRILLS_DIR = Path(__file__).resolve().parent / "drills"
DRILL_IDS: tuple[str, ...] = (
    "rate-limit-429",
    "stream-cut",
    "corrupt-tool-call",
    "failover-503",
)


@dataclass
class DemoEntry:
    drill_id: str
    plan: Plan
    naive: RunResult
    hardened: RunResult


@dataclass
class DemoReport:
    entries: list[DemoEntry]
    passed: bool

    @property
    def total(self) -> int:
        return len(self.entries)

    @property
    def naive_passed(self) -> int:
        return sum(1 for entry in self.entries if entry.naive.passed)

    @property
    def hardened_passed(self) -> int:
        return sum(1 for entry in self.entries if entry.hardened.passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "demo",
            "version": __version__,
            "passed": self.passed,
            "summary": {
                "total": self.total,
                "naive_passed": self.naive_passed,
                "hardened_passed": self.hardened_passed,
            },
            "drills": [
                {
                    "id": entry.drill_id,
                    "name": entry.plan.name,
                    "description": entry.plan.description,
                    "naive_agent": entry.naive.to_dict(),
                    "hardened_agent": entry.hardened.to_dict(),
                }
                for entry in self.entries
            ],
        }


def load_drill(drill_id: str) -> Plan:
    path = DRILLS_DIR / f"{drill_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"unknown built-in drill: {drill_id}")
    return load_plan_file(path)


def _child_pythonpath() -> str:
    package_parent = str(Path(__file__).resolve().parent.parent)
    existing = os.environ.get("PYTHONPATH", "")
    return package_parent + (os.pathsep + existing if existing else "")


def run_demo(*, stream_output: bool = False) -> DemoReport:
    """Run all built-in drills against the naive and hardened demo agents."""

    entries: list[DemoEntry] = []
    for drill_id in DRILL_IDS:
        plan = load_drill(drill_id)
        base_env = {"PYTHONPATH": _child_pythonpath(), "OUTAGEDRILL_DEMO_MODE": drill_id}
        runs: dict[str, RunResult] = {}
        for variant in ("naive", "hardened"):
            command = [sys.executable, "-m", "outagedrill.demo_agent", variant]
            runs[variant] = run_plan(
                plan,
                command,
                extra_env=base_env,
                stream_output=stream_output,
                label=f"{drill_id} / {variant}",
            )
        entries.append(DemoEntry(drill_id=drill_id, plan=plan, naive=runs["naive"], hardened=runs["hardened"]))

    passed = all((not entry.naive.passed) and entry.hardened.passed for entry in entries)
    return DemoReport(entries=entries, passed=passed)


def demo_html_runs(report: DemoReport) -> list[dict[str, Any]]:
    """Flatten demo pairs into labelled run dictionaries for HTML rendering."""

    runs: list[dict[str, Any]] = []
    for entry in report.entries:
        for variant, result in (("naive-agent", entry.naive), ("hardened-agent", entry.hardened)):
            item = result.to_dict()
            item["label"] = f"{entry.drill_id} — {variant}"
            runs.append(item)
    return runs
