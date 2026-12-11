"""Trusted local executor — explicit MOCK pipeline mode only.

Runs human-authored fixture commands (from task.yaml, never model-generated) on
the host for deterministic offline pipeline validation. Real-mode untrusted
execution ALWAYS goes through the Docker sandbox; this backend is never a
fallback for an unavailable sandbox.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

from safefix.runtime.executor import ExecResult
from safefix.runtime.output import bounded_communicate, deliver_stdin, kill_and_reap

_OUTPUT_CAP = 1_000_000


class LocalTrustedExecutor:
    async def run(self, command: str, *, cwd: Path, timeout: float) -> ExecResult:
        return await self._execute(asyncio.create_subprocess_shell, [command], cwd, timeout)

    async def run_argv(
        self, argv: list[str], *, cwd: Path, timeout: float, stdin: bytes | None = None
    ) -> ExecResult:
        # b"" marks "no nonce": argv children get DEVNULL so the runner child's
        # stdin read sees EOF instead of blocking on inherited host stdin.
        exe = sys.executable if argv and argv[0] == "python" else argv[0]
        return await self._execute(
            asyncio.create_subprocess_exec,
            [exe, *argv[1:]],
            cwd,
            timeout,
            stdin=stdin if stdin else b"",
        )

    async def _execute(
        self, spawn, argv: list[str], cwd: Path, timeout: float, stdin: bytes | None = None
    ) -> ExecResult:
        start = time.monotonic()
        # stdin=None -> inherit host streams (run(), legacy behavior);
        # b"" -> DEVNULL/EOF (argv child without a nonce);
        # non-empty bytes -> PIPE: deliver the payload, then close (EOF).
        stdin_kw: dict = {}
        if stdin == b"":
            stdin_kw["stdin"] = asyncio.subprocess.DEVNULL
        elif stdin:
            stdin_kw["stdin"] = asyncio.subprocess.PIPE
        proc = await spawn(
            *argv, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **stdin_kw
        )
        if stdin:
            await deliver_stdin(proc, stdin)
        try:
            out, err, timed_out = await bounded_communicate(proc, _OUTPUT_CAP, timeout)
        except asyncio.CancelledError:
            await kill_and_reap(proc)
            raise
        if timed_out:
            await kill_and_reap(proc)
            return ExecResult(exit_code=-1, timed_out=True)
        return ExecResult(
            stdout=out,
            stderr=err,
            exit_code=proc.returncode or 0,
            duration_s=time.monotonic() - start,
        )
