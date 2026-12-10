"""SAFEFIX_PYTEST evidence authentication protocol (parent <-> runner child).

The isolated pytest runner child emits exactly one structured evidence line.
Without authentication, any code running under test could print a forged line
via ``atexit`` — which runs AFTER the child's ``SystemExit`` — and override the
honest evidence. The protocol:

1. The parent generates a fresh random nonce per run and delivers it over the
   child's stdin (never argv/env: those are observable to code under test).
2. The child signs the evidence payload and prints
   ``SAFEFIX_PYTEST <hex hmac-sha256(nonce, payload)> <payload>``.
3. Without a well-formed nonce the child still runs pytest but marks the line
   ``unauthenticated``; the parent then classifies ``missing_evidence``.

The runner child reimplements the signing inline: it is delivered as standalone
source text under ``python -I`` and cannot import this module. In-process memory
introspection remains a theoretical bypass for code under test — documented as a
residual risk in docs/security-model.md.
"""

from __future__ import annotations

import hashlib
import hmac
import os

MARKER = "SAFEFIX_PYTEST "
NONCE_LEN = 32
UNAUTHENTICATED = "unauthenticated"


def new_nonce() -> bytes:
    """Fresh per-run nonce, never reused across pytest executions."""
    return os.urandom(NONCE_LEN)


def sign(nonce: bytes, payload: bytes) -> str:
    """HMAC-SHA256 MAC over the exact evidence payload bytes, hex-encoded."""
    return hmac.new(nonce, payload, hashlib.sha256).hexdigest()


def verify(nonce: bytes, payload: bytes, mac: str) -> bool:
    """Constant-time MAC check of ``payload`` against ``mac`` under ``nonce``."""
    return hmac.compare_digest(sign(nonce, payload), mac)
