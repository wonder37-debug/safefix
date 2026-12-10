"""Bounded streaming reads for subprocess output.

``proc.communicate()`` buffers ALL output in host memory before any truncation,
so a chatty command can exhaust host RAM (container --memory does not constrain
the host Python process). These helpers drain the pipes continuously and retain
only the last ``cap`` bytes per stream (test summaries print last).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

_CHUNK = 65536
_TRUNC_MARKER = "\n...[output truncated]"
_REAP_TIMEOUT = 2.0
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamCapture:
    data: bytes
    truncated: bool

    def preview(self) -> str:
        return self.data.decode("utf-8", "replace") + (_TRUNC_MARKER if self.truncated else "")


async def _drain(stream, cap: int) -> StreamCapture:
    buf = bytearray()
    total = 0
    while True:
        chunk = await stream.read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        buf.extend(chunk)
        if len(buf) > cap:
            del buf[: len(buf) - cap]  # keep the tail, discard the rest
    return StreamCapture(bytes(buf), total > cap)


async def capture_output(proc, cap: int, timeout: float) -> tuple[StreamCapture, StreamCapture] | None:
    """Capture raw streams with explicit completeness, or None on deadline.

    On timeout the streams are abandoned; the CALLER must kill the process
    (and, for Docker, force-remove the container).
    """
    try:
        out, err, _ = await asyncio.wait_for(
            asyncio.gather(_drain(proc.stdout, cap), _drain(proc.stderr, cap), proc.wait()), timeout
        )
    except TimeoutError:
        return None
    return out, err


async def bounded_communicate(proc, cap: int, timeout: float) -> tuple[str, str, bool]:
    """Return human-readable stdout/stderr tails and a timeout flag."""
    captured = await capture_output(proc, cap, timeout)
    if captured is None:
        return "", "", True
    out, err = captured
    return out.preview(), err.preview(), False


async def deliver_stdin(proc, stdin: bytes) -> None:
    """Write a small bounded payload to the child's stdin pipe, then close it (EOF).

    Called BEFORE output capture: the payload is a 32-byte nonce, far below any
    pipe buffer size, and the runner child reads stdin before running pytest,
    so write+close cannot deadlock and never blocks on the child.
    """
    writer = proc.stdin
    if writer is None:
        return
    try:
        writer.write(stdin)
        await writer.drain()
    except OSError:
        pass  # child may have exited before reading; the outcome comes from the streams
    finally:
        writer.close()


async def kill_and_reap(proc) -> None:
    """Terminate a running child and bound the wait for asyncio to reap it."""
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass  # The child exited between the returncode check and kill.
    try:
        await asyncio.wait_for(proc.wait(), _REAP_TIMEOUT)
    except TimeoutError:
        _LOG.warning("Subprocess did not finish cleanup within %.1f seconds", _REAP_TIMEOUT)
