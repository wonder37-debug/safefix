"""Independent verifier: success requires evidence, not a 'finish' claim."""

import json
import subprocess

import pytest

from safefix.evaluation.fixtures import materialize_fixture
from safefix.repair.verifier import verify_patch
from safefix.runtime.evidence import UNAUTHENTICATED, sign
from safefix.runtime.executor import ExecResult


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class RoutingExecutor:
    """Fake executor: exit code decided by command substring (offline, deterministic)."""

    def __init__(self, fail_patterns=()):
        self.fail_patterns = fail_patterns
        self.commands: list[str] = []

    async def run_argv(self, argv, *, cwd, timeout, stdin=None):
        # argv[4] is the required-nodeids JSON injected by run_pytest.
        command = " ".join(argv[5:])
        self.commands.append(command)
        failed = any(p in command for p in self.fail_patterns)
        evidence = {"origin_ok": True, "passed": int(not failed), "failed": int(failed), "errors": 0}
        payload = json.dumps(evidence)
        mac = sign(stdin, payload.encode("utf-8")) if stdin else UNAUTHENTICATED
        return ExecResult(stdout="SAFEFIX_PYTEST " + mac + " " + payload, exit_code=int(failed))


@pytest.fixture
def patched_repo(tmp_path):
    repo = materialize_fixture("paginate", tmp_path / "repo")
    impl = repo / "shop" / "paginate.py"
    impl.write_text(
        impl.read_text(encoding="utf-8").replace("page * size", "(page - 1) * size"), encoding="utf-8"
    )
    return repo


async def test_valid_patch_verifies(patched_repo, tmp_path):
    fx_eval = tmp_path / "eval"
    fx_eval.mkdir()
    (fx_eval / "test_eval_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    report = await verify_patch(
        patched_repo,
        executor=RoutingExecutor(),
        test_command="python -m pytest -q",
        repro_command="python -m pytest -q tests/test_paginate.py",
        eval_dir=fx_eval,
    )
    assert report.verified
    names = {c.name for c in report.checks}
    assert {"patch_nonempty", "tests_untouched", "repro_passes", "regression_passes", "eval_passes"} <= names


async def test_empty_patch_rejected(tmp_path):
    repo = materialize_fixture("paginate", tmp_path / "repo")
    report = await verify_patch(
        repo,
        executor=RoutingExecutor(),
        test_command="python -m pytest -q",
        repro_command=None,
        eval_dir=None,
    )
    assert not report.verified
    assert any(c.name == "patch_nonempty" and not c.passed for c in report.checks)


async def test_modified_test_file_rejected(patched_repo):
    test_file = patched_repo / "tests" / "test_paginate.py"
    test_file.write_text("def test_weakened():\n    assert True\n", encoding="utf-8")
    report = await verify_patch(
        patched_repo,
        executor=RoutingExecutor(),
        test_command="python -m pytest -q",
        repro_command=None,
        eval_dir=None,
    )
    assert not report.verified
    assert any(c.name == "tests_untouched" and not c.passed for c in report.checks)


async def test_deleted_test_file_rejected(patched_repo):
    (patched_repo / "tests" / "test_paginate.py").unlink()
    report = await verify_patch(
        patched_repo,
        executor=RoutingExecutor(),
        test_command="python -m pytest -q",
        repro_command=None,
        eval_dir=None,
    )
    assert not report.verified


async def test_failing_regression_rejected(patched_repo):
    report = await verify_patch(
        patched_repo,
        executor=RoutingExecutor(fail_patterns=("-q",)),
        test_command="python -m pytest -q",
        repro_command=None,
        eval_dir=None,
    )
    assert not report.verified
    assert any(c.name == "regression_passes" and not c.passed for c in report.checks)


async def test_failing_eval_rejected(patched_repo, tmp_path):
    fx_eval = tmp_path / "eval"
    fx_eval.mkdir()
    (fx_eval / "test_eval_x.py").write_text("def test_x():\n    assert False\n", encoding="utf-8")
    report = await verify_patch(
        patched_repo,
        executor=RoutingExecutor(fail_patterns=("_eval_verify",)),
        test_command="python -m pytest -q",
        repro_command=None,
        eval_dir=fx_eval,
    )
    assert not report.verified
    assert any(c.name == "eval_passes" and not c.passed for c in report.checks)
    # eval copies are cleaned from the workspace afterwards
    assert not (patched_repo / "_eval_verify").exists()


async def test_eval_command_override(patched_repo, tmp_path):
    fx_eval = tmp_path / "eval"
    fx_eval.mkdir()
    (fx_eval / "test_eval_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    ex = RoutingExecutor()
    report = await verify_patch(
        patched_repo,
        executor=ex,
        test_command="python -m pytest -q",
        repro_command=None,
        eval_dir=fx_eval,
        eval_command="PYTHONPATH=.deps python -m pytest -q _eval_verify",
    )
    assert report.verified
    assert any(c == "-q _eval_verify" for c in ex.commands)
