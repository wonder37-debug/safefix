"""End-to-end repair workflow (offline, deterministic mock LLM + trusted local executor).

Demonstrates the REAL product workflow on a genuine bug fixture:
tests fail at base -> source patch -> tests pass -> independent verification ->
git diff produced -> original repository untouched. The LLM is scripted (no
network); a live-model run is a separate, explicitly labelled integration test.
"""

import json
import subprocess

import pytest
from local_executor import TrustedLocalExecutor

from safefix.agent.state import Budgets
from safefix.evaluation.fixtures import load_fixture, materialize_fixture
from safefix.llm.mock import ScriptedMock
from safefix.repair.workflow import RepairTask, run_repair
from safefix.security.approval import AutoApproveGateway

FIX_DIFF = (
    "--- a/shop/paginate.py\n"
    "+++ b/shop/paginate.py\n"
    "@@ -5,3 +5,3 @@\n"
    '     """Return the ``page``-th (1-based) slice of ``items`` with ``size`` per page."""\n'
    "-    start = page * size\n"
    "+    start = (page - 1) * size\n"
    "     return items[start : start + size]\n"
)


def action(tool, args):
    return "```action\n" + json.dumps({"tool": tool, "args": args}) + "\n```"


def make_responses():
    return [
        action("run_tests", {"command": "python -m pytest -q tests/test_paginate.py"}),
        action("read_file", {"path": "shop/paginate.py"}),
        action("apply_patch", {"diff": FIX_DIFF}),
        action("run_tests", {"command": "python -m pytest -q"}),
        action("finish", {}),
    ]


async def test_full_repair_verified(tmp_path):
    source = materialize_fixture("paginate", tmp_path / "source")
    fx = load_fixture("paginate")
    report_dir = tmp_path / "report"
    executor = TrustedLocalExecutor()

    outcome = await run_repair(
        RepairTask(
            repo=str(source),
            issue=fx.meta["issue"],
            test_command=fx.meta["test_command"],
            repro_command=fx.meta["repro_command"],
            eval_dir=fx.eval_dir,
            budgets=Budgets(max_llm_calls=12),
        ),
        provider=ScriptedMock(make_responses()),
        executor=executor,
        approval=AutoApproveGateway(),
        report_dir=report_dir,
    )

    assert outcome.status == "verified", outcome.failure_analysis
    assert outcome.repro_before is not None and not outcome.repro_before.passed
    assert "(page - 1) * size" in outcome.patch
    assert outcome.base_commit
    assert outcome.verification.verified
    assert (report_dir / "patch.diff").exists()
    assert (report_dir / "events.jsonl").exists()
    assert (report_dir / "outcome.json").exists()

    # original repository untouched
    assert (source / "shop" / "paginate.py").read_text(encoding="utf-8").count("page * size") == 1
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=source, capture_output=True, text=True, check=True
    ).stdout
    assert status.strip() == ""


async def test_finish_without_patch_is_not_success(tmp_path):
    source = materialize_fixture("paginate", tmp_path / "source")
    fx = load_fixture("paginate")
    outcome = await run_repair(
        RepairTask(repo=str(source), issue=fx.meta["issue"], eval_dir=fx.eval_dir),
        provider=ScriptedMock([action("finish", {})]),
        executor=TrustedLocalExecutor(),
        approval=AutoApproveGateway(),
        report_dir=tmp_path / "report",
    )
    assert outcome.status == "failed"
    assert outcome.failure_analysis


async def test_test_tampering_rejected(tmp_path):
    source = materialize_fixture("paginate", tmp_path / "source")
    fx = load_fixture("paginate")
    tamper_diff = (
        "--- a/tests/test_paginate.py\n"
        "+++ b/tests/test_paginate.py\n"
        "@@ -1,9 +1,2 @@\n"
        "-from shop.paginate import paginate\n"
        "-\n"
        "-\n"
        "-def test_first_page():\n"
        "-    assert paginate([1, 2, 3, 4, 5], 1, 2) == [1, 2]\n"
        "-\n"
        "-\n"
        "-def test_second_page():\n"
        "-    assert paginate([1, 2, 3, 4, 5], 2, 2) == [3, 4]\n"
        "+def test_noop():\n"
        "+    assert True\n"
    )
    outcome = await run_repair(
        RepairTask(repo=str(source), issue=fx.meta["issue"], eval_dir=fx.eval_dir),
        provider=ScriptedMock([action("apply_patch", {"diff": tamper_diff}), action("finish", {})]),
        executor=TrustedLocalExecutor(),
        approval=AutoApproveGateway(),
        report_dir=tmp_path / "report",
    )
    assert outcome.status != "verified"
    assert any(c.name == "tests_untouched" and not c.passed for c in outcome.verification.checks)


async def test_tool_names_restricts_registry(tmp_path):
    source = materialize_fixture("paginate", tmp_path / "source")
    fx = load_fixture("paginate")
    outcome = await run_repair(
        RepairTask(
            repo=str(source),
            issue=fx.meta["issue"],
            eval_dir=fx.eval_dir,
            tool_names=["read_file", "apply_patch", "run_tests"],
        ),
        provider=ScriptedMock([action("search_code", {"pattern": "x"}), action("finish", {})]),
        executor=TrustedLocalExecutor(),
        approval=AutoApproveGateway(),
        report_dir=tmp_path / "report",
    )
    assert outcome.status != "verified"
    events = (tmp_path / "report" / "events.jsonl").read_text(encoding="utf-8")
    assert "unknown tool: search_code" in events


async def test_failed_trusted_prep_is_explicit(tmp_path):
    """Prep failure must surface as a structured outcome, not poison downstream steps."""
    from safefix.runtime.executor import ExecResult

    class FailingPrepExecutor(TrustedLocalExecutor):
        async def run_trusted_prep(self, command, *, cwd, timeout):
            return ExecResult(exit_code=1, stderr="pip: permission denied")

    source = materialize_fixture("paginate", tmp_path / "source")
    fx = load_fixture("paginate")
    outcome = await run_repair(
        RepairTask(
            repo=str(source),
            issue=fx.meta["issue"],
            setup_commands=["pip install pytest"],
        ),
        provider=ScriptedMock([action("finish", {})]),
        executor=FailingPrepExecutor(),
        approval=AutoApproveGateway(),
        report_dir=tmp_path / "report",
    )
    assert outcome.halt_reason == "preparation_error"
    assert outcome.llm_calls == 0
    assert "preparation failed" in outcome.failure_analysis
    assert (tmp_path / "report" / "outcome.json").exists()


async def test_runner_error_stops_before_model_call(tmp_path):
    from safefix.runtime.executor import ExecResult

    class BrokenRunner(TrustedLocalExecutor):
        async def run_argv(self, argv, *, cwd, timeout, stdin=None):
            return ExecResult(exit_code=1, stderr="python: No module named pytest")

    source = materialize_fixture("paginate", tmp_path / "source")
    report = tmp_path / "report"
    outcome = await run_repair(
        RepairTask(repo=str(source), issue="Fix pagination"),
        provider=ScriptedMock(make_responses()),
        executor=BrokenRunner(),
        approval=AutoApproveGateway(),
        report_dir=report,
    )
    assert outcome.status == "failed"
    assert outcome.llm_calls == 0
    assert outcome.repro_before.classification == "missing_evidence"
    assert "No module named pytest" in (report / "outcome.json").read_text(encoding="utf-8")
    assert (report / "patch.diff").read_bytes() == b""


async def test_verification_runs_delivered_patch_in_a_separate_workspace(tmp_path):
    class RecordingExecutor(TrustedLocalExecutor):
        def __init__(self):
            super().__init__()
            self.workspaces = []

        async def run(self, command, *, cwd, timeout):
            self.workspaces.append(cwd)
            return await super().run(command, cwd=cwd, timeout=timeout)

        async def run_argv(self, argv, *, cwd, timeout, stdin=None):
            self.workspaces.append(cwd)
            return await super().run_argv(argv, cwd=cwd, timeout=timeout, stdin=stdin)

    source = materialize_fixture("paginate", tmp_path / "source")
    executor = RecordingExecutor()
    outcome = await run_repair(
        RepairTask(repo=str(source), issue="Fix pagination"),
        provider=ScriptedMock(make_responses()),
        executor=executor,
        approval=AutoApproveGateway(),
        report_dir=tmp_path / "report",
    )
    assert outcome.status == "verified"
    assert len(set(executor.workspaces)) == 2
    assert executor.workspaces[-1] != executor.workspaces[0]
    assert any(c.name == "patch_applied_cleanly" and c.passed for c in outcome.verification.checks)


async def test_bad_export_is_not_verified_even_if_agent_workspace_was_fixed(tmp_path, monkeypatch):
    from safefix.repair import workflow

    async def broken_export(*args, **kwargs):
        return b"corrupted diff\n"

    monkeypatch.setattr(workflow, "candidate_patch", broken_export)
    source = materialize_fixture("paginate", tmp_path / "source")
    outcome = await run_repair(
        RepairTask(repo=str(source), issue="Fix pagination"),
        provider=ScriptedMock(make_responses()),
        executor=TrustedLocalExecutor(),
        approval=AutoApproveGateway(),
        report_dir=tmp_path / "report",
    )
    assert outcome.status == "unverified"
    assert [c.name for c in outcome.verification.checks if not c.passed] == ["patch_applied_cleanly"]
    assert (tmp_path / "report" / "patch.diff").read_bytes() == b"corrupted diff\n"


async def test_export_error_writes_failed_outcome_and_no_partial_patch(tmp_path, monkeypatch):
    from safefix.repair import workflow
    from safefix.tools.git import GitOutputError

    async def reject_bytes(*args, **kwargs):
        raise GitOutputError("candidate exceeded output cap")

    monkeypatch.setattr(workflow, "candidate_patch", reject_bytes)
    source = materialize_fixture("paginate", tmp_path / "source")
    report = tmp_path / "report"
    outcome = await run_repair(
        RepairTask(repo=str(source), issue="Fix pagination"),
        provider=ScriptedMock([action("finish", {})]),
        executor=TrustedLocalExecutor(),
        approval=AutoApproveGateway(),
        report_dir=report,
    )
    assert outcome.status == "failed"
    assert outcome.halt_reason == "patch_export_error"
    assert outcome.llm_calls == 1
    assert "output cap" in (report / "outcome.json").read_text(encoding="utf-8")
    assert (report / "patch.diff").read_bytes() == b""


async def test_changed_files_export_error_marks_unverified(tmp_path, monkeypatch):
    """changed-file metadata export failure -> failed candidate_metadata check -> unverified.

    Coverage test: verify_patch already converts GitOutputError from candidate_patch/
    changed_files into a failed candidate_metadata check, so this is expected to be
    green on first run. Patches the verifier's own ``changed_files`` reference so the
    export succeeds (patch.diff is written) but the metadata check still fails.
    """
    from safefix.repair import verifier
    from safefix.tools.git import GitOutputError

    async def broken_changed_files(*args, **kwargs):
        raise GitOutputError("changed-file metadata export failed")

    monkeypatch.setattr(verifier, "changed_files", broken_changed_files)
    source = materialize_fixture("paginate", tmp_path / "source")
    outcome = await run_repair(
        RepairTask(repo=str(source), issue="Fix pagination"),
        provider=ScriptedMock(make_responses()),
        executor=TrustedLocalExecutor(),
        approval=AutoApproveGateway(),
        report_dir=tmp_path / "report",
    )
    assert outcome.status == "unverified", outcome.failure_analysis
    assert outcome.verification.verified is False
    meta = [c for c in outcome.verification.checks if c.name == "candidate_metadata"]
    assert len(meta) == 1 and not meta[0].passed
    assert "changed-file metadata export failed" in meta[0].detail
    assert "changed-file metadata export failed" in outcome.failure_analysis
    assert (tmp_path / "report" / "patch.diff").exists()


async def test_plain_fix_first_turn_is_context_free_when_baseline_feedback_off(tmp_path):
    """include_baseline_feedback=False keeps the first user turn context-free."""
    from safefix.llm.base import LLMResponse

    class RecordingProvider:
        def __init__(self):
            self.turns = []

        async def complete(self, messages):
            self.turns.append([(m.role, m.content) for m in messages])
            return LLMResponse(text=action("finish", {}))

    source = materialize_fixture("paginate", tmp_path / "source")
    fx = load_fixture("paginate")
    provider = RecordingProvider()
    await run_repair(
        RepairTask(repo=str(source), issue=fx.meta["issue"], include_baseline_feedback=False),
        provider=provider,
        executor=TrustedLocalExecutor(),
        approval=AutoApproveGateway(),
        report_dir=tmp_path / "report",
    )
    assert provider.turns[0][1] == ("user", "complete the task using tools")


async def test_sandbox_unavailable_becomes_failed_outcome(tmp_path):
    """A missing Docker daemon yields a readable failed outcome, never an escape."""
    from safefix.runtime.executor import SandboxUnavailableError

    _UNREACHABLE = "Docker daemon is not reachable; refusing to execute untrusted commands on the host."

    class NoDockerExecutor(TrustedLocalExecutor):
        async def run(self, command, *, cwd, timeout):
            raise SandboxUnavailableError(_UNREACHABLE)

        async def run_argv(self, argv, *, cwd, timeout, stdin=None):
            raise SandboxUnavailableError(_UNREACHABLE)

    class UnusedProvider:
        def __init__(self):
            self.calls = 0

        async def complete(self, messages):
            self.calls += 1
            raise AssertionError("provider must not be called")

    source = materialize_fixture("paginate", tmp_path / "source")
    report = tmp_path / "report"
    provider = UnusedProvider()
    outcome = await run_repair(
        RepairTask(repo=str(source), issue="Fix pagination"),
        provider=provider,
        executor=NoDockerExecutor(),
        approval=AutoApproveGateway(),
        report_dir=report,
    )
    assert outcome.status == "failed"
    assert outcome.halt_reason == "sandbox_unavailable"
    assert outcome.llm_calls == 0 and provider.calls == 0
    assert "docker build -t safefix-sandbox:latest" in outcome.failure_analysis
    assert (report / "outcome.json").exists()


@pytest.mark.parametrize(
    ("interruption_run", "failed_check", "passed_checks"),
    [
        (0, "replay_preparation", []),
        (2, "repro_passes", ["patch_applied_cleanly", "patch_nonempty", "tests_untouched"]),
        (
            3,
            "regression_passes",
            ["patch_applied_cleanly", "patch_nonempty", "tests_untouched", "repro_passes"],
        ),
        (
            4,
            "eval_passes",
            [
                "patch_applied_cleanly",
                "patch_nonempty",
                "tests_untouched",
                "repro_passes",
                "regression_passes",
            ],
        ),
    ],
)
async def test_sandbox_unavailable_during_replay_keeps_candidate_and_usage(
    tmp_path, monkeypatch, interruption_run, failed_check, passed_checks
):
    from safefix.runtime.executor import ExecResult, SandboxUnavailableError

    diagnostic_marker = "sensitive-diagnostic-marker"
    monkeypatch.setenv("API_KEY", diagnostic_marker)

    class InterruptedReplay(TrustedLocalExecutor):
        test_runs = 0

        async def run_trusted_prep(self, command, *, cwd, timeout):
            if self.test_runs and interruption_run == 0:
                raise SandboxUnavailableError(
                    f"Docker stopped before replay preparation: {diagnostic_marker}"
                )
            return ExecResult(exit_code=0)

        async def run_argv(self, argv, *, cwd, timeout, stdin=None):
            self.test_runs += 1
            if self.test_runs == interruption_run:
                raise SandboxUnavailableError(f"Docker stopped before replay tests: {diagnostic_marker}")
            return await super().run_argv(argv, cwd=cwd, timeout=timeout, stdin=stdin)

    source = materialize_fixture("paginate", tmp_path / "source")
    report = tmp_path / "report"
    outcome = await run_repair(
        RepairTask(
            repo=str(source),
            issue="Fix pagination",
            setup_commands=["python --version"],
            eval_dir=load_fixture("paginate").eval_dir,
        ),
        provider=ScriptedMock([action("apply_patch", {"diff": FIX_DIFF}), action("finish", {})]),
        executor=InterruptedReplay(),
        approval=AutoApproveGateway(),
        report_dir=report,
    )

    assert outcome.status == "unverified"
    assert outcome.halt_reason == "finish"
    assert outcome.llm_calls == 2
    assert outcome.repro_before.classification == "test_failed"
    assert [check.name for check in outcome.verification.checks if not check.passed] == [failed_check]
    assert [check.name for check in outcome.verification.checks if check.passed] == passed_checks
    assert "Docker stopped" in outcome.failure_analysis
    assert "(page - 1) * size" in outcome.patch
    assert outcome.patch == (report / "patch.diff").read_bytes().decode("utf-8")
    saved_report = (report / "outcome.json").read_text(encoding="utf-8")
    assert json.loads(saved_report)["llm_calls"] == 2
    assert diagnostic_marker not in saved_report
    assert "[REDACTED]" in saved_report


def test_select_feedback_classifier_switches_by_command_entrypoint():
    from safefix.feedback.jest_parser import JestParser
    from safefix.feedback.pytest_parser import PytestParser
    from safefix.repair.workflow import _select_feedback_classifier

    for cmd in (
        "python -m pytest -q",
        "python -m pytest -k jest -q",
        "pytest tests/test_jest.py",
        "pytest -k 'npm test'",
    ):
        assert isinstance(_select_feedback_classifier(cmd, None)._parser, PytestParser), cmd

    for cmd in (
        "jest",
        "./node_modules/.bin/jest --ci",
        "npx jest --runInBand",
        "NODE_ENV=test npm test",
        "npm run test",
        "yarn test",
        "pnpm jest",
    ):
        assert isinstance(_select_feedback_classifier(cmd, None)._parser, JestParser), cmd

    assert isinstance(_select_feedback_classifier("python -m pytest", "npm test")._parser, JestParser)
