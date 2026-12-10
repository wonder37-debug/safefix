"""Disposable workspace: clone isolation, base commit recording, cleanup."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from safefix.runtime import workspace
from safefix.runtime.workspace import WorkspaceError, cleanup_workspace, prepare_workspace


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def git_out(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source_repo(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "T")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    return repo


def test_prepare_clones_and_records_base_commit(source_repo, tmp_path):
    ws = prepare_workspace(str(source_repo), dest=tmp_path / "ws")
    try:
        assert ws.base_commit
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=source_repo, capture_output=True, text=True, check=True
        ).stdout.strip()
        assert ws.base_commit == head
        assert (ws.path / "app.py").exists()
    finally:
        cleanup_workspace(ws)


def test_workspace_is_isolated_from_source(source_repo, tmp_path):
    ws = prepare_workspace(str(source_repo), dest=tmp_path / "ws")
    try:
        (ws.path / "app.py").write_text("x = 999\n", encoding="utf-8")
        assert (source_repo / "app.py").read_text(encoding="utf-8") == "x = 1\n"
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=source_repo, capture_output=True, text=True, check=True
        ).stdout
        assert status.strip() == ""
    finally:
        cleanup_workspace(ws)


def test_cleanup_removes_workspace(source_repo, tmp_path):
    ws = prepare_workspace(str(source_repo), dest=tmp_path / "ws")
    cleanup_workspace(ws)
    assert not ws.path.exists()


def test_non_repo_directory_rejected(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(WorkspaceError):
        prepare_workspace(str(plain), dest=tmp_path / "ws")


def test_pair_pins_source_once_before_handing_off_copies(source_repo, tmp_path, monkeypatch):
    dest = tmp_path / "repair"
    clone = workspace._git
    source_reads = []
    handed_off = set()
    base_commit = clone(source_repo, "rev-parse", "HEAD")

    def moving_source(cwd, *args):
        if args[0] != "clone":
            return clone(cwd, *args)
        source, target = map(Path, args[-2:])
        assert source not in handed_off, "Git must not clone a directory handed to the sandbox"
        result = clone(cwd, *args)
        if source == source_repo:
            source_reads.append(target)
            if len(source_reads) == 1:
                (source_repo / "app.py").write_text("x = 2\n", encoding="utf-8")
                git(source_repo, "commit", "-qam", "concurrent source update")
        return result

    def handoff(path):
        assert (dest / "agent" / ".git").is_dir()
        assert (dest / "verify" / ".git").is_dir()
        handed_off.add(path)

    monkeypatch.setattr(workspace, "_git", moving_source)
    monkeypatch.setattr(workspace, "_ensure_container_writable", handoff)

    with workspace.prepare_workspace_pair(str(source_repo), dest=dest) as (agent, verifier):
        assert len(source_reads) == 1
        assert agent.base_commit == verifier.base_commit == base_commit
        assert handed_off == {agent.path, verifier.path}
        assert agent.git_dir != verifier.git_dir
        assert agent.git_dir.is_dir() and verifier.git_dir.is_dir()
        for copy in (agent, verifier):
            assert clone(copy.path, "rev-parse", "HEAD") == base_commit
        (agent.path / "app.py").write_text("x = 999\n", encoding="utf-8")
        assert (verifier.path / "app.py").read_text(encoding="utf-8") == "x = 1\n"
        assert (source_repo / "app.py").read_text(encoding="utf-8") == "x = 2\n"
        assert clone(source_repo, "status", "--porcelain") == ""

    assert not agent.path.exists() and not verifier.path.exists()
    assert not agent.git_dir.parent.exists() and not verifier.git_dir.parent.exists()
    assert not source_reads[0].exists()


def test_pair_from_url_source_pins_base_and_copies_are_git_functional(source_repo, tmp_path):
    """URL source (remote-branch semantics): one shallow seed pins the base; copies stay functional.

    ``file://`` takes exactly the same URL branch of ``_clone`` as ``https://`` would
    (``--depth 1`` seed, then two ``--local`` clones of a SHALLOW repository) without
    needing network access.
    """
    (source_repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    git(source_repo, "commit", "-qam", "second")
    head = git_out(source_repo, "rev-parse", "HEAD")
    patch = tmp_path / "bump.diff"
    patch.write_text("--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 2\n+x = 3\n", encoding="utf-8")

    with workspace.prepare_workspace_pair(source_repo.as_uri(), dest=tmp_path / "repair") as (
        agent,
        verifier,
    ):
        assert agent.base_commit == verifier.base_commit == head
        for copy in (agent, verifier):
            assert git_out(copy.path, "rev-parse", "HEAD") == head
            assert (copy.path / "app.py").read_text(encoding="utf-8") == "x = 2\n"
            clean = subprocess.run(["git", "diff", "HEAD"], cwd=copy.path, capture_output=True, text=True)
            assert clean.returncode == 0 and clean.stdout == "", clean.stderr
            applies = subprocess.run(
                ["git", "apply", "--check", str(patch)], cwd=copy.path, capture_output=True, text=True
            )
            assert applies.returncode == 0, applies.stderr
            frozen = subprocess.run(
                ["git", "--git-dir", str(copy.git_dir), "--work-tree", str(copy.path), "diff", "HEAD"],
                cwd=copy.path,
                capture_output=True,
                text=True,
            )
            assert frozen.returncode == 0 and frozen.stdout == "", frozen.stderr

    assert git_out(source_repo, "rev-parse", "HEAD") == head
    assert git_out(source_repo, "status", "--porcelain") == ""


def test_pair_cleans_seed_first_copy_and_snapshots_if_verifier_clone_fails(
    source_repo, tmp_path, monkeypatch
):
    dest = tmp_path / "repair"
    clone = workspace._git
    snapshot = workspace._snapshot_git_dir
    snapshots = []

    def fail_verifier_clone(cwd, *args):
        if args[0] == "clone":
            target = Path(args[-1])
            if target.name == "verify":
                target.mkdir()
                (target / "partial").touch()
                raise WorkspaceError("verifier clone failed")
        return clone(cwd, *args)

    def record_snapshot(path):
        result = snapshot(path)
        snapshots.append(result.parent)
        return result

    monkeypatch.setattr(workspace, "_git", fail_verifier_clone)
    monkeypatch.setattr(workspace, "_snapshot_git_dir", record_snapshot)
    with pytest.raises(WorkspaceError, match="verifier clone failed"):
        with workspace.prepare_workspace_pair(str(source_repo), dest=dest):
            pytest.fail("incomplete workspace pair was yielded")
    assert all(not path.exists() for path in snapshots)
    assert not dest.exists() or not list(dest.iterdir())


@pytest.mark.skipif(
    sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="non-root ownership proof requires a root Linux host",
)
def test_root_pair_is_writable_by_sandbox_uid(source_repo, tmp_path):
    with workspace.prepare_workspace_pair(str(source_repo), dest=tmp_path / "repair") as copies:
        assert copies[0].base_commit == copies[1].base_commit
        for copy in copies:
            assert copy.git_dir.stat().st_uid == 0
            subprocess.run(
                [sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('x = 3\\n')"],
                cwd=copy.path,
                user=1000,
                group=1000,
                extra_groups=[],
                check=True,
                capture_output=True,
            )
            assert (copy.path / "app.py").read_text(encoding="utf-8") == "x = 3\n"
        assert (source_repo / "app.py").stat().st_uid == 0
        assert (source_repo / "app.py").read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.parametrize("filemode", ["true", "false"])
def test_snapshot_preserves_detected_filemode(source_repo, tmp_path, monkeypatch, filemode):
    clone = workspace._git
    dest = tmp_path / "ws"

    def clone_with_filemode(cwd, *args):
        result = clone(cwd, *args)
        if args[0] == "clone":
            clone(dest, "config", "core.filemode", filemode)
        return result

    monkeypatch.setattr(workspace, "_git", clone_with_filemode)
    ws = prepare_workspace(str(source_repo), dest=dest)
    try:
        assert clone(None, "--git-dir", str(ws.git_dir), "config", "core.filemode") == filemode
    finally:
        cleanup_workspace(ws)


@pytest.mark.skipif(os.name != "posix", reason="executable bit replay requires a POSIX filesystem")
async def test_mode_only_patch_replays_on_independent_base(source_repo, tmp_path):
    if workspace._git(source_repo, "config", "core.filemode") != "true":
        pytest.skip("Git did not detect executable bit support on this filesystem")
    with workspace.prepare_workspace_pair(str(source_repo), dest=tmp_path / "repair") as (agent, verifier):
        script = agent.path / "app.py"
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        diff = subprocess.run(
            [
                "git",
                "--git-dir",
                str(agent.git_dir),
                "--work-tree",
                str(agent.path),
                "diff",
                "HEAD",
                "--binary",
            ],
            cwd=agent.path,
            check=True,
            capture_output=True,
        ).stdout
        assert b"old mode 100644\nnew mode 100755" in diff
        patch = tmp_path / "mode.diff"
        patch.write_bytes(diff)
        assert await workspace.apply_exported_patch(verifier, patch) is None
        verified_script = verifier.path / "app.py"
        assert verified_script.read_bytes() == script.read_bytes()
        assert verified_script.stat().st_mode & stat.S_IXUSR
        assert not (source_repo / "app.py").stat().st_mode & stat.S_IXUSR
