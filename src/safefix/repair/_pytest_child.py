"""Child program delivered by the harness as isolated Python argv."""

import hashlib
import hmac
import json
import os
import sys
import sysconfig
from pathlib import Path

import pytest

_NONCE_LEN = 32
_UNAUTHENTICATED = "unauthenticated"


def main():
    # First thing the child does: read the per-run nonce from stdin. The parent
    # closes stdin right after writing, so this returns immediately. Code under
    # test runs later (inside pytest.main) and never sees the nonce through
    # argv/env; in-process memory introspection is a documented residual risk.
    try:
        nonce = sys.stdin.buffer.read() or b""
    except OSError:
        nonce = b""
    authenticated = len(nonce) == _NONCE_LEN

    cwd = Path.cwd()
    origin = Path(pytest.__file__).resolve()
    site_paths = {Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")}
    counts = {
        "origin_ok": not origin.is_relative_to(cwd) and any(origin.is_relative_to(p) for p in site_paths),
        "passed": 0,
        "failed": 0,
        "errors": 0,
        "failures": [],
    }

    required_nodes = set(json.loads(sys.argv[1]))
    matched_nodes = set()

    class Recorder:
        def pytest_collectreport(self, report):
            if report.failed:
                counts["errors"] += 1

        def pytest_runtest_logreport(self, report):
            if report.when == "call":
                if report.passed:
                    counts["passed"] += 1
                    if report.nodeid in required_nodes:
                        matched_nodes.add(report.nodeid)
                elif report.failed:
                    counts["failed"] += 1
                    if len(counts["failures"]) < 8:
                        counts["failures"].append([report.nodeid[:512], report.longreprtext[-640:]])
            elif report.failed:
                counts["errors"] += 1

    code = 3
    if counts["origin_ok"]:
        # Import the runner before exposing project modules or prepared dependencies.
        sys.path.append(str(cwd))
        deps = cwd / ".deps"
        if deps.is_dir() and deps.resolve().is_relative_to(cwd):
            sys.path.append(str(deps))
        os.environ.pop("PYTEST_ADDOPTS", None)
        os.environ.pop("PYTEST_PLUGINS", None)
        os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        code = pytest.main(
            ["--override-ini=addopts=", "-p", "no:cacheprovider", *sys.argv[2:]],
            plugins=[Recorder()],
        )
    counts["matched"] = sorted(matched_nodes)
    payload = json.dumps(counts)
    mac = (
        hmac.new(nonce, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if authenticated
        else _UNAUTHENTICATED
    )
    print("\nSAFEFIX_PYTEST " + mac + " " + payload, flush=True)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
