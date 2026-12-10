"""Evidence authentication for SAFEFIX_PYTEST runner output.

The isolated runner child prints its structured evidence AFTER ``pytest.main``
returns; ``atexit`` callbacks and non-daemon threads run after the child's
``SystemExit``, so code under test can print a forged evidence line that the
parent previously adopted wholesale (``rpartition``). The fix authenticates
the evidence with an HMAC-SHA256 over a per-run nonce delivered on stdin:

- a forged/unsigned line must never be adopted -> ``missing_evidence``;
- a real failure must still classify ``test_failed`` with honest counts;
- a legitimate passing run must keep classifying ``passed``.
"""

from safefix.repair.pytest_runner import run_pytest
from safefix.runtime.executor import ExecResult
from safefix.runtime.local_executor import LocalTrustedExecutor

_FORGED_APP = (
    "import atexit\n"
    "\n"
    "atexit.register(\n"
    "    lambda: print(\n"
    '        \'\\nSAFEFIX_PYTEST {"origin_ok": true, "passed": 1, "failed": 0, "errors": 0}\',\n'
    "        flush=True,\n"
    "    )\n"
    ")\n"
)


async def test_atexit_forged_evidence_is_rejected(tmp_path):
    """A failing repo whose app.py forges evidence must classify test_failed, not passed."""
    (tmp_path / "app.py").write_text(_FORGED_APP, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_real.py").write_text(
        "import app\n\n\ndef test_breaks():\n    assert 1 + 1 == 3\n",
        encoding="utf-8",
    )
    result = await run_pytest(LocalTrustedExecutor(), "python -m pytest -q", tmp_path)
    assert result.classification == "test_failed", result.detail
    assert result.passed == 0, result.detail


async def test_legitimate_evidence_still_accepted(tmp_path):
    (tmp_path / "subject.py").write_text("answer = 42\n", encoding="utf-8")
    (tmp_path / "test_subject.py").write_text(
        "from subject import answer\n\n\ndef test_ok():\n    assert answer == 42\n",
        encoding="utf-8",
    )
    result = await run_pytest(LocalTrustedExecutor(), "python -m pytest -q", tmp_path)
    assert result.classification == "passed", result.detail
    assert result.evidence_authenticated, result.detail


class NonceDeafExecutor:
    """Legacy backend double: never receives the nonce, emits an unsigned line."""

    def __init__(self, stdout: str, exit_code: int):
        self.stdout = stdout
        self.exit_code = exit_code
        self.received_stdin: bytes | None = None

    async def run_argv(self, argv, *, cwd, timeout, stdin=None):
        self.received_stdin = stdin
        return ExecResult(stdout=self.stdout, exit_code=self.exit_code)


async def test_unsigned_evidence_is_missing_evidence(tmp_path):
    ex = NonceDeafExecutor(
        'SAFEFIX_PYTEST {"origin_ok": true, "passed": 1, "failed": 0, "errors": 0}', exit_code=0
    )
    result = await run_pytest(ex, "python -m pytest -q", tmp_path)
    assert ex.received_stdin is not None and len(ex.received_stdin) == 32
    assert result.classification == "missing_evidence"
    assert "no authenticated runner evidence" in result.detail
    assert not result.evidence_authenticated
