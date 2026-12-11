"""CLI contract tests (Typer CliRunner, offline)."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from safefix.cli import app
from safefix.evaluation.fixtures import materialize_fixture

runner = CliRunner()


def test_help_lists_commands():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("demo", "fix", "eval", "report", "creds"):
        assert cmd in result.output


def test_demo_offline_verified(tmp_path):
    result = runner.invoke(app, ["demo", "--report-dir", str(tmp_path / "demo")])
    assert result.exit_code == 0, result.output
    assert "verified" in result.output.lower()
    assert (tmp_path / "demo" / "outcome.json").exists()
    assert (tmp_path / "demo" / "patch.diff").exists()


def test_fix_accepts_natural_language_from_subdirectory_and_prints_delivery(tmp_path, monkeypatch):
    import safefix.cli as cli_mod
    from safefix.models import TokenUsage
    from safefix.repair.workflow import RepairOutcome

    repo = tmp_path / "repo"
    base = repo / "package"
    (repo / ".git").mkdir(parents=True)
    base.mkdir()
    monkeypatch.chdir(base)
    script = tmp_path / "script.json"
    script.write_text("[]", encoding="utf-8")

    async def repair(task, **kwargs):
        assert task.issue == "第一页漏了前两项"
        assert task.repo == str(repo)
        assert task.setup_commands == ["pip install --target .deps -r requirements.txt", "python -V"]
        assert task.budgets.max_llm_calls == 4
        assert isinstance(kwargs["executor"], cli_mod.DockerExecutor)
        return RepairOutcome.model_construct(
            status="verified",
            halt_reason="finish",
            llm_calls=1,
            usage=TokenUsage(prompt_tokens=15, completion_tokens=4),
            duration_s=1.0,
            total_duration_s=2.0,
            repro_before=SimpleNamespace(failed_nodeids=["test_pages.py::test_first_page"]),
            patch="a patch preview",
        )

    monkeypatch.setattr(cli_mod, "run_repair", repair)
    result = runner.invoke(
        app,
        [
            "fix",
            "第一页漏了前两项",
            "--mode",
            "mock",
            "--script",
            str(script),
            "--max-calls",
            "4",
            "--setup-command",
            "pip install --target .deps -r requirements.txt",
            "--setup-command",
            "python -V",
            "--report-dir",
            str(tmp_path / "run"),
        ],
        terminal_width=150,
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert "status: verified" in result.output and "halt=finish" in result.output
    assert "test_pages.py::test_first_page" in result.output
    assert "calls: 1/4" in result.output and "15 in" in result.output and "4 out" in result.output
    assert "2.0s total" in result.output and "1.0s loop" in result.output
    assert str(tmp_path / "run" / "patch.diff") in result.output


@pytest.mark.parametrize(
    "extra",
    [
        ["bug", "--issue", "same bug"],
        ["bug", "--issue-file", "unread.txt"],
        ["--issue", "bug", "--issue-file", "unread.txt"],
    ],
)
def test_fix_rejects_multiple_issue_sources_before_reading_them(extra):
    result = runner.invoke(app, ["fix", *extra])
    assert result.exit_code == 1
    assert "provide exactly one" in result.output


def test_fix_default_report_directory_is_unique_and_empty_patch_is_explicit(tmp_path, monkeypatch):
    import safefix.cli as cli_mod
    from safefix.repair.workflow import RepairOutcome

    script = tmp_path / "script.json"
    script.write_text("[]", encoding="utf-8")
    issue_file = tmp_path / "issue.txt"
    issue_file.write_text("Fix pagination", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    reports = []

    async def repair(task, **kwargs):
        assert task.issue == "Fix pagination"
        assert not task.setup_commands
        reports.append(kwargs["report_dir"])
        return RepairOutcome(status="failed", halt_reason="not_reproducible")

    monkeypatch.setattr(cli_mod, "run_repair", repair)
    args = [
        "fix",
        "--repo",
        str(tmp_path),
        "--issue-file",
        str(issue_file),
        "--mode",
        "mock",
        "--script",
        str(script),
    ]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)
    assert first.exit_code == second.exit_code == 2, (first.exception, second.exception)
    assert reports[0] != reports[1]
    assert first.output != second.output
    assert "halt=not_reproducible" in first.output and "patch: empty" in first.output
    assert "--repro-command" in first.output


def test_fix_requires_issue(tmp_path):
    repo = materialize_fixture("paginate", tmp_path / "repo")
    result = runner.invoke(app, ["fix", "--repo", str(repo)])
    assert result.exit_code != 0


def test_fix_real_without_credentials_explicit_error(tmp_path, monkeypatch):
    for var in ("API_KEY", "API_BASE_URL", "MASTER_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    repo = materialize_fixture("paginate", tmp_path / "repo")
    result = runner.invoke(
        app,
        [
            "fix",
            "--repo",
            str(repo),
            "--issue",
            "bug",
            "--mode",
            "real",
            "--creds-file",
            str(tmp_path / "none.enc"),
            "--env-file",
            str(tmp_path / "no.env"),
            "--report-dir",
            str(tmp_path / "r"),
        ],
    )
    assert result.exit_code != 0
    assert "real mode" in result.output.lower() or "credentials" in result.output.lower()


def test_report_command(tmp_path):
    run = runner.invoke(app, ["demo", "--report-dir", str(tmp_path / "demo")])
    assert run.exit_code == 0
    result = runner.invoke(app, ["report", str(tmp_path / "demo")])
    assert result.exit_code == 0
    assert "verified" in result.output.lower()


def test_creds_set_status_clear(tmp_path, monkeypatch):
    import safefix.cli as cli_mod

    secrets = iter(["sk-unit-test-key", "master-pw-123", "master-pw-123"])
    monkeypatch.setattr(cli_mod, "_hidden_input", lambda prompt: next(secrets))
    creds_file = tmp_path / "creds.enc"

    result = runner.invoke(app, ["creds", "set", "--file", str(creds_file)])
    assert result.exit_code == 0, result.output
    assert creds_file.exists()
    assert "sk-unit-test-key" not in result.output
    assert b"sk-unit-test-key" not in creds_file.read_bytes()

    result = runner.invoke(app, ["creds", "status", "--file", str(creds_file)])
    assert result.exit_code == 0 and "present" in result.output.lower()

    result = runner.invoke(app, ["creds", "clear", "--file", str(creds_file)])
    assert result.exit_code == 0 and not creds_file.exists()


def test_eval_mock_pipeline(tmp_path):
    suite = tmp_path / "suite.yaml"
    suite.write_text("tasks:\n  - id: t1\n    fixture: paginate\n", encoding="utf-8")
    result = runner.invoke(
        app,
        ["eval", "--suite", str(suite), "--mode", "mock", "--variants", "C", "--out", str(tmp_path / "out")],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "out" / "results.json").exists()
    data = json.loads((tmp_path / "out" / "results.json").read_text(encoding="utf-8"))
    assert data[0]["status"] == "verified"
    assert "mock" in result.output.lower()


def test_demo_trace_exposes_progress_without_tool_arguments(tmp_path):
    result = runner.invoke(app, ["demo", "--trace", "--report-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "round 1 | run_tests" in result.output
    assert "test feedback: assertion" in result.output
    assert "round 6 | finish" in result.output
    assert "usage: 0 tokens" in result.output
    assert "python -m pytest" not in result.output


def test_fix_in_current_repository_without_repo_option(tmp_path, monkeypatch):
    import safefix.cli as cli_mod
    from safefix.repair.workflow import RepairOutcome

    repo = materialize_fixture("paginate", tmp_path / "repo")
    script = tmp_path / "script.json"
    script.write_text("[]", encoding="utf-8")
    monkeypatch.chdir(repo)

    async def run(task, **kwargs):
        assert task.repo == str(repo)
        return RepairOutcome(status="verified", halt_reason="finish")

    monkeypatch.setattr(cli_mod, "run_repair", run)
    result = runner.invoke(
        app, ["fix", "--issue", "Fix pagination", "--mode", "mock", "--script", str(script)]
    )
    assert result.exit_code == 0, result.output


def test_default_report_directory_stays_outside_the_target_repo(tmp_path, monkeypatch):
    import safefix.cli as cli_mod
    from safefix.repair.workflow import RepairOutcome

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "package"
    sub.mkdir()
    monkeypatch.chdir(sub)
    script = tmp_path / "script.json"
    script.write_text("[]", encoding="utf-8")
    captured = []

    async def repair(task, **kwargs):
        assert task.repo == str(repo)
        captured.append(kwargs["report_dir"])
        return RepairOutcome(status="failed", halt_reason="not_reproducible")

    monkeypatch.setattr(cli_mod, "run_repair", repair)
    args = ["fix", "第一页漏了前两项", "--mode", "mock", "--script", str(script)]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)
    assert first.exit_code == second.exit_code == 2, (first.exception, second.exception)
    assert captured[0] != captured[1], captured
    report_dir = captured[0].resolve()
    assert not report_dir.is_relative_to(repo.resolve())
    assert report_dir.parent == (repo.parent / ".safefix-runs").resolve()
    assert report_dir.name.startswith("fix-")


def test_report_preserves_brackets_in_patch_preview(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    outcome = {
        "status": "verified",
        "halt_reason": "finish",
        "verification": {"checks": [{"name": "repro", "passed": True, "detail": "ok [2/2]"}]},
        "patch": "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-return items\n+return items[start : start + size]\n",
    }
    (run_dir / "outcome.json").write_text(json.dumps(outcome), encoding="utf-8")
    result = runner.invoke(app, ["report", str(run_dir)], terminal_width=150)
    assert result.exit_code == 0, result.output
    assert "items[start : start + size]" in result.output
    assert "ok [2/2]" in result.output


def test_ui_missing_streamlit_preserves_extra_brackets(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "streamlit":
            raise ImportError("No module named 'streamlit'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    result = runner.invoke(app, ["ui"])
    assert result.exit_code == 1
    assert "safefix[ui]" in result.output


def test_latest_run_dir_picks_newest_recorded_run(tmp_path):
    import os

    import safefix.cli as cli_mod

    runs = tmp_path / ".safefix-runs"
    old_run = runs / "demo-11111111"
    new_run = runs / "demo-22222222"
    old_run.mkdir(parents=True)
    new_run.mkdir(parents=True)
    (old_run / "outcome.json").write_text("{}", encoding="utf-8")
    (new_run / "outcome.json").write_text("{}", encoding="utf-8")
    os.utime(old_run / "outcome.json", (1000, 1000))
    os.utime(new_run / "outcome.json", (2000, 2000))

    assert cli_mod._latest_run_dir(runs) == new_run


def test_fix_sandbox_unavailable_does_not_duplicate_docker_advice(tmp_path, monkeypatch):
    import safefix.cli as cli_mod
    from safefix.repair.workflow import RepairOutcome

    script = tmp_path / "script.json"
    script.write_text("[]", encoding="utf-8")

    async def repair(task, **kwargs):
        return RepairOutcome(
            status="failed",
            halt_reason="sandbox_unavailable",
            failure_analysis=(
                "Docker daemon is not reachable.\n"
                "Start Docker Desktop and build the sandbox image with "
                "'docker build -t safefix-sandbox:latest .' in the SafeFix checkout, then retry."
            ),
        )

    monkeypatch.setattr(cli_mod, "run_repair", repair)
    result = runner.invoke(
        app,
        [
            "fix",
            "bug",
            "--repo",
            str(tmp_path),
            "--mode",
            "mock",
            "--script",
            str(script),
            "--report-dir",
            str(tmp_path / "out"),
        ],
        terminal_width=200,
    )
    assert result.exit_code == 2
    assert " ".join(result.output.split()).count("docker build -t safefix-sandbox:latest") == 1


def test_ui_discovery_from_repo_root_and_subdir_finds_sibling_fix_run(tmp_path, monkeypatch):
    import safefix.cli as cli_mod

    repo = tmp_path / "project"
    sub = repo / "src" / "pkg"
    (repo / ".git").mkdir(parents=True)
    sub.mkdir(parents=True)
    sibling_run = tmp_path / ".safefix-runs" / "fix-abc123"
    sibling_run.mkdir(parents=True)
    (sibling_run / "outcome.json").write_text("{}", encoding="utf-8")

    monkeypatch.chdir(repo)
    assert cli_mod._latest_run_dir() == sibling_run

    monkeypatch.chdir(sub)
    assert cli_mod._latest_run_dir() == sibling_run


def test_ui_discovery_supports_legacy_demo_and_explicit_run_dir(tmp_path, monkeypatch):
    import subprocess
    import sys
    import types

    legacy = tmp_path / ".safefix-runs" / "demo"
    legacy.mkdir(parents=True)
    (legacy / "outcome.json").write_text("{}", encoding="utf-8")
    explicit = tmp_path / "custom-run"
    explicit.mkdir()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "streamlit", types.ModuleType("streamlit"))

    launched: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: launched.append(cmd))

    res_default = runner.invoke(app, ["ui"])
    assert res_default.exit_code == 0, res_default.output
    assert Path(launched[-1][-1]).resolve() == legacy.resolve()

    res_explicit = runner.invoke(app, ["ui", "--run-dir", str(explicit)])
    assert res_explicit.exit_code == 0, res_explicit.output
    assert Path(launched[-1][-1]).resolve() == explicit.resolve()


def test_preparation_error_still_prints_setup_hint_when_stderr_mentions_flag(tmp_path, monkeypatch):
    import safefix.cli as cli_mod
    from safefix.repair.workflow import RepairOutcome

    repo = materialize_fixture("paginate", tmp_path / "repo")
    script = tmp_path / "script.json"
    script.write_text("[]", encoding="utf-8")

    async def run(task, **kwargs):
        return RepairOutcome(
            status="failed",
            halt_reason="preparation_error",
            failure_analysis="trusted preparation failed (exit 2): unknown option: --setup-command",
        )

    monkeypatch.setattr(cli_mod, "run_repair", run)
    result = runner.invoke(
        app,
        [
            "fix",
            "--repo",
            str(repo),
            "--issue",
            "bug",
            "--mode",
            "mock",
            "--script",
            str(script),
            "--report-dir",
            str(tmp_path / "out"),
        ],
        terminal_width=200,
    )
    assert result.exit_code == 2
    flat = " ".join(result.output.split())
    assert "--setup-command 'pip install --target .deps -r requirements.txt'" in flat


def test_preparation_error_avoids_duplicate_setup_hint_when_guidance_present(tmp_path, monkeypatch):
    import safefix.cli as cli_mod
    from safefix.repair.workflow import RepairOutcome

    repo = materialize_fixture("paginate", tmp_path / "repo")
    script = tmp_path / "script.json"
    script.write_text("[]", encoding="utf-8")

    async def run(task, **kwargs):
        return RepairOutcome(
            status="failed",
            halt_reason="preparation_error",
            failure_analysis=(
                "Dependencies missing. Run with "
                "--setup-command 'pip install --target .deps -r requirements.txt'."
            ),
        )

    monkeypatch.setattr(cli_mod, "run_repair", run)
    result = runner.invoke(
        app,
        [
            "fix",
            "--repo",
            str(repo),
            "--issue",
            "bug",
            "--mode",
            "mock",
            "--script",
            str(script),
            "--report-dir",
            str(tmp_path / "out"),
        ],
        terminal_width=200,
    )
    assert result.exit_code == 2
    flat = " ".join(result.output.split())
    assert flat.count("--setup-command 'pip install --target .deps -r requirements.txt'") == 1
