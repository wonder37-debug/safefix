"""git_status / git_diff — hardened fixed-argv git calls on the disposable workspace.

No model-controlled shell string is involved: argv is constant, only the cwd is
the isolated task copy. Host git is a product dependency (repository management),
not an untrusted-execution path.

Hardening: repository config can name EXECUTABLE commands
(core.fsmonitor hooks, diff.external/textconv drivers, hooksPath). Even though
apply_patch now refuses .git writes, a cloned target repo may already carry such
config. Every host git invocation therefore overrides the executable repo-config
keys (fsmonitor off, hooksPath neutralized) and diff calls use --no-ext-diff
--no-textconv. System/global config are host-admin controlled (not writable by
the target repo) and stay active so newline behavior remains consistent.
Output reads are bounded (host memory).
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path, PurePosixPath

from pydantic import BaseModel

from safefix.models import Observation
from safefix.runtime.output import StreamCapture, capture_output, kill_and_reap
from safefix.tools.registry import ToolContext

_OUTPUT_CAP = 1_000_000

# Applied to EVERY host git call (prepended before the subcommand).
GIT_HARDEN_ARGS = [
    "-c",
    "core.fsmonitor=false",
    "-c",
    f"core.hooksPath={os.devnull}",
    "--no-optional-locks",
]
GIT_HARDEN_ENV = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",
}
# Extra flags for any diff-producing call (external drivers execute commands).
DIFF_SAFE_ARGS = ["--no-ext-diff", "--no-textconv", "--no-color"]
_PATCH_ARGS = ["--binary", "--src-prefix=a/", "--dst-prefix=b/", *DIFF_SAFE_ARGS]
_CHANGE_STATUS = re.compile(rb"(?:[ADTU]|M[0-9]{0,3}|[RC][0-9]{1,3})")


class GitArgs(BaseModel):
    pass


class GitOutputError(RuntimeError):
    """Git could not supply a complete change list or patch."""


async def _capture_git(
    workspace: Path, *args: str, git_dir: Path | None = None
) -> tuple[int, StreamCapture, StreamCapture]:
    prefix = []
    if git_dir is not None:
        # frozen sanitized metadata: container cannot influence config/HEAD/index
        prefix = ["--git-dir", str(git_dir), "--work-tree", str(workspace)]
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *prefix,
            *GIT_HARDEN_ARGS,
            *args,
            cwd=workspace,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=GIT_HARDEN_ENV,
        )
    except OSError as exc:
        raise GitOutputError(f"could not start git: {exc}") from exc
    try:
        captured = await capture_output(proc, _OUTPUT_CAP, 30)
    except asyncio.CancelledError:
        await kill_and_reap(proc)
        raise
    if captured is None:
        await kill_and_reap(proc)
        raise GitOutputError("git command timed out")
    out, err = captured
    return proc.returncode or 0, out, err


async def _git(workspace: Path, *args: str, git_dir: Path | None = None) -> tuple[int, str, str]:
    """Capture a human-readable preview for callers that only need diagnostics."""
    try:
        rc, out, err = await _capture_git(workspace, *args, git_dir=git_dir)
    except GitOutputError as exc:
        return -1, "", str(exc)
    return rc, out.preview(), err.preview()


async def _complete_stdout(
    workspace: Path,
    operation: str,
    *args: str,
    git_dir: Path | None,
    new_file: bool = False,
) -> bytes:
    rc, out, err = await _capture_git(workspace, *args, git_dir=git_dir)
    if out.truncated or err.truncated:
        raise GitOutputError(f"{operation} exceeded output cap; refusing truncated output")
    if new_file:
        # For a successful --no-index diff against /dev/null, Git returns 1 and
        # produces a patch even for empty files. Error exits can also return 1.
        ok = rc == 1 and bool(out.data) and not err.data
    else:
        ok = rc == 0
    if not ok:
        detail = err.preview().strip() or "no complete output"
        raise GitOutputError(f"{operation} failed (exit {rc}): {detail}")
    return out.data


class GitStatusTool:
    name = "git_status"
    args_model = GitArgs
    description = "Show working-tree status (porcelain) of the task workspace."

    async def execute(self, args: GitArgs, ctx: ToolContext) -> Observation:
        rc, out, err = await _git(ctx.workspace, "status", "--porcelain", git_dir=ctx.git_dir)
        if rc != 0:
            return Observation(ok=False, error=err.strip() or f"git status failed (exit {rc})")
        return Observation(ok=True, content=out.strip() or "clean (no changes)")


class GitDiffTool:
    name = "git_diff"
    args_model = GitArgs
    description = "Show the full candidate change vs HEAD (tracked + new files)."

    async def execute(self, args: GitArgs, ctx: ToolContext) -> Observation:
        rc, out, err = await full_candidate_diff(ctx.workspace, ctx.git_dir)
        if rc != 0:
            return Observation(ok=False, error=err.strip() or f"git diff failed (exit {rc})")
        return Observation(ok=True, content=out)


# Harness-controlled exclusions for untracked enumeration. Deliberately NOT the
# workspace .gitignore / info/exclude: the agent can edit those to hide protected
# files. Tool artifacts are excluded by fixed rules instead.
_UNTRACKED_SKIP_DIRS = {
    ".git",
    ".deps",
    "__pycache__",
    ".safefix-memory",
    "_eval_verify",
    ".pytest_cache",
    ".ruff_cache",
}


def _nul_fields(raw: bytes, operation: str) -> list[bytes]:
    if not raw:
        return []
    fields = raw.split(b"\0")
    if fields[-1] or not all(fields[:-1]):
        raise GitOutputError(f"{operation} returned an incomplete NUL-delimited record")
    return fields[:-1]


def _decode_path(raw: bytes, operation: str) -> str:
    try:
        path = os.fsdecode(raw)
    except UnicodeDecodeError as exc:
        raise GitOutputError(f"{operation} returned an undecodable path") from exc
    posix = PurePosixPath(path)
    if posix.is_absolute() or not posix.parts or ".." in posix.parts:
        raise GitOutputError(f"{operation} returned an invalid path: {path!r}")
    return path


async def untracked_files(workspace: Path, git_dir: Path | None = None) -> list[str]:
    """All untracked files, filtered by HARNESS rules (not workspace ignore rules).

    Uses -z (NUL-separated RAW paths): default output quotes/escapes non-ASCII
    names, which would corrupt paths. Never strip() paths.
    """
    operation = "git ls-files --others"
    raw = await _complete_stdout(workspace, operation, "ls-files", "--others", "-z", git_dir=git_dir)
    result = []
    for field in _nul_fields(raw, operation):
        rel = _decode_path(field, operation)
        parts = PurePosixPath(rel).parts
        if any(p in _UNTRACKED_SKIP_DIRS for p in parts) or rel.endswith(".pyc"):
            continue
        result.append(rel)
    return result


async def changed_files(workspace: Path, git_dir: Path | None = None) -> list[tuple[str, tuple[str, ...]]]:
    """Return complete Git status records, including both paths for copies and renames."""
    operation = "git diff --name-status"
    raw = await _complete_stdout(
        workspace, operation, "diff", "HEAD", "--name-status", "-z", *DIFF_SAFE_ARGS, git_dir=git_dir
    )
    fields = _nul_fields(raw, operation)
    changes: list[tuple[str, tuple[str, ...]]] = []
    i = 0
    while i < len(fields):
        token = fields[i]
        if not _CHANGE_STATUS.fullmatch(token):
            raise GitOutputError(f"{operation} returned an invalid status: {token!r}")
        status = chr(token[0])
        path_count = 2 if status in ("R", "C") else 1
        paths = fields[i + 1 : i + 1 + path_count]
        if len(paths) != path_count:
            raise GitOutputError(f"{operation} returned an incomplete {status} record")
        changes.append((status, tuple(_decode_path(path, operation) for path in paths)))
        i += 1 + path_count
    changes.extend(("A", (path,)) for path in await untracked_files(workspace, git_dir))
    return changes


async def candidate_patch(workspace: Path, git_dir: Path | None = None) -> bytes:
    """Complete candidate change vs the FROZEN base: tracked diff + new-file diffs.

    Deliberately avoids `git add` (which would execute repo-configured clean/smudge
    filter drivers on the host). Untracked files are diffed with --no-index.
    A truncated diff is NEVER delivered as a patch: explicit
    failure instead of a silently incomplete candidate.
    """
    tracked = await _complete_stdout(
        workspace, "tracked candidate diff", "diff", "HEAD", *_PATCH_ARGS, git_dir=git_dir
    )
    patch = bytearray(tracked)
    for rel in await untracked_files(workspace, git_dir):
        addition = await _complete_stdout(
            workspace,
            f"new-file diff for {rel!r}",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.safecrlf=false",
            "diff",
            "--no-index",
            *_PATCH_ARGS,
            "--",
            "/dev/null",
            rel,
            git_dir=git_dir,
            new_file=True,
        )
        if len(patch) + len(addition) > _OUTPUT_CAP:
            raise GitOutputError("combined candidate diff exceeded output cap; refusing truncated patch")
        patch.extend(addition)
    return bytes(patch)


async def full_candidate_diff(workspace: Path, git_dir: Path | None = None) -> tuple[int, str, str]:
    """Human-readable candidate preview. Exporters must use candidate_patch()."""
    try:
        patch = await candidate_patch(workspace, git_dir)
    except GitOutputError as exc:
        return -1, "", str(exc)
    return 0, patch.decode("utf-8", "replace"), ""
