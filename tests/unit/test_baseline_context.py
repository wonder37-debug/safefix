"""First request receives bounded baseline evidence and runs own their artifacts."""

import json
from contextlib import contextmanager

import pytest

from safefix.llm.base import LLMResponse
from safefix.repair import workflow
from safefix.repair.workflow import RepairTask, run_repair
from safefix.runtime.evidence import UNAUTHENTICATED, sign
from safefix.runtime.executor import ExecResult
from safefix.runtime.workspace import Workspace
from safefix.security.approval import AutoDenyGateway

FINISH = '```action\n{"tool": "finish", "args": {}}\n```'


class Provider:
    def __init__(self):
        self.requests = []

    async def complete(self, messages):
        self.requests.append([(message.role, message.content) for message in messages])
        return LLMResponse(text=FINISH)


class Baseline:
    """Stub trusted-pytest executor adapted to the CURRENT evidence contract.

    run_argv carries the required-nodeids JSON at argv[4] and the per-run HMAC
    nonce over stdin (safefix.runtime.evidence protocol); the stub re-signs its
    evidence line exactly like the real runner child would.
    """

    def __init__(self, *, nodeid, failure, exit_code=1, errors=0):
        self.exit_code = exit_code
        self.data = {
            "origin_ok": True,
            "passed": int(exit_code == 0 and not errors),
            "failed": int(exit_code == 1 and not errors),
            "errors": errors,
            "failures": [[nodeid, failure]] if exit_code == 1 and not errors else [],
        }

    async def run(self, command, *, cwd, timeout):
        raise AssertionError("no shell command expected")

    async def run_argv(self, argv, *, cwd, timeout, stdin=None):
        # argv[4] is the required-nodeids JSON injected by run_pytest.
        self.required_nodes = json.loads(argv[4])
        payload = json.dumps(self.data)
        mac = sign(stdin, payload.encode("utf-8")) if stdin else UNAUTHENTICATED
        return ExecResult(stdout="SAFEFIX_PYTEST " + mac + " " + payload, exit_code=self.exit_code)


@pytest.fixture
def isolated(monkeypatch):
    @contextmanager
    def pair(repo, *, dest):
        src = Workspace(dest / "agent", "fixed-base", repo)
        src.path.mkdir()
        (src.path / "example.py").write_text("# example source\n", encoding="utf-8")
        yield src, Workspace(dest / "verify", "fixed-base", repo)

    async def candidate(*args):
        return b""

    monkeypatch.setattr(workflow, "prepare_workspace_pair", pair)
    monkeypatch.setattr(workflow, "candidate_patch", candidate)


async def repair(report, provider, baseline, **options):
    return await run_repair(
        RepairTask(repo="fixture", issue="第一页漏了前两项", **options),
        provider=provider,
        executor=baseline,
        approval=AutoDenyGateway(),
        report_dir=report,
    )


async def test_first_request_contains_only_this_runs_redacted_bounded_evidence(
    tmp_path, isolated, monkeypatch
):
    secret_marker = "synthetic-fixture-not-a-credential"
    monkeypatch.setenv("API_KEY", secret_marker)
    provider = Provider()
    command = "pytest -q tests/test_page.py"
    first = await repair(
        tmp_path / "first",
        provider,
        Baseline(
            nodeid="tests/test_page.py::test_first_page", failure=f"assert {secret_marker} " + "高" * 3000
        ),
        repro_command=command,
    )
    await repair(
        tmp_path / "second", provider, Baseline(nodeid="test_other.py::test_other", failure="assert 2 == 1")
    )

    system, user = provider.requests[0]
    assert system[0] == "system" and "test_first_page" not in system[1]
    assert user[0] == "user"
    assert command in user[1]
    assert "tests/test_page.py::test_first_page" in user[1]
    assert "[REDACTED]" in user[1] and secret_marker not in user[1]
    assert len(user[1].encode("utf-8")) <= 2200
    assert "test_other.py::test_other" in provider.requests[1][1][1]
    assert "test_first_page" not in provider.requests[1][1][1]
    assert first.repro_before.failed_nodeids == ["tests/test_page.py::test_first_page"]


@pytest.mark.parametrize(
    ("exit_code", "errors", "reason"), [(0, 0, "not_reproducible"), (2, 1, "baseline_runner_error")]
)
async def test_unusable_baseline_never_calls_provider(tmp_path, isolated, exit_code, errors, reason):
    provider = Provider()
    result = await repair(
        tmp_path / "run",
        provider,
        Baseline(nodeid="unused", failure="unused", exit_code=exit_code, errors=errors),
    )
    assert result.halt_reason == reason
    assert result.total_duration_s >= result.duration_s >= 0
    assert not provider.requests


async def test_explicit_report_directory_cannot_reuse_previous_run(tmp_path, isolated):
    report = tmp_path / "previous"
    report.mkdir()
    old = report / "outcome.json"
    old.write_text('{"status":"verified"}', encoding="utf-8")
    provider = Provider()
    with pytest.raises(FileExistsError):
        await repair(report, provider, Baseline(nodeid="test.py::test_old", failure="assert False"))
    assert old.read_text(encoding="utf-8") == '{"status":"verified"}'
    assert not provider.requests
