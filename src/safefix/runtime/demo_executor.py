"""Deterministic demo execution backend — runs NO processes, touches NO network.

For ``safefix demo`` only: it simulates pytest outcomes by inspecting the
workspace source (fixed marker present -> pass, otherwise realistic failure
output). Clearly labelled simulation; never used for real tasks, and never a
fallback for an unavailable sandbox.
"""

from __future__ import annotations

import json
from pathlib import Path

from safefix.runtime.evidence import MARKER, UNAUTHENTICATED, sign
from safefix.runtime.executor import ExecResult

_FAIL_OUTPUT = """F                                                                        [100%]
=================================== FAILURES ===================================
________________________________ test_first_page ________________________________

    def test_first_page():
>       assert paginate([1, 2, 3, 4, 5], 1, 2) == [1, 2]
E       assert [3, 4] == [1, 2]

tests/test_paginate.py:5: AssertionError
=========================== short test summary info ============================
FAILED tests/test_paginate.py::test_first_page - assert [3, 4] == [1, 2]
1 failed, 1 passed in 0.02s
"""

_PASS_OUTPUT = (
    "..                                                                       [100%]\n2 passed in 0.01s\n"
)


class DemoExecutor:
    """Simulated pytest for the paginate demo fixture (content-driven, deterministic)."""

    async def run(self, command: str, *, cwd: Path, timeout: float) -> ExecResult:
        impl = cwd / "shop" / "paginate.py"
        fixed = impl.exists() and "(page - 1) * size" in impl.read_text(encoding="utf-8")
        if fixed:
            return ExecResult(stdout=_PASS_OUTPUT, exit_code=0)
        return ExecResult(stdout=_FAIL_OUTPUT, exit_code=1)

    async def run_argv(
        self, argv: list[str], *, cwd: Path, timeout: float, stdin: bytes | None = None
    ) -> ExecResult:
        if stdin is None and (len(argv) < 5 or argv[1:3] != ["-I", "-c"]):
            return await self.run(" ".join(argv), cwd=cwd, timeout=timeout)
        result = await self.run("", cwd=cwd, timeout=timeout)
        counts = {
            "origin_ok": True,
            "passed": 2 if result.exit_code == 0 else 1,
            "failed": result.exit_code,
            "errors": 0,
            # Mirror the real runner child: argv[4] is the required-nodeids JSON.
            "matched": json.loads(argv[4]) if result.exit_code == 0 else [],
            "failures": []
            if result.exit_code == 0
            else [["tests/test_paginate.py::test_first_page", "assert [3, 4] == [1, 2]"]],
        }
        # Replay of the runner channel: sign the replayed evidence with the
        # nonce the parent just delivered, exactly like the real runner child
        # would. Without a nonce there is no authenticated evidence.
        payload = json.dumps(counts)
        mac = sign(stdin, payload.encode("utf-8")) if stdin else UNAUTHENTICATED
        result.stdout += "\n" + MARKER + mac + " " + payload
        return result
