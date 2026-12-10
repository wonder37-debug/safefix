import json

import pytest

from safefix.repair import verifier
from safefix.runtime.evidence import UNAUTHENTICATED, sign
from safefix.runtime.executor import ExecResult


def _resign_evidence(result: ExecResult, nonce: bytes | None) -> ExecResult:
    """Re-emit the stub's evidence line like the real runner child would:
    HMAC-signed with the delivered nonce, or marked unauthenticated without one."""
    idx = result.stdout.find("SAFEFIX_PYTEST ")
    if idx < 0:
        return result
    marker, payload = "SAFEFIX_PYTEST ", result.stdout[idx + len("SAFEFIX_PYTEST ") :]
    mac = sign(nonce, payload.encode("utf-8")) if nonce else UNAUTHENTICATED
    return result.model_copy(update={"stdout": result.stdout[:idx] + marker + mac + " " + payload})


class RunnerStub:
    def __init__(self, result):
        self.result = result
        self.argv = []

    async def run(self, command, *, cwd, timeout):
        return self.result

    async def run_argv(self, argv, *, cwd, timeout, stdin=None):
        self.argv.append(argv)
        return _resign_evidence(self.result, stdin)


@pytest.mark.parametrize(
    ("result", "expected_detail"),
    [
        (ExecResult(stdout="2 passed", exit_code=0), "no authenticated runner evidence"),
        (
            ExecResult(
                stdout='SAFEFIX_PYTEST {"origin_ok":false,"passed":0,"failed":0,"errors":0}',
                exit_code=3,
            ),
            "pytest module origin",
        ),
        (
            ExecResult(
                stdout='SAFEFIX_PYTEST {"origin_ok":true,"passed":0,"failed":0,"errors":0}',
                exit_code=0,
            ),
            "zero tests executed",
        ),
        (
            ExecResult(
                stdout='SAFEFIX_PYTEST {"origin_ok":true,"passed":0,"failed":0,"errors":1}',
                exit_code=2,
            ),
            "collection or setup",
        ),
    ],
)
async def test_verifier_requires_structured_runner_evidence(tmp_path, monkeypatch, result, expected_detail):
    async def patch(*args):
        return b"candidate diff"

    async def changes(*args):
        return []

    monkeypatch.setattr(verifier, "candidate_patch", patch)
    monkeypatch.setattr(verifier, "changed_files", changes)
    executor = RunnerStub(result)
    report = await verifier.verify_patch(
        tmp_path,
        executor=executor,
        repro_command='pytest -k "red or green" tests/test_one.py',
        test_command="python -m pytest -q",
        eval_dir=None,
    )
    check = next(c for c in report.checks if c.name == "repro_passes")
    assert not check.passed
    assert expected_detail in check.detail
    assert executor.argv[0][:3] == ["python", "-I", "-c"]
    assert executor.argv[0][-3:] == ["-k", "red or green", "tests/test_one.py"]


async def test_trusted_runner_executes_selected_case_from_project(tmp_path):
    from safefix.repair.pytest_runner import run_pytest
    from safefix.runtime.local_executor import LocalTrustedExecutor

    (tmp_path / "subject.py").write_text("answer = 42\n", encoding="utf-8")
    (tmp_path / "test_subject.py").write_text(
        "from subject import answer\n\n"
        "def test_selected():\n    assert answer == 42\n\n"
        "def test_other():\n    assert False\n",
        encoding="utf-8",
    )
    result = await run_pytest(
        LocalTrustedExecutor(), "python -m pytest -q test_subject.py::test_selected", tmp_path
    )
    assert result.classification == "passed", result.detail
    assert result.passed == 1


async def test_custom_shell_test_command_is_reported_without_execution(tmp_path):
    from safefix.repair.pytest_runner import run_pytest

    executor = RunnerStub(ExecResult(stdout="1 passed", exit_code=0))
    result = await run_pytest(executor, "make test", tmp_path)
    assert result.classification == "unsupported_command"
    assert executor.argv == []


async def test_replay_must_execute_the_original_failing_case(tmp_path):
    from safefix.repair.pytest_runner import run_pytest
    from safefix.runtime.local_executor import LocalTrustedExecutor

    (tmp_path / "test_subject.py").write_text("def test_only_one():\n    assert True\n", encoding="utf-8")
    result = await run_pytest(
        LocalTrustedExecutor(), "pytest -q", tmp_path, required_nodes=["test_subject.py::test_fixed_case"]
    )
    assert result.classification != "passed"
    assert "original failing case did not pass" in result.detail


async def test_truncated_failure_list_is_runner_error(tmp_path):
    from safefix.repair.pytest_runner import run_pytest

    payload = json.dumps(
        {
            "origin_ok": True,
            "passed": 0,
            "failed": 3,
            "errors": 0,
            "failures": [["test_subject.py::test_a", "assert False"]],
        }
    )
    executor = RunnerStub(ExecResult(stdout="SAFEFIX_PYTEST " + payload, exit_code=1))
    result = await run_pytest(executor, "pytest -q", tmp_path)
    assert result.classification == "runner_error"
    assert "incomplete failure list" in result.detail


async def test_trusted_runner_imports_prepared_src_layout_after_runner(tmp_path):
    from safefix.repair.pytest_runner import run_pytest
    from safefix.runtime.local_executor import LocalTrustedExecutor

    installed = tmp_path / ".deps" / "src_layout_example"
    installed.mkdir(parents=True)
    (installed / "__init__.py").write_text("answer = 42\n", encoding="utf-8")
    (tmp_path / "pytest.py").write_text(
        "# Ordinary application module with a colliding name\n", encoding="utf-8"
    )
    (tmp_path / "test_subject.py").write_text(
        "from src_layout_example import answer\n\ndef test_answer():\n    assert answer == 42\n",
        encoding="utf-8",
    )
    result = await run_pytest(LocalTrustedExecutor(), "PYTHONPATH=.deps python -m pytest -q", tmp_path)
    assert result.classification == "passed", result.detail
    assert result.passed == 1
