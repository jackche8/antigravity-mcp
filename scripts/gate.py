"""Unified single-entry verification gate for antigravity-mcp (`uv run python scripts/gate.py`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "src" / "agy_hub" / "web"
GATE_REPORT_PATH = REPO_ROOT / ".pp" / "gate" / "latest.json"
_PASSED_RE = re.compile(r"(\d+)\s+passed")
_FAILED_RE = re.compile(r"(\d+)\s+failed")
_ERROR_RE = re.compile(r"(\d+)\s+error")


def _git_info() -> tuple[str, bool]:
    head_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    tree_head = head_proc.stdout.strip() if head_proc.returncode == 0 else "UNCOMMITTED"
    status_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    dirty = bool(status_proc.stdout.strip())
    return tree_head, dirty


def _run_step(
    name: str,
    cmd: list[str],
    *,
    timeout_sec: int = 180,
    kill_after_sec: int = 5,
    expect_pytest: bool = False,
) -> dict[str, Any]:
    tmp_dir = REPO_ROOT / ".pp" / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["TMPDIR"] = str(tmp_dir)

    started = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=REPO_ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        rc = proc.returncode
        combined = ((stdout or "") + "\n" + (stderr or "")).strip()
    except subprocess.TimeoutExpired as exc:
        with suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=kill_after_sec)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
        rc = 124
        partial = ((stdout or "") + "\n" + (stderr or "")).strip()
        combined = (
            f"Step '{name}' timed out after {timeout_sec}s "
            f"(kill-after {kill_after_sec}s): {exc}"
        )
        if partial:
            combined = f"{partial}\n{combined}"

    duration_ms = int((time.monotonic() - started) * 1000)
    tail_lines = combined.splitlines()[-12:] if combined else []
    counts: dict[str, int] = {}
    passed = rc == 0

    if expect_pytest:
        m_pass = _PASSED_RE.search(combined)
        m_fail = _FAILED_RE.search(combined)
        m_err = _ERROR_RE.search(combined)
        n_pass = int(m_pass.group(1)) if m_pass else 0
        n_fail = int(m_fail.group(1)) if m_fail else 0
        n_err = int(m_err.group(1)) if m_err else 0
        counts = {"passed": n_pass, "failed": n_fail, "errors": n_err}
        # Non-vacuous pytest gate: rc == 0 AND passed > 0 AND failed == 0 AND errors == 0
        passed = rc == 0 and n_pass > 0 and n_fail == 0 and n_err == 0

    return {
        "name": name,
        "cmd": cmd,
        "returncode": rc,
        "duration_ms": duration_ms,
        "passed": passed,
        "counts": counts,
        "tail": "\n".join(tail_lines),
    }


def run_node_check(web_dir: Path = WEB_DIR) -> dict[str, Any]:
    """Non-vacuous JS syntax check (`node --check`) across all *.js files under web_dir."""
    started = time.monotonic()
    js_files = sorted(web_dir.rglob("*.js")) if web_dir.is_dir() else []
    if len(js_files) == 0:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "name": "node_check",
            "cmd": ["node", "--check", str(web_dir)],
            "returncode": 1,
            "duration_ms": duration_ms,
            "passed": False,
            "counts": {"js_files_checked": 0},
            "tail": f"Non-vacuous guard failed: expected >0 *.js files under {web_dir}, found 0",
        }

    node_bin = shutil.which("node")
    if node_bin is None:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "name": "node_check",
            "cmd": ["node", "--check"],
            "returncode": 127,
            "duration_ms": duration_ms,
            "passed": False,
            "counts": {"js_files_checked": 0},
            "tail": "node executable not found on PATH; cannot run JS syntax check",
        }

    checked = 0
    failures: list[str] = []
    first_fail_rc = 0
    for js_file in js_files:
        step = _run_step(
            f"node_check:{js_file.name}",
            [node_bin, "--check", str(js_file)],
            timeout_sec=30,
        )
        checked += 1
        if not step["passed"]:
            if first_fail_rc == 0:
                first_fail_rc = int(step["returncode"]) or 1
            failures.append(f"{js_file.relative_to(REPO_ROOT)}:\n{step['tail']}")

    duration_ms = int((time.monotonic() - started) * 1000)
    passed = len(failures) == 0 and checked > 0
    return {
        "name": "node_check",
        "cmd": [node_bin, "--check", *[str(p.relative_to(REPO_ROOT)) for p in js_files]],
        "returncode": 0 if passed else first_fail_rc,
        "duration_ms": duration_ms,
        "passed": passed,
        "counts": {"js_files_checked": checked},
        "tail": "\n".join(failures) if failures else f"Checked {checked} JS module(s) cleanly.",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Single verification gate for antigravity-mcp")
    parser.add_argument(
        "--live-agy",
        action="store_true",
        help="Also run live smoke tests against local `agy 1.5.14` binary",
    )
    args = parser.parse_args(argv)

    steps: list[dict[str, Any]] = []
    steps.append(
        _run_step(
            "ruff", ["uv", "run", "ruff", "check", "src", "libs/agy_sdk/src", "tests", "scripts"]
        )
    )
    steps.append(_run_step("mypy", ["uv", "run", "mypy", "src", "libs/agy_sdk/src"]))
    node_step = run_node_check(WEB_DIR)
    steps.append(node_step)

    pytest_targets = [
        "tests/sdk",
        "tests/guards",
        "tests/logic",
        "tests/biz",
        "tests/api",
        "tests/e2e/test_mcp_and_cli_real_chain.py",
    ]
    steps.append(
        _run_step(
            "pytest_backend",
            ["uv", "run", "pytest", *pytest_targets, "-q", "--no-header"],
            timeout_sec=120,
            expect_pytest=True,
        )
    )
    steps.append(
        _run_step(
            "pytest_web_e2e",
            ["uv", "run", "pytest", "tests/e2e/test_web_ui_real_chain.py", "-q", "--no-header"],
            timeout_sec=120,
            expect_pytest=True,
        )
    )

    if args.live_agy:
        steps.append(
            _run_step(
                "pytest_live_agy",
                ["uv", "run", "pytest", "tests/live/test_live_agy_smoke.py", "-v"],
                timeout_sec=300,
                expect_pytest=True,
            )
        )

    total_passed = sum(s["counts"].get("passed", 0) for s in steps)
    total_failed = sum(s["counts"].get("failed", 0) for s in steps)
    js_checked = int(node_step["counts"].get("js_files_checked", 0))
    all_ok = all(bool(s["passed"]) for s in steps)

    tree_head, dirty = _git_info()
    report = {
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "tree_head": tree_head,
        "dirty": dirty,
        "phase": "phase2_live" if args.live_agy else "phase2",
        "steps": steps,
        "counts": {
            "tests_passed": total_passed,
            "tests_failed": total_failed,
            "js_files_checked": js_checked,
        },
        "verdict": "PASS" if all_ok else "FAIL",
    }

    GATE_REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    GATE_REPORT_PATH.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    for step in steps:
        mark = "PASS" if step["passed"] else "FAIL"
        print(f"[{mark}] {step['name']} ({step['duration_ms']}ms) counts={step['counts']}")
        if not step["passed"] and step["tail"]:
            print(step["tail"])
    print(f"GATE VERDICT: {report['verdict']} -> {GATE_REPORT_PATH}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
