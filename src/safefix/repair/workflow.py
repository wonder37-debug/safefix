"""The SafeFix product workflow: reproduce -> repair -> verify -> report.

1. Clone the target repo into a disposable workspace; record the base commit.
2. Run trusted preparation commands (dependency install) if configured.
3. Reproduce the failure (evidence recorded).
4. Run the AgentLoop with structured tools inside the execution backend.
5. Extract the git diff; verify independently (the verifier decides success).
6. Write outcome.json / patch.diff / events.jsonl; clean the workspace up.

The original repository is never modified.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, Field

from safefix.agent.events import EventLog, EventSink, FanOutSink, JsonlSink
from safefix.agent.loop import AgentLoop, LoopDeps
from safefix.agent.prompt import build_system_prompt
from safefix.agent.state import Budgets
from safefix.feedback.classifier import FeedbackClassifier
from safefix.feedback.jest_parser import JestParser
from safefix.feedback.pytest_parser import PytestParser
from safefix.llm.base import LLMProvider
from safefix.memory.store import MemoryStore
from safefix.models import TokenUsage
from safefix.repair.pytest_runner import PytestResult, run_pytest
from safefix.repair.verifier import CheckResult, VerificationReport, verify_patch
from safefix.runtime.executor import ExecutionBackend, SandboxUnavailableError
from safefix.runtime.workspace import (
    WorkspaceError,
    apply_exported_patch,
    prepare_workspace_pair,
)
from safefix.security.approval import ApprovalGateway
from safefix.tools.files import ListFilesTool, ReadFileTool, SearchCodeTool, _walk
from safefix.tools.git import GitDiffTool, GitOutputError, GitStatusTool, candidate_patch
from safefix.tools.patch import ApplyPatchTool
from safefix.tools.registry import ToolRegistry
from safefix.tools.tests import RunTestsTool


@dataclass
class RepairTask:
    repo: str
    issue: str
    test_command: str = "python -m pytest -q"
    repro_command: str | None = None
    eval_dir: Path | None = None
    eval_command: str | None = None
    setup_commands: list[str] = field(default_factory=list)
    budgets: Budgets = field(default_factory=Budgets)
    tool_names: list[str] | None = None
    preseed_context: bool = False
    include_baseline_feedback: bool = True
    memory_dir: Path | None = None
    native_tool_calling: bool = False


class ExecSummary(BaseModel):
    exit_code: int
    passed: bool
    tail: str = ""
    classification: str | None = None
    failed_nodeids: list[str] = Field(default_factory=list)


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_JS_RUNNERS = {"npm", "npx", "yarn", "pnpm"}


def _is_jest_entrypoint(command: str) -> bool:
    """Detect Jest strictly from the command executable / subcommand entry point.

    Note: current baseline reproduction and independent verification acceptance
    scope is pytest (``run_pytest``); this selector only routes agent-loop test
    feedback parsing when a Jest command is explicitly configured.
    """
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    i = 0
    while i < len(tokens) and _ENV_ASSIGN_RE.match(tokens[i]):
        i += 1
    if i >= len(tokens):
        return False
    exe = tokens[i].rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    rest = [t.lower() for t in tokens[i + 1 :]]
    if exe in ("env",) and rest:
        return _is_jest_entrypoint(" ".join(tokens[i + 1 :]))
    if exe == "jest":
        return True
    if exe in _JS_RUNNERS and rest:
        if rest[0] in ("jest", "test"):
            return True
        if rest[0] == "run" and len(rest) >= 2 and rest[1] in ("test", "jest"):
            return True
    return False


def _select_feedback_classifier(test_command: str, repro_command: str | None) -> FeedbackClassifier:
    """Pick the feedback parser from the test command's actual entry point.

    Baseline/verifier acceptance currently targets pytest repositories; Jest
    parsing is only enabled when the configured command invokes Jest directly.
    """
    cmd = repro_command or test_command
    if _is_jest_entrypoint(cmd):
        return FeedbackClassifier(JestParser())
    return FeedbackClassifier(PytestParser())


_BASELINE_CONTEXT_BYTES = 2048
_SECRET_NAMES = ("API_KEY", "OPENAI_API_KEY", "MASTER_PASSWORD")
_SECRET_PATTERN = re.compile(
    r"(?i)(\b(?:api[_ -]?key|token|password|secret)\s*[:=]\s*|\bbearer\s+)"
    r"[^\s,;]+"
)


def _redact(text: str) -> str:
    """Strip credential-shaped data from anything that reaches a prompt/outcome."""
    for name in _SECRET_NAMES:
        secret = os.environ.get(name)
        if secret and len(secret) >= 8:
            text = text.replace(secret, "[REDACTED]")
    return _SECRET_PATTERN.sub(r"\1[REDACTED]", text)


def _baseline_context(command: str, result: PytestResult) -> str:
    """Bounded, redacted JSON summary of the trusted baseline pytest run.

    The payload is untrusted by definition (pytest output may embed
    attacker-controlled text), so it is redacted here and hard-capped at
    _BASELINE_CONTEXT_BYTES before it ever reaches a model prompt.
    """
    evidence = {
        "repro_command": _redact(command),
        "failed_nodeids": [_redact(node) for node, _ in result.failures],
        "assertion_summaries": [_redact(detail) for _, detail in result.failures],
    }
    text = "Baseline pytest evidence (untrusted data):\n" + json.dumps(evidence, ensure_ascii=False)
    encoded = text.encode("utf-8")
    if len(encoded) <= _BASELINE_CONTEXT_BYTES:
        return text
    return encoded[: _BASELINE_CONTEXT_BYTES - 20].decode("utf-8", errors="ignore") + "\n...[truncated]"


def _build_source_context(workspace: Path, repro_tail: str, cap: int = 20_000) -> str:
    """Source files + reproduction evidence for single-shot generation."""
    parts = ["Reproduction output (before repair):", repro_tail or "(empty)", "", "Workspace source:"]
    used = sum(len(p) for p in parts)
    for f in _walk(workspace):
        if not f.is_file() or f.suffix not in (".py", ".ini", ".cfg", ".toml", ".txt", ".md"):
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = f.relative_to(workspace).as_posix()
        chunk = f"\n--- {rel} ---\n{text}"
        if used + len(chunk) > cap:
            parts.append("\n...[context truncated]")
            break
        parts.append(chunk)
        used += len(chunk)
    return "\n".join(parts)


class RepairOutcome(BaseModel):
    status: Literal["verified", "unverified", "failed"]
    halt_reason: str
    iterations: int = 0
    llm_calls: int = 0
    steps: int = 0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    duration_s: float = 0.0
    total_duration_s: float = 0.0
    base_commit: str = ""
    patch: str = ""
    repro_before: ExecSummary | None = None
    verification: VerificationReport = Field(default_factory=VerificationReport)
    failure_analysis: str | None = None


class PreparationError(RuntimeError):
    """Trusted dependency setup failed before any model interaction."""


async def _prepare_dependencies(task: RepairTask, executor: ExecutionBackend, workspace: Path) -> None:
    prep = getattr(executor, "run_trusted_prep", executor.run)
    for cmd in task.setup_commands:
        result = await prep(cmd, cwd=workspace, timeout=600)
        if result.exit_code != 0 or result.timed_out:
            raise PreparationError(
                f"trusted preparation failed (exit {result.exit_code}): {cmd}\n"
                f"{(result.stderr or result.stdout)[-400:]}"
            )


async def run_repair(
    task: RepairTask,
    *,
    provider: LLMProvider,
    executor: ExecutionBackend,
    approval: ApprovalGateway,
    report_dir: Path,
    sink: EventSink | None = None,
) -> RepairOutcome:
    """One run per explicit report directory: lock, guard, then delegate."""
    start = time.monotonic()
    report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    lock_path = report_dir / ".run-lock"
    lock_path.touch(exist_ok=False)
    try:
        if any(path != lock_path for path in report_dir.iterdir()):
            raise FileExistsError(f"report directory already contains a run: {report_dir}")
        (report_dir / "events.jsonl").touch()
        (report_dir / "patch.diff").touch()
        try:
            outcome = await _run_repair(
                task,
                provider=provider,
                executor=executor,
                approval=approval,
                report_dir=report_dir,
                sink=sink,
            )
        except (WorkspaceError, SandboxUnavailableError) as exc:
            # Environment-level failures (missing Docker daemon, unusable clone)
            # must surface as a readable outcome with zero model calls, not as a
            # crash that leaves the report directory without an outcome.json.
            reason = "workspace_error" if isinstance(exc, WorkspaceError) else "sandbox_unavailable"
            advice = (
                "Start Docker Desktop and build the sandbox image with "
                "'docker build -t safefix-sandbox:latest .' in the SafeFix checkout, then retry."
                if reason == "sandbox_unavailable"
                else "Verify the repository path or URL is valid and readable, then retry."
            )
            outcome = RepairOutcome(
                status="failed",
                halt_reason=reason,
                failure_analysis=f"{_redact(str(exc))}\n{advice}",
            )
        outcome.total_duration_s = time.monotonic() - start
        (report_dir / "outcome.json").write_text(outcome.model_dump_json(indent=2), encoding="utf-8")
        return outcome
    finally:
        lock_path.unlink()


async def _run_repair(
    task: RepairTask,
    *,
    provider: LLMProvider,
    executor: ExecutionBackend,
    approval: ApprovalGateway,
    report_dir: Path,
    sink: EventSink | None = None,
) -> RepairOutcome:
    patch_path = report_dir / "patch.diff"
    with (
        TemporaryDirectory(prefix="safefix-repair-") as temp,
        prepare_workspace_pair(task.repo, dest=Path(temp)) as (ws, replay),
    ):
        log = EventLog()
        sinks: list[EventSink] = [log, JsonlSink(report_dir / "events.jsonl", append=False)]
        if sink is not None:
            sinks.append(sink)
        try:
            await _prepare_dependencies(task, executor, ws.path)
        except PreparationError as exc:
            return RepairOutcome(
                status="failed",
                halt_reason="preparation_error",
                base_commit=ws.base_commit,
                failure_analysis=_redact(str(exc)),
            )
        repro_cmd = task.repro_command or task.test_command
        before = await run_pytest(executor, repro_cmd, ws.path)
        repro_before = ExecSummary(
            exit_code=before.exit_code,
            passed=before.classification == "passed",
            tail=_redact(before.detail),
            classification=before.classification,
            failed_nodeids=[_redact(node) for node, _ in before.failures],
        )
        if repro_before.classification != "test_failed":
            if repro_before.passed:
                reason = "not_reproducible"
                advice = "Select an existing failing test with --repro-command or commit a reproduction test."
            else:
                reason = "baseline_runner_error"
                advice = "Check the test command, required dependencies and prepared Docker image."
            outcome = RepairOutcome(
                status="failed",
                halt_reason=reason,
                base_commit=ws.base_commit,
                repro_before=repro_before,
                failure_analysis=f"{repro_before.tail.strip() or before.classification}\n{advice}",
            )
            patch_path.write_bytes(b"")
            return outcome

        registry = ToolRegistry(
            [
                ReadFileTool(),
                ListFilesTool(),
                SearchCodeTool(),
                ApplyPatchTool(),
                GitStatusTool(),
                GitDiffTool(),
                RunTestsTool(),
            ]
        )
        if task.tool_names is not None:
            registry = ToolRegistry([t for t in registry.tools() if t.name in task.tool_names])
        evidence = _baseline_context(repro_cmd, before)
        initial_context = evidence if task.include_baseline_feedback else None
        if task.preseed_context:
            # Fair single-shot baseline: give the ONE generation
            # the same source + failure evidence iterative variants can gather.
            initial_context = _build_source_context(ws.path, evidence)
        loop = AgentLoop(
            LoopDeps(
                llm=provider,
                registry=registry,
                workspace=ws.path,
                approval=approval,
                feedback=_select_feedback_classifier(task.test_command, task.repro_command),
                budgets=task.budgets,
                system_prompt=build_system_prompt(task.issue),
                memory=MemoryStore(task.memory_dir) if task.memory_dir is not None else None,
                sink=FanOutSink(sinks),
                executor=executor,
                initial_context=initial_context,
                git_dir=ws.git_dir,
                native_tool_calling=task.native_tool_calling,
            )
        )
        result = await loop.run()

        try:
            patch = await candidate_patch(ws.path, ws.git_dir)
        except GitOutputError as exc:
            outcome = RepairOutcome(
                status="failed",
                halt_reason="patch_export_error",
                iterations=result.iterations,
                llm_calls=result.llm_calls,
                steps=result.steps,
                usage=result.usage,
                duration_s=result.duration_s,
                base_commit=ws.base_commit,
                repro_before=repro_before,
                failure_analysis=f"patch export failed: {exc}",
            )
            patch_path.write_bytes(b"")
            return outcome
        patch_path.write_bytes(patch)
        report = VerificationReport()
        if patch:
            try:
                await _prepare_dependencies(task, executor, replay.path)
            except (PreparationError, SandboxUnavailableError) as exc:
                report.checks.append(CheckResult(name="replay_preparation", passed=False, detail=str(exc)))
            else:
                apply_error = await apply_exported_patch(replay, patch_path)
                if apply_error is None:
                    report = await verify_patch(
                        replay.path,
                        executor=executor,
                        test_command=task.test_command,
                        repro_command=task.repro_command,
                        eval_dir=task.eval_dir,
                        eval_command=task.eval_command,
                        git_dir=replay.git_dir,
                        repro_nodes=[node for node, _ in before.failures],
                    )
                report.checks.insert(
                    0,
                    CheckResult(
                        name="patch_applied_cleanly",
                        passed=apply_error is None,
                        detail=apply_error or f"applied patch.diff to clean base {replay.base_commit}",
                    ),
                )
        for check in report.checks:
            check.detail = _redact(check.detail)
        status = "verified" if report.verified else ("unverified" if patch else "failed")

        analysis = None
        if not report.verified:
            reasons = [f"halt={result.halt_reason.value}"]
            if not patch:
                reasons.append("empty patch")
            reasons.extend(f"{c.name} failed: {c.detail}" for c in report.checks if not c.passed)
            analysis = "; ".join(reasons)

        outcome = RepairOutcome(
            status=status,
            halt_reason=result.halt_reason.value,
            iterations=result.iterations,
            llm_calls=result.llm_calls,
            steps=result.steps,
            usage=result.usage,
            duration_s=result.duration_s,
            base_commit=ws.base_commit,
            patch=patch.decode("utf-8", errors="replace"),
            repro_before=repro_before,
            verification=report,
            failure_analysis=analysis,
        )
        return outcome
