"""Launch pytest from the executor's Python environment and validate its evidence."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from safefix.runtime.evidence import MARKER, UNAUTHENTICATED, new_nonce, verify
from safefix.runtime.executor import ExecutionBackend

_RUNNER = Path(__file__).with_name("_pytest_child.py").read_text(encoding="utf-8")


class _Evidence(BaseModel):
    origin_ok: bool
    passed: int = Field(ge=0)
    failed: int = Field(ge=0)
    errors: int = Field(ge=0)
    failures: list[tuple[str, str]] = Field(default_factory=list)
    # Which of the required nodeids actually passed; empty for older payloads.
    matched: list[str] = Field(default_factory=list)


class PytestResult(BaseModel):
    classification: Literal[
        "passed", "test_failed", "runner_error", "no_tests", "missing_evidence", "unsupported_command"
    ]
    exit_code: int = -1
    passed: int = 0
    failures: list[tuple[str, str]] = Field(default_factory=list)
    detail: str = ""
    # Which of the required nodeids actually passed (empty when none were required).
    matched: list[str] = Field(default_factory=list)
    # True only when the adopted evidence line passed its HMAC verification.
    evidence_authenticated: bool = False


def _selection(command: str) -> list[str] | None:
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    # The legacy .deps task setting now affects application imports only.
    if args[:1] == ["PYTHONPATH=.deps"]:
        args = args[1:]
    if args[:3] == ["python", "-m", "pytest"]:
        return args[3:]
    if args[:1] == ["pytest"]:
        return args[1:]
    return None


def _adopt_evidence(stdout: str, nonce: bytes) -> tuple[str | None, str]:
    """Adopt the FIRST tail-scanned evidence line whose MAC verifies.

    Forgery attempts appended after the real line (atexit runs after the
    child's SystemExit) carry no valid MAC and are skipped;
    unsigned or malformed lines are never adopted. Returns the payload and the
    stdout without the adopted line (for diagnostics tails).
    """
    lines = stdout.splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        if not line.startswith(MARKER):
            continue
        mac, sep, payload = line[len(MARKER) :].partition(" ")
        if not sep or mac == UNAUTHENTICATED or not verify(nonce, payload.encode("utf-8"), mac):
            continue
        remaining = "\n".join(lines[:idx] + lines[idx + 1 :])
        return payload, remaining
    return None, stdout


async def run_pytest(
    executor: ExecutionBackend,
    command: str,
    workspace: Path,
    *,
    timeout: float = 300.0,
    required_nodes: list[str] | None = None,
) -> PytestResult:
    selection = _selection(command)
    if selection is None:
        return PytestResult(
            classification="unsupported_command",
            detail="unsupported test command; use pytest or python -m pytest with test selection arguments",
        )

    nonce = new_nonce()
    result = await executor.run_argv(
        ["python", "-I", "-c", _RUNNER, json.dumps(list(required_nodes or [])), *selection],
        cwd=workspace,
        timeout=timeout,
        stdin=nonce,
    )
    if result.timed_out:
        return PytestResult(
            classification="runner_error", exit_code=result.exit_code, detail="pytest timed out"
        )
    payload, output = _adopt_evidence(result.stdout, nonce)
    tail = (output + "\n" + result.stderr).strip()[-800:]
    if payload is None:
        return PytestResult(
            classification="missing_evidence",
            exit_code=result.exit_code,
            detail=f"no authenticated runner evidence: {tail}",
        )
    try:
        evidence = _Evidence.model_validate_json(payload, strict=True)
    except ValidationError:
        return PytestResult(
            classification="missing_evidence",
            exit_code=result.exit_code,
            detail=f"no authenticated runner evidence (malformed payload): {tail}",
        )
    if not evidence.origin_ok:
        classification, detail = "runner_error", "unexpected pytest module origin"
    elif evidence.errors:
        classification, detail = "runner_error", "pytest collection or setup/teardown failed"
    elif result.exit_code in (0, 5) and evidence.passed == evidence.failed == 0:
        classification, detail = "no_tests", "zero tests executed by pytest"
    elif result.exit_code == 1 and evidence.failed != len(evidence.failures):
        # A truncated failure list (runner-side cap) must not be trusted as the
        # complete set of failing cases; demand an explicit repro selection.
        classification, detail = (
            "runner_error",
            "incomplete failure list; select failing tests with --repro-command",
        )
    elif result.exit_code == 1 and evidence.failed > 0:
        classification, detail = "test_failed", "pytest executed failing tests"
    elif result.exit_code == 0 and evidence.passed > 0 and evidence.failed == 0:
        # A green suite that never executed the original failing cases must not
        # impersonate a fix.
        missing = set(required_nodes or []) - set(evidence.matched)
        if missing:
            classification, detail = "runner_error", "an original failing case did not pass"
        else:
            classification, detail = "passed", f"pytest executed {evidence.passed} passing test(s)"
    else:
        classification, detail = "runner_error", f"inconsistent pytest outcome (exit {result.exit_code})"
    return PytestResult(
        classification=classification,
        exit_code=result.exit_code,
        passed=evidence.passed,
        failures=evidence.failures,
        matched=evidence.matched,
        evidence_authenticated=True,
        detail=(detail + "\n" + tail).strip(),
    )
