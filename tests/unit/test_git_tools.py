"""git_status / git_diff tools: fixed argv host git on the isolated workspace.

These are trusted operations (no model-controlled shell string), run against the
disposable copy — never the user's original repository.
"""

import asyncio
import subprocess

import pytest

from safefix.models import Action
from safefix.repair.verifier import verify_patch
from safefix.runtime.executor import ExecResult
from safefix.tools import git as git_tools
from safefix.tools.git import GitDiffTool, GitStatusTool
from safefix.tools.registry import ToolContext, ToolRegistry


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "init")
    return tmp_path


async def dispatch(tool, ws):
    reg = ToolRegistry([GitStatusTool(), GitDiffTool()])
    return await reg.dispatch(Action(tool=tool, args={}), ToolContext(workspace=ws))


async def test_status_clean(repo):
    obs = await dispatch("git_status", repo)
    assert obs.ok and "clean" in obs.content.lower()


async def test_status_shows_modification(repo):
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    obs = await dispatch("git_status", repo)
    assert obs.ok and "app.py" in obs.content


async def test_diff_shows_change(repo):
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    obs = await dispatch("git_diff", repo)
    assert obs.ok and "-x = 1" in obs.content and "+x = 2" in obs.content


async def test_diff_empty_when_clean(repo):
    obs = await dispatch("git_diff", repo)
    assert obs.ok and obs.content.strip() == ""


async def test_not_a_repo_descriptive_error(tmp_path):
    obs = await dispatch("git_status", tmp_path)
    assert not obs.ok and obs.error


async def test_untracked_limit_is_a_failure_instead_of_partial_patch(repo, monkeypatch):
    (repo / "long-untracked-document.txt").write_bytes(b"new content\n")
    monkeypatch.setattr(git_tools, "_OUTPUT_CAP", 12)
    assert not (await dispatch("git_diff", repo)).ok
    with pytest.raises(RuntimeError, match="output cap"):
        await git_tools.untracked_files(repo)


async def test_untracked_git_failure_is_distinct_from_empty_list(repo):
    assert await git_tools.untracked_files(repo) == []
    with pytest.raises(RuntimeError, match="ls-files.*failed"):
        await git_tools.untracked_files(repo, git_dir=repo / "missing")


class GitProcess:
    def __init__(self, payload: bytes, *, stderr: bytes = b"", code: int = 0):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(payload)
        self.stderr.feed_data(stderr)
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = code

    async def wait(self):
        return self.returncode


async def test_untracked_incomplete_record_is_rejected(monkeypatch, tmp_path):
    async def spawn(*args, **kwargs):
        return GitProcess(b"complete.txt\0incomplete")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(RuntimeError, match="incomplete"):
        await git_tools.untracked_files(tmp_path)


@pytest.mark.parametrize(
    ("payload", "code", "cap", "detail"),
    [
        (b"M\0app.py", 0, 100, "incomplete NUL-delimited record"),
        (b"R100\0old.py\0", 0, 100, "incomplete R record"),
        (b"", 128, 100, "failed (exit 128)"),
        (b"M\0" + b"x" * 100 + b"\0", 0, 50, "exceeded output cap"),
    ],
)
async def test_incomplete_name_status_must_fail_verification(
    payload, code, cap, detail, monkeypatch, tmp_path
):
    async def spawn(*args, **kwargs):
        if "--name-status" in args:
            return GitProcess(payload, code=code)
        if "ls-files" in args:
            return GitProcess(b"")
        return GitProcess(b"diff --git a/app.py b/app.py\n")

    class PassingExecutor:
        async def run(self, command, *, cwd, timeout):
            return ExecResult(stdout="1 passed", exit_code=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(git_tools, "_OUTPUT_CAP", cap)
    report = await verify_patch(
        tmp_path, executor=PassingExecutor(), test_command="pytest", repro_command=None, eval_dir=None
    )
    assert not report.verified
    assert any(c.name == "candidate_metadata" and not c.passed and detail in c.detail for c in report.checks)


async def test_diff_rejects_combined_patch_over_cap(repo, monkeypatch):
    for name in ("draft.txt", "notes.txt"):
        (repo / name).write_bytes(b"new content\n")
    monkeypatch.setattr(git_tools, "_OUTPUT_CAP", 180)
    outcome = await dispatch("git_diff", repo)
    assert not outcome.ok
    assert "output cap" in outcome.error


async def test_new_path_export_error_does_not_deliver_partial_patch(tmp_path, monkeypatch):
    async def spawn(*args, **kwargs):
        if "ls-files" in args:
            return GitProcess(b"new.txt\0")
        if "--no-index" in args:
            return GitProcess(b"", stderr=b"Could not access new.txt", code=1)
        return GitProcess(b"diff --git a/app.py b/app.py\n")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    outcome = await dispatch("git_diff", tmp_path)
    assert not outcome.ok
    assert "Could not access new.txt" in outcome.error


async def test_patch_roundtrips_latin1_utf8_and_binary_bytes(repo):
    git(repo, "config", "core.autocrlf", "false")
    baseline = {"cafe.txt": b"caf\xe9 \xe0 midi\n", "data.bin": b"\x00base"}
    repaired = {"cafe.txt": b"un caf\xe9 \xe0 midi\n", "data.bin": b"\x00new", "中文.txt": "内容\n".encode()}
    for name, content in baseline.items():
        (repo / name).write_bytes(content)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "add baseline fixtures")
    for name, content in repaired.items():
        (repo / name).write_bytes(content)

    patch = await git_tools.candidate_patch(repo)
    replay = repo / "replay"
    git(repo, "clone", "-q", "--no-hardlinks", "-c", "core.autocrlf=false", ".", str(replay))
    apply = subprocess.run(["git", "apply", "-"], cwd=replay, input=patch, capture_output=True)
    assert apply.returncode == 0, apply.stderr.decode("utf-8", "replace")
    assert all((replay / name).read_bytes() == content for name, content in repaired.items())
