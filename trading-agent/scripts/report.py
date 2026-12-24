#!/usr/bin/env python3
"""Testing & performance report generator (Phase 8).

Runs the offline unittest suite, prints per-module test counts, then prints
the deterministic fixture backtest sample output.

Usage (from the trading-agent directory):

    python3 scripts/report.py
    python3 scripts/report.py --json
    python3 scripts/report.py --no-sample

The backtest output is a smoke run of the Phase 3 code paths on a synthetic
260-bar fixture. It is NOT a profitability claim and NOT real market data.
Nothing here touches the network.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import platform
import subprocess
import sys
import time
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
for path in (str(SRC), str(ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)


def _module_name(test: unittest.TestCase) -> str:
    test_id = getattr(test, "id", lambda: "")()
    parts = test_id.split(".")
    if len(parts) >= 2:
        # tests.test_x.Class.test_y -> tests.test_x
        if parts[0] == "tests" and len(parts) >= 3:
            return ".".join(parts[:2])
        return parts[0]
    return "unknown"


class ModuleCountingResult(unittest.TextTestResult):
    """TextTestResult that records per-module totals and outcomes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.per_module: dict[str, dict[str, int]] = {}
        self._current_module: dict[int, str] = {}

    def _bucket(self, test: unittest.TestCase) -> dict[str, int]:
        module = _module_name(test)
        if module not in self.per_module:
            self.per_module[module] = {
                "tests": 0,
                "passed": 0,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
            }
        return self.per_module[module]

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        bucket = self._bucket(test)
        bucket["tests"] += 1
        self._current_module[id(test)] = _module_name(test)

    def _finish(self, test: unittest.TestCase, key: str) -> None:
        module = self._current_module.get(id(test))
        if module is not None and module in self.per_module:
            self.per_module[module][key] += 1

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._finish(test, "passed")

    def addFailure(self, test: unittest.TestCase, err) -> None:
        super().addFailure(test, err)
        self._finish(test, "failed")

    def addError(self, test: unittest.TestCase, err) -> None:
        super().addError(test, err)
        # Class/module fixture errors use an _ErrorHolder with no startTest.
        if id(test) in self._current_module:
            self._finish(test, "errors")
        else:
            bucket = self._bucket(test)
            bucket["tests"] += 1
            bucket["errors"] += 1

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._finish(test, "skipped")

    def addExpectedFailure(self, test: unittest.TestCase, err) -> None:
        super().addExpectedFailure(test, err)
        self._finish(test, "passed")

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._finish(test, "failed")


def run_suite() -> dict:
    stream = io.StringIO()
    runner = unittest.TextTestRunner(
        stream=stream, verbosity=0, resultclass=ModuleCountingResult
    )
    started = time.perf_counter()
    # Tests cover the API and logging setup; keep their log/print/warning noise
    # out of this report while still capturing every failure.
    previous_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                suite = unittest.defaultTestLoader.discover(
                    str(ROOT / "tests"), top_level_dir=str(ROOT)
                )
                result: ModuleCountingResult = runner.run(suite)  # type: ignore[assignment]
    finally:
        logging.disable(previous_disable)
    duration = time.perf_counter() - started

    per_module = dict(sorted(result.per_module.items()))
    total = sum(m["tests"] for m in per_module.values())
    passed = sum(m["passed"] for m in per_module.values())
    failed = sum(m["failed"] for m in per_module.values())
    errors = sum(m["errors"] for m in per_module.values())
    skipped = sum(m["skipped"] for m in per_module.values())
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "duration_s": round(duration, 3),
        "total": total,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "successful": result.wasSuccessful(),
        "modules": per_module,
        "failures": [str(test) for test, _ in result.failures],
        "errors_list": [str(test) for test, _ in result.errors],
    }


def run_sample_backtest() -> tuple[int, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-m", "olamyad_agent.backtest.sample"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode, output.rstrip()


def print_text(report: dict, sample_code: int | None, sample_output: str | None) -> None:
    print("Olamyad Agent testing report")
    print("=" * 78)
    print(f"python: {report['python']}  ({report['platform']})")
    print(f"suite duration: {report['duration_s']:.3f}s")
    print(
        f"tests: {report['total']}  passed: {report['passed']}  "
        f"failed: {report['failed']}  errors: {report['errors']}  skipped: {report['skipped']}"
    )
    print(f"result: {'OK' if report['successful'] else 'FAILED'}")
    print()
    print("Counts by module")
    print("-" * 78)
    header = f"{'module':<48} {'tests':>5} {'pass':>5} {'fail':>5} {'err':>4} {'skip':>4}"
    print(header)
    for module, counts in report["modules"].items():
        print(
            f"{module:<48} {counts['tests']:>5} {counts['passed']:>5} "
            f"{counts['failed']:>5} {counts['errors']:>4} {counts['skipped']:>4}"
        )
    print("-" * 78)
    if report["failures"] or report["errors_list"]:
        print("Failing tests:")
        for name in report["failures"] + report["errors_list"]:
            print(f"  - {name}")
    if sample_output is not None:
        print()
        print("Fixture backtest sample (smoke run, NOT a profitability claim)")
        print("-" * 78)
        print(sample_output)
        if sample_code not in (0, None):
            print(f"[sample exited with code {sample_code}]")
    print()
    print(
        "Note: the fixture is synthetic smoke data (260 hourly bars). "
        "No profitability is claimed anywhere."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the test suite and fixture backtest report.")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    parser.add_argument("--no-sample", action="store_true", help="skip the fixture backtest sample")
    args = parser.parse_args()

    report = run_suite()
    sample_code: int | None = None
    sample_output: str | None = None
    if not args.no_sample:
        sample_code, sample_output = run_sample_backtest()
        report["sample"] = {"exit_code": sample_code, "output": sample_output}

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_text(report, sample_code, sample_output)
    return 0 if report["successful"] else 1


if __name__ == "__main__":
    sys.exit(main())
