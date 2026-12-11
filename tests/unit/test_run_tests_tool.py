"""run_tests tool delegates to the execution backend (never direct host exec)."""

from pathlib import Path

from safefix.models import Action
from safefix.runtime.executor import ExecResult
from safefix.tools.registry import ToolContext, ToolRegistry
from safefix.tools.tests import RunTestsTool


class FakeExecutor:
    def __init__(self, result: ExecResult):
        self.result = result
        self.calls: list[dict] = []
        self.argv_calls: list[dict] = []

    async def run(self, command: str, *, cwd: Path, timeout: float) -> ExecResult:
        self.calls.append({"command": command, "cwd": cwd, "timeout": timeout})
        return self.result

    async def run_argv(
        self, argv: list[str], *, cwd: Path, timeout: float, stdin: bytes | None = None
    ) -> ExecResult:
        self.argv_calls.append({"argv": argv, "cwd": cwd, "timeout": timeout})
        return self.result


def ctx(tmp_path, executor):
    return ToolContext(workspace=tmp_path, executor=executor)


async def test_run_tests_success(tmp_path):
    ex = FakeExecutor(ExecResult(stdout="1 passed", stderr="", exit_code=0))
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(Action(tool="run_tests", args={"command": "pytest -q"}), ctx(tmp_path, ex))
    assert obs.ok and obs.exit_code == 0 and "1 passed" in obs.stdout
    assert (
        ex.calls == []
        and ex.argv_calls[0]["argv"] == ["python", "-m", "pytest", "-q"]
        and ex.argv_calls[0]["cwd"] == tmp_path
    )


async def test_run_tests_failure_maps_exit_code(tmp_path):
    ex = FakeExecutor(ExecResult(stdout="F", stderr="1 failed", exit_code=1))
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(Action(tool="run_tests", args={"command": "pytest"}), ctx(tmp_path, ex))
    assert not obs.ok and obs.exit_code == 1


async def test_run_tests_timeout_maps_error(tmp_path):
    ex = FakeExecutor(ExecResult(stdout="", stderr="", exit_code=-1, timed_out=True))
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(Action(tool="run_tests", args={"command": "pytest"}), ctx(tmp_path, ex))
    assert not obs.ok and obs.error == "timeout"


async def test_run_tests_empty_command_rejected(tmp_path):
    ex = FakeExecutor(ExecResult(exit_code=0))
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(Action(tool="run_tests", args={"command": "  "}), ctx(tmp_path, ex))
    assert not obs.ok and ex.calls == []


async def test_run_tests_without_executor_explicit_error(tmp_path):
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(Action(tool="run_tests", args={"command": "pytest"}), ctx(tmp_path, None))
    assert not obs.ok and "executor" in obs.error.lower()


class ArgvFakeExecutor:
    def __init__(self, result: ExecResult):
        self.result = result
        self.argv_calls: list[dict] = []
        self.shell_calls: list[dict] = []

    async def run(self, command: str, *, cwd: Path, timeout: float) -> ExecResult:
        self.shell_calls.append({"command": command, "cwd": cwd, "timeout": timeout})
        return self.result

    async def run_argv(
        self, argv: list[str], *, cwd: Path, timeout: float, stdin: bytes | None = None
    ) -> ExecResult:
        self.argv_calls.append({"argv": argv, "cwd": cwd, "timeout": timeout})
        return self.result


async def test_run_tests_pytest_args_uses_run_argv_without_shell(tmp_path):
    ex = ArgvFakeExecutor(ExecResult(stdout="2 passed", stderr="", exit_code=0))
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(
        Action(tool="run_tests", args={"pytest_args": ["-q", "-k", "test_truncate"]}),
        ctx(tmp_path, ex),
    )
    assert obs.ok and obs.exit_code == 0
    assert ex.shell_calls == []
    assert ex.argv_calls[0]["argv"] == ["python", "-m", "pytest", "-q", "-k", "test_truncate"]
    assert obs.content is None


async def test_run_tests_legacy_plain_pytest_command_routes_to_run_argv_with_migration_hint(tmp_path):
    ex = ArgvFakeExecutor(ExecResult(stdout="1 passed", stderr="", exit_code=0))
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(
        Action(tool="run_tests", args={"command": 'python -m pytest -q -k "truncate or rm"'}),
        ctx(tmp_path, ex),
    )
    assert obs.ok
    assert ex.shell_calls == []
    assert ex.argv_calls[0]["argv"] == ["python", "-m", "pytest", "-q", "-k", "truncate or rm"]
    assert obs.content and "pytest_args" in obs.content


async def test_run_tests_shell_command_does_not_enter_run_argv(tmp_path):
    ex = ArgvFakeExecutor(ExecResult(stdout="ok", stderr="", exit_code=0))
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(
        Action(tool="run_tests", args={"command": "echo ok && pytest -q"}),
        ctx(tmp_path, ex),
    )
    assert obs.ok
    assert ex.argv_calls == []
    assert ex.shell_calls[0]["command"] == "echo ok && pytest -q"
    assert obs.content and "pytest_args" in obs.content


async def test_run_tests_rejects_both_command_and_pytest_args(tmp_path):
    ex = ArgvFakeExecutor(ExecResult(exit_code=0))
    reg = ToolRegistry([RunTestsTool()])
    obs = await reg.dispatch(
        Action(tool="run_tests", args={"command": "pytest -q", "pytest_args": ["-q"]}),
        ctx(tmp_path, ex),
    )
    assert not obs.ok and ex.argv_calls == [] and ex.shell_calls == []


class ShellOnlyExecutor:
    def __init__(self, result: ExecResult):
        self.result = result
        self.calls: list[dict] = []

    async def run(self, command: str, *, cwd: Path, timeout: float) -> ExecResult:
        self.calls.append({"command": command, "cwd": cwd, "timeout": timeout})
        return self.result


async def test_run_tests_missing_run_argv_returns_explicit_error(tmp_path):
    ex = ShellOnlyExecutor(ExecResult(stdout="1 passed", stderr="", exit_code=0))
    reg = ToolRegistry([RunTestsTool()])
    for args in ({"pytest_args": ["-q"]}, {"command": "pytest -q"}):
        obs = await reg.dispatch(Action(tool="run_tests", args=args), ctx(tmp_path, ex))
        assert not obs.ok
        assert obs.error and "run_argv" in obs.error
    assert ex.calls == []


async def test_run_tests_unquoted_glob_routes_to_shell_while_quoted_stays_on_run_argv(tmp_path):
    ex = ArgvFakeExecutor(ExecResult(stdout="1 passed", stderr="", exit_code=0))
    reg = ToolRegistry([RunTestsTool()])

    obs_glob = await reg.dispatch(
        Action(tool="run_tests", args={"command": "pytest tests/test_*.py"}),
        ctx(tmp_path, ex),
    )
    assert obs_glob.ok
    assert len(ex.shell_calls) == 1 and ex.argv_calls == []

    obs_quoted = await reg.dispatch(
        Action(tool="run_tests", args={"command": "pytest 'tests/test_*.py'"}),
        ctx(tmp_path, ex),
    )
    assert obs_quoted.ok
    assert len(ex.argv_calls) == 1
    assert ex.argv_calls[0]["argv"] == ["python", "-m", "pytest", "tests/test_*.py"]

    obs_escaped = await reg.dispatch(
        Action(tool="run_tests", args={"command": r"pytest tests/test_\*.py"}),
        ctx(tmp_path, ex),
    )
    assert obs_escaped.ok
    assert len(ex.argv_calls) == 2
    assert ex.argv_calls[1]["argv"] == ["python", "-m", "pytest", "tests/test_*.py"]


async def test_run_tests_preserves_python3_and_routes_custom_interpreter_to_shell(tmp_path):
    ex = ArgvFakeExecutor(ExecResult(stdout="1 passed", stderr="", exit_code=0))
    reg = ToolRegistry([RunTestsTool()])

    obs_py3 = await reg.dispatch(
        Action(tool="run_tests", args={"command": "python3 -m pytest -q"}),
        ctx(tmp_path, ex),
    )
    assert obs_py3.ok
    assert ex.shell_calls == []
    assert ex.argv_calls[0]["argv"] == ["python3", "-m", "pytest", "-q"]

    obs_custom = await reg.dispatch(
        Action(tool="run_tests", args={"command": "/opt/venv/bin/python -m pytest -q"}),
        ctx(tmp_path, ex),
    )
    assert obs_custom.ok
    assert len(ex.shell_calls) == 1
    assert ex.shell_calls[0]["command"] == "/opt/venv/bin/python -m pytest -q"


async def test_local_trusted_executor_preserves_python3_in_run_argv(tmp_path, monkeypatch):
    from safefix.runtime.local_executor import LocalTrustedExecutor

    captured: list[list[str]] = []
    ex = LocalTrustedExecutor()

    async def fake_execute(spawn, argv, cwd, timeout, stdin=None):
        captured.append(list(argv))
        return ExecResult(stdout="", stderr="", exit_code=0)

    monkeypatch.setattr(ex, "_execute", fake_execute)
    await ex.run_argv(["python", "-m", "pytest", "-q"], cwd=tmp_path, timeout=10)
    await ex.run_argv(["python3", "-m", "pytest", "-q"], cwd=tmp_path, timeout=10)
    import sys

    assert captured[0][0] == sys.executable
    assert captured[1][0] == "python3"
