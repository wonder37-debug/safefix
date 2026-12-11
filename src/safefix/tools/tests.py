"""run_tests tool — delegates ALL command execution to the configured backend.

Routine pytest invocations run directly via ``executor.run_argv`` (no shell).
Legacy ``command`` strings remain supported for backward compatibility:
- plain pytest commands (no shell syntax or unquoted expansion) automatically
  route through ``run_argv``;
- commands requiring shell semantics execute via ``executor.run`` after explicit
  policy/approval gating.

Both ``security.policy.assess`` and ``RunTestsTool.execute`` share
``resolve_run_tests_execution`` so approval gating and dispatch always agree.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from safefix.models import Observation
from safefix.tools.registry import ToolContext

_UNQUOTED_SHELL_CHARS = frozenset(";|&<>(){}\n\r#$`*?[]~")
_MIGRATION_HINT = (
    "compatibility note: legacy 'command' string was used; prefer structured "
    "pytest_args=[...] for routine pytest runs."
)


@dataclass(frozen=True)
class RunTestsPlan:
    mode: Literal["argv", "shell"]
    argv: list[str] | None = None
    command: str | None = None
    is_legacy: bool = False


def parse_strict_pytest_argv(command: str) -> list[str] | None:
    """Return an argv list if *command* is a strict, shell-free pytest
    invocation; otherwise return ``None``.

    Rejects unquoted shell metacharacters and path/tilde expansion syntax
    (``*``, ``?``, ``[``, ``]``, ``~``) while keeping quoted or escaped
    patterns literal. Preserves an explicit ``python`` vs ``python3``
    interpreter choice; other custom interpreter paths return ``None`` so
    they route through the approved shell path instead of silently
    substituting ``python``.
    """
    if not command or not command.strip() or "\x00" in command:
        return None
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
        elif in_double:
            if ch == "\\" and i + 1 < n:
                if command[i + 1] in ("\n", "\r"):
                    return None
                i += 2
                continue
            if ch in ("$", "`", "\n", "\r"):
                return None
            if ch == '"':
                in_double = False
            i += 1
        else:
            if ch == "\\" and i + 1 < n:
                if command[i + 1] in ("\n", "\r"):
                    return None
                i += 2
                continue
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch in _UNQUOTED_SHELL_CHARS:
                return None
            i += 1
    if in_single or in_double:
        return None
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    if tokens[0] == "pytest":
        return ["python", "-m", "pytest", *tokens[1:]]
    if (
        len(tokens) >= 3
        and tokens[0] in ("python", "python3")
        and tokens[1] == "-m"
        and tokens[2] == "pytest"
    ):
        return [tokens[0], "-m", "pytest", *tokens[3:]]
    return None


def resolve_run_tests_execution(
    pytest_args: list[str] | None = None,
    command: str | None = None,
) -> RunTestsPlan:
    """Single source of truth deciding whether a ``run_tests`` call uses
    ``run_argv`` (shell-free) or ``run`` (shell-routed, requires approval).
    """
    if pytest_args is not None and command is None:
        return RunTestsPlan(
            mode="argv",
            argv=["python", "-m", "pytest", *pytest_args],
            is_legacy=False,
        )
    cmd = "" if command is None else str(command)
    argv = parse_strict_pytest_argv(cmd)
    if argv is not None:
        return RunTestsPlan(mode="argv", argv=argv, command=cmd, is_legacy=True)
    return RunTestsPlan(mode="shell", command=cmd, is_legacy=True)


class RunTestsArgs(BaseModel):
    pytest_args: list[str] | None = Field(
        default=None,
        description="Preferred: explicit pytest arguments run via run_argv without a shell, e.g. ['-q', 'tests/'].",
    )
    command: str | None = Field(
        default=None,
        description="Legacy command string (prefer pytest_args). Plain pytest routes to run_argv; shell syntax requires approval.",
    )
    timeout: float = Field(default=120.0, gt=0, le=3600)

    @model_validator(mode="after")
    def _validate_invocation(self) -> RunTestsArgs:
        has_args = self.pytest_args is not None
        has_cmd = self.command is not None
        if has_args and has_cmd:
            raise ValueError("provide either pytest_args or command, not both")
        if not has_args and not has_cmd:
            raise ValueError("provide pytest_args (preferred) or command")
        if self.command is not None and not self.command.strip():
            raise ValueError("command must not be empty")
        if self.pytest_args is not None:
            for item in self.pytest_args:
                if "\x00" in item:
                    raise ValueError("pytest_args entries must not contain NUL bytes")
        return self


class RunTestsTool:
    name = "run_tests"
    args_model = RunTestsArgs
    description = (
        "Run the project's tests inside the sandbox and return structured output. "
        "Prefer pytest_args=[...] (runs directly via run_argv without a shell)."
    )

    async def execute(self, args: RunTestsArgs, ctx: ToolContext) -> Observation:
        if ctx.executor is None:
            return Observation(
                ok=False,
                error="no execution backend configured; run_tests requires a sandbox executor",
            )
        plan = resolve_run_tests_execution(pytest_args=args.pytest_args, command=args.command)
        migration_note = _MIGRATION_HINT if plan.is_legacy else None

        if plan.mode == "argv":
            assert plan.argv is not None
            run_argv = getattr(ctx.executor, "run_argv", None)
            if not callable(run_argv):
                return Observation(
                    ok=False,
                    error=(
                        "configured execution backend does not support run_argv; "
                        "refusing to fall back to shell execution for routine pytest"
                    ),
                    content=migration_note,
                )
            result = await run_argv(plan.argv, cwd=ctx.workspace, timeout=args.timeout)
        else:
            assert plan.command is not None
            result = await ctx.executor.run(plan.command, cwd=ctx.workspace, timeout=args.timeout)

        return Observation(
            ok=result.exit_code == 0 and not result.timed_out,
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
            error="timeout" if result.timed_out else None,
            content=migration_note,
        )
