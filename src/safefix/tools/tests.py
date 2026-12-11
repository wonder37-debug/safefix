"""run_tests tool — delegates ALL command execution to the configured backend.

Routine pytest invocations run directly via ``executor.run_argv`` (no shell).
Legacy ``command`` strings remain supported for backward compatibility:
- plain pytest commands (no shell syntax) automatically route through ``run_argv``;
- commands requiring shell semantics execute via ``executor.run`` after explicit
  policy/approval gating.
"""

from __future__ import annotations

import shlex

from pydantic import BaseModel, Field, model_validator

from safefix.models import Observation
from safefix.tools.registry import ToolContext

_UNQUOTED_SHELL_CHARS = frozenset(";|&<>(){}\n\r#$`")
_MIGRATION_HINT = (
    "compatibility note: legacy 'command' string was used; prefer structured "
    "pytest_args=[...] for routine pytest runs."
)


def parse_strict_pytest_argv(command: str) -> list[str] | None:
    """Return canonical ``['python', '-m', 'pytest', ...]`` if *command* is a
    strict, shell-free pytest invocation; otherwise return ``None``.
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
        return ["python", "-m", "pytest", *tokens[3:]]
    return None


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
        run_argv = getattr(ctx.executor, "run_argv", None)
        migration_note: str | None = None

        if args.pytest_args is not None:
            argv = ["python", "-m", "pytest", *args.pytest_args]
            if callable(run_argv):
                result = await run_argv(argv, cwd=ctx.workspace, timeout=args.timeout)
            else:
                result = await ctx.executor.run(shlex.join(argv), cwd=ctx.workspace, timeout=args.timeout)
        else:
            assert args.command is not None
            migration_note = _MIGRATION_HINT
            argv = parse_strict_pytest_argv(args.command)
            if argv is not None and callable(run_argv):
                result = await run_argv(argv, cwd=ctx.workspace, timeout=args.timeout)
            else:
                result = await ctx.executor.run(args.command, cwd=ctx.workspace, timeout=args.timeout)

        return Observation(
            ok=result.exit_code == 0 and not result.timed_out,
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
            error="timeout" if result.timed_out else None,
            content=migration_note,
        )
