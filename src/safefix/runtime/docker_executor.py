"""Docker sandbox executor — the enforceable execution boundary.

Model-generated commands run ONLY inside a disposable container with:
non-root user, all capabilities dropped, no-new-privileges, no network,
CPU/memory/pids limits, wall-clock timeout, only the task workspace mounted,
no Docker socket, no host environment passed through, ``--rm`` cleanup.

If Docker is unavailable the executor raises ``SandboxUnavailableError`` —
it NEVER silently falls back to executing untrusted commands on the host.

Dependency installation is a separate, explicitly trusted preparation stage
(``run_trusted_prep``) with controlled network access; its commands come from
task configuration, not from the model.
"""

from __future__ import annotations

import asyncio
import inspect
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import BaseModel, Field

from safefix.runtime.executor import ExecResult, SandboxUnavailableError
from safefix.runtime.output import bounded_communicate, deliver_stdin, kill_and_reap

_OUTPUT_CAP = 1_000_000


class SandboxLimits(BaseModel):
    # Prepared sandbox image (root Dockerfile): python:3.12-slim + pytest + uid 1000.
    # Build once: docker build -t safefix-sandbox:latest .
    image: str = "safefix-sandbox:latest"
    memory: str = "512m"
    cpus: str = "1.0"
    pids_limit: int = Field(default=256, ge=1)
    user: str = "1000:1000"
    network: str = "none"
    workdir: str = "/work"


# Spawn receives (argv, timeout, stdin): stdin is a small bounded payload
# (the runner nonce) delivered over the container's stdin, or None.
SpawnFn = Callable[[list[str], float, bytes | None], Awaitable[ExecResult]]


async def _default_spawn(argv: list[str], timeout: float, stdin: bytes | None = None) -> ExecResult:
    start = time.monotonic()
    stdin_kw = {"stdin": asyncio.subprocess.PIPE} if stdin else {}
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **stdin_kw,
    )
    if stdin:
        await deliver_stdin(proc, stdin)
    # bounded streaming reads: host memory is capped regardless of output volume
    try:
        out, err, timed_out = await bounded_communicate(proc, _OUTPUT_CAP, timeout)
    except asyncio.CancelledError:
        await kill_and_reap(proc)
        raise
    if timed_out:
        await kill_and_reap(proc)
        return ExecResult(exit_code=-1, timed_out=True, duration_s=time.monotonic() - start)
    return ExecResult(
        stdout=out,
        stderr=err,
        exit_code=proc.returncode or 0,
        duration_s=time.monotonic() - start,
    )


async def _default_remove_container(cid: str) -> None:
    """Force-remove the container (killing the docker CLIENT is not enough:
    the daemon keeps the container running after client death)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            cid,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return
    await _wait_for_docker(proc, timeout=30)


async def _default_check() -> bool:
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "info",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    return await _wait_for_docker(proc, timeout=15)


async def _wait_for_docker(proc, timeout: float) -> bool:
    try:
        return await asyncio.wait_for(proc.wait(), timeout) == 0
    except TimeoutError:
        await kill_and_reap(proc)
        return False
    except asyncio.CancelledError:
        await kill_and_reap(proc)
        raise


class DockerExecutor:
    def __init__(
        self,
        limits: SandboxLimits | None = None,
        *,
        spawn: SpawnFn | None = None,
        check_available: Callable[[], bool | Awaitable[bool]] | None = None,
        remove_container: Callable[[str], Awaitable[None]] | None = None,
    ):
        self.limits = limits or SandboxLimits()
        self._spawn = spawn or _default_spawn
        self._check = check_available or _default_check
        self._remove = remove_container or _default_remove_container

    def _container_user(self, cwd: Path) -> str:
        """Match the workspace owner so the bind mount is writable, NEVER root.

        On Linux CI the workspace is owned by the runner uid (e.g. 1001); a fixed
        uid 1000 cannot write it. Windows stat reports uid 0 -> keep the default
        non-root user (Docker Desktop mounts are world-writable).
        """
        try:
            st = cwd.stat()
            uid, gid = st.st_uid, st.st_gid
        except OSError:
            return self.limits.user
        if uid == 0:
            return self.limits.user
        return f"{uid}:{gid}"

    def build_argv(
        self,
        command: str | list[str],
        cwd: Path,
        *,
        network: str | None = None,
        cidfile: Path | None = None,
        interactive: bool = False,
    ) -> list[str]:
        lim = self.limits
        mount = f"type=bind,src={cwd},dst={lim.workdir}"
        argv = [
            "docker",
            "run",
            *(("-i",) if interactive else ()),
            "--rm",
            # The sandbox image must be prepared before a repair is started.
            "--pull",
            "never",
            "--network",
            network or lim.network,
            "--user",
            self._container_user(cwd),
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            lim.memory,
            "--cpus",
            lim.cpus,
            "--pids-limit",
            str(lim.pids_limit),
            "--mount",
            mount,
            "-w",
            lim.workdir,
        ]
        if cidfile is not None:
            argv += ["--cidfile", str(cidfile)]
        argv += [lim.image, *(["sh", "-c", command] if isinstance(command, str) else command)]
        return argv

    async def _available(self) -> bool:
        result = self._check()
        if inspect.isawaitable(result):
            result = await result
        return bool(result)

    async def _execute(
        self,
        command: str | list[str],
        cwd: Path,
        timeout: float,
        network: str | None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        tmp_dir = Path(tempfile.mkdtemp(prefix="safefix-cid-"))
        cidfile = tmp_dir / "cid"
        try:
            result = await self._spawn(
                self.build_argv(
                    command, cwd, network=network, cidfile=cidfile, interactive=stdin is not None
                ),
                timeout,
                stdin,
            )
            if result.timed_out:
                await self._cleanup_container(cidfile)
            return result
        except asyncio.CancelledError:
            await self._cleanup_container(cidfile)
            raise
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    async def _cleanup_container(self, cidfile: Path) -> None:
        try:
            cid = cidfile.read_text(encoding="utf-8").strip()
        except OSError:
            return
        if cid:
            await self._remove(cid)

    async def run(self, command: str, *, cwd: Path, timeout: float) -> ExecResult:
        return await self._run_isolated(command, cwd, timeout)

    async def run_argv(
        self, argv: list[str], *, cwd: Path, timeout: float, stdin: bytes | None = None
    ) -> ExecResult:
        return await self._run_isolated(argv, cwd, timeout, stdin=stdin)

    async def _run_isolated(
        self, command: str | list[str], cwd: Path, timeout: float, stdin: bytes | None = None
    ) -> ExecResult:
        if not await self._available():
            raise SandboxUnavailableError(
                "Docker daemon is not reachable; refusing to execute untrusted commands on the host. "
                "Start Docker Desktop / the docker service, or run only deterministic mock tests."
            )
        return await self._execute(command, cwd, timeout, network=None, stdin=stdin)

    async def run_trusted_prep(self, command: str, *, cwd: Path, timeout: float) -> ExecResult:
        """Trusted preparation (e.g. pip install) with controlled network access.

        Commands here come from task configuration written by a human, never
        from the model. Still containerized with the same hardening.
        """
        if not await self._available():
            raise SandboxUnavailableError("Docker daemon is not reachable; trusted preparation refused.")
        return await self._execute(command, cwd, timeout, network="bridge")
