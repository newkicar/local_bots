"""Unified project check entry point.

Usage:
    python scripts/check.py --fast
    python scripts/check.py --full
    python scripts/check.py --fast --tests tests/test_x.py

--fast: Ruff checker + architecture gate (import-linter) + complexity gate
        (if present) + targeted tests (if given)
--full: --fast + full pytest suite
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: import-linter pin, identical to the CI install step (.github/workflows/ci.yml)
IMPORT_LINTER_PIN = "import-linter==2.15"


def run(label: str, cmd: list[str] | None) -> int:
    if cmd is None:
        # Only the architecture gate can resolve to None (import-linter
        # missing). Fail loudly with install guidance: a silent skip would
        # reopen the local-green-but-CI-red gap this script exists to close.
        print(f"\n[check] {label}: import-linter is not installed", flush=True)
        print(f"[check] {label}: install it with `python -m pip install {IMPORT_LINTER_PIN}`"
              " (version pinned by CI) and re-run", flush=True)
        return 1
    print(f"\n[check] {label}: {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=ROOT, check=False)
    print(f"[check] {label}: exit {result.returncode}", flush=True)
    return result.returncode


def architecture_gate_cmd() -> list[str] | None:
    """Resolve the import-linter CLI command, mirroring the CI `lint-imports` step.

    Verified against import-linter 2.15 (2026-12-30): the package ships no
    ``__main__``, so ``python -m importlinter`` fails; its entry point is the
    ``lint-imports`` console script. Prefer the script of the current
    interpreter's environment (``sysconfig`` resolves venv and system layouts),
    then fall back to PATH -- the same bare command CI runs. Returns None when
    neither is available; callers must fail loudly, never skip silently.
    """
    scripts_dir = Path(sysconfig.get_path("scripts"))
    script = scripts_dir / ("lint-imports.exe" if os.name == "nt" else "lint-imports")
    if script.is_file():
        return [str(script)]
    if shutil.which("lint-imports") is not None:
        return ["lint-imports"]
    return None


def planned_checks(full: bool, tests: list[str]) -> list[tuple[str, list[str] | None]]:
    checker = ROOT / ".engineering-kit" / "python-style"
    ruff_cmd = ([sys.executable, str(checker)] if checker.is_file()
                else [sys.executable, "-m", "ruff", "check", "."])
    checks = [("ruff", ruff_cmd), ("architecture-gate", architecture_gate_cmd())]
    gate = ROOT / "scripts" / "lint_gate.py"
    if gate.is_file():
        checks.append(("complexity-gate", [sys.executable, str(gate)]))
    if full:
        checks.append(("pytest-full", [sys.executable, "-m", "pytest", "tests/", "-q"]))
    elif tests:
        checks.append(("pytest-targeted",
                       [sys.executable, "-m", "pytest", *tests, "-q"]))
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the project's unified checks")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fast", action="store_true", help="lint + targeted tests")
    mode.add_argument("--full", action="store_true", help="lint + full test suite")
    parser.add_argument("--tests", nargs="*", default=[], help="targeted test paths for --fast")
    args = parser.parse_args()
    full = args.full or not args.fast

    failures = [name for name, cmd in planned_checks(full, args.tests)
                if run(name, cmd) != 0]

    if failures:
        print(f"\n[check] FAILED: {', '.join(failures)}")
        return 1
    print("\n[check] PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
