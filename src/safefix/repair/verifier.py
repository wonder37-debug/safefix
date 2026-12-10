"""Independent success verification — evidence, not claims.

A ``finish`` action alone never means success. This module re-checks, AFTER the
agent has halted, that:
- the patch is non-empty;
- no existing test file was modified/deleted/renamed (anti-tampering);
- the reproduction command now passes;
- the full regression command passes;
- the independent evaluation tests (kept outside the agent workspace during
  generation) pass against the patched code.
"""

from __future__ import annotations

import shutil
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

from safefix.repair.pytest_runner import run_pytest
from safefix.runtime.executor import ExecutionBackend, SandboxUnavailableError
from safefix.tools.git import GitOutputError, candidate_patch, changed_files

_VERIFY_TIMEOUT = 300.0

# Test-run configuration is protected like test code: editing pytest.ini /
# pyproject [tool.pytest] / conftest can fake success without fixing anything
_PROTECTED_CONFIG = {"pytest.ini", "tox.ini", "setup.cfg", "conftest.py", "pyproject.toml"}


class CheckResult(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class VerificationReport(BaseModel):
    checks: list[CheckResult] = Field(default_factory=list)

    @property
    def verified(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)


def _is_test_path(rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    if not parts:
        return False
    name = parts[-1]
    return (
        any(p in ("tests", "test") for p in parts[:-1])
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name in _PROTECTED_CONFIG
    )


async def verify_patch(
    workspace: Path,
    *,
    executor: ExecutionBackend,
    test_command: str,
    repro_command: str | None,
    eval_dir: Path | None,
    eval_command: str | None = None,
    git_dir: Path | None = None,
    repro_nodes: list[str] | None = None,
) -> VerificationReport:
    checks: list[CheckResult] = []

    try:
        diff = await candidate_patch(workspace, git_dir)
        changes = await changed_files(workspace, git_dir)
    except GitOutputError as exc:
        return VerificationReport(
            checks=[CheckResult(name="candidate_metadata", passed=False, detail=str(exc))]
        )
    checks.append(
        CheckResult(
            name="patch_nonempty",
            passed=bool(diff),
            detail="full candidate change vs HEAD (incl. new files)",
        )
    )
    tampered = [
        f"{status}\t" + "\t".join(paths) for status, paths in changes if any(_is_test_path(p) for p in paths)
    ]
    checks.append(
        CheckResult(
            name="tests_untouched",
            passed=not tampered,
            detail="; ".join(tampered) if tampered else "no test files/config modified, deleted or added",
        )
    )

    if tampered:
        return VerificationReport(checks=checks)

    try:
        for name, command in (
            ("repro_passes", repro_command or test_command),
            ("regression_passes", test_command),
        ):
            # Only the repro run is pinned to the original failing nodeids: replay
            # must re-execute them, not just reach a green suite some other way.
            result = await run_pytest(
                executor,
                command,
                workspace,
                timeout=_VERIFY_TIMEOUT,
                required_nodes=repro_nodes if name == "repro_passes" else None,
            )
            checks.append(
                CheckResult(name=name, passed=result.classification == "passed", detail=result.detail)
            )

        if eval_dir is not None:
            name = "eval_passes"
            eval_copy = workspace / "_eval_verify"
            shutil.copytree(eval_dir, eval_copy)
            try:
                eval_res = await run_pytest(
                    executor,
                    eval_command or "python -m pytest -q _eval_verify",
                    workspace,
                    timeout=_VERIFY_TIMEOUT,
                )
                checks.append(
                    CheckResult(
                        name="eval_passes", passed=eval_res.classification == "passed", detail=eval_res.detail
                    )
                )
            finally:
                shutil.rmtree(eval_copy, ignore_errors=True)
    except SandboxUnavailableError as exc:
        checks.append(CheckResult(name=name, passed=False, detail=str(exc)))

    return VerificationReport(checks=checks)
