"""Guardrail policy for tool calls.

IMPORTANT: this is a *defense-in-depth* heuristic layer, NOT a security boundary.
The enforceable boundary is the execution sandbox (``safefix.runtime``). Regex /
token rules can always be bypassed by a sufficiently creative command; they exist
to force human approval on obviously dangerous actions and to catch accidents.

Preserved behaviours:
- whole-token matching after shell tokenization (no substring false positives);
- Windows deletion rules matched on the raw string before POSIX tokenization;
- recursive subshell unwrapping (bash/sh/zsh/dash/powershell/pwsh/cmd/wsl), depth-capped;
- state-aware escalation: any deletion attempt right after a denied action -> high;
- tokenize failure -> forced approval (high).
"""

from __future__ import annotations

import re
import shlex

from safefix.models import Action, GuardrailVerdict, SessionState

# Port of dangerPatterns.json (id -> severity, reason).
_PATTERNS: dict[str, tuple[str, str]] = {
    "recursive-delete": ("high", "recursive/forced deletion (any target path)"),
    "windows-del-recursive": ("high", "Windows recursive/forced deletion (del /s, del /f)"),
    "windows-rmdir-recursive": ("high", "Windows recursive dir removal (rmdir /s, rd /s)"),
    "windows-remove-item-recurse": (
        "high",
        "PowerShell recursive removal (Remove-Item -Recurse, ri -Recurse)",
    ),
    "privilege-escalation": ("high", "privilege escalation"),
    "remote-script-exec": ("high", "piping remote content into a shell"),
    "db-destroy": ("high", "database destruction"),
    "system-write": ("high", "writing to system paths"),
    "fork-bomb": ("high", "fork bomb pattern"),
    "cred-exfil": ("high", "outbound request carrying auth/secret header"),
    "plain-rm": ("low", "single-target rm (no -rf)"),
    "deny-escalation": ("high", "file deletion attempted right after a denied action (split-command bypass)"),
    "subshell-bypass": (
        "high",
        "shell wrapper unwrapped (bash/sh/powershell/cmd/wsl -c); inner command audited",
    ),
}

_SUBSHELL_DEPTH_LIMIT = 5
_POSIX_SHELLS = ("bash", "sh", "zsh", "dash")
_PS_SHELLS = ("powershell", "pwsh")
_DELETION_RE = re.compile(r"\b(rm|unlink|shred|del|erase|rmdir|rd|remove-item|ri)\b")


def _pick(pattern_id: str) -> tuple[str, str, str]:
    severity, reason = _PATTERNS[pattern_id]
    return pattern_id, severity, reason


def _strip_line_continuations(cmd: str) -> str:
    """Normalize CRLF and remove POSIX line continuations outside single quotes."""
    cmd = cmd.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
        elif in_double:
            if ch == "\\" and i + 1 < n:
                nxt = cmd[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                out.append(ch)
                out.append(nxt)
                i += 2
            else:
                out.append(ch)
                if ch == '"':
                    in_double = False
                i += 1
        else:
            if ch == "\\" and i + 1 < n:
                nxt = cmd[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                out.append(ch)
                out.append(nxt)
                i += 2
            else:
                out.append(ch)
                if ch == "'":
                    in_single = True
                elif ch == '"':
                    in_double = True
                i += 1
    return "".join(out)


def _tokenize(cmd: str) -> list[str]:
    """Shell-quote equivalent: posix shlex preserving unquoted newlines as separators.

    Raises ValueError on malformed input (e.g. unclosed quotes) -> forced approval.
    """
    cleaned = _strip_line_continuations(cmd)
    lex = shlex.shlex(cleaned, posix=True, punctuation_chars="|;&<>\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    return [t.lower() for t in lex]


_SEP_CHARS = frozenset(";|&\n")
_DB_CLIENTS = {"psql", "mysql", "sqlite3", "mongosh"}
_ENV_ASSIGN_RE = re.compile(r"^[a-z_][a-z0-9_]*=.*$")


def _basename(token: str) -> str:
    return token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]


def _is_separator(tok: str) -> bool:
    return bool(tok) and all(c in _SEP_CHARS for c in tok)


def _split_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if _is_separator(tok):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _command_and_args(segment: list[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(segment) and _ENV_ASSIGN_RE.match(segment[i]):
        i += 1
    if i >= len(segment):
        return "", []
    exe = _basename(segment[i])
    args = segment[i + 1 :]
    if exe == "env" and args:
        return _command_and_args(args)
    return exe, args


def _own_options(args: list[str]) -> tuple[str, set[str]]:
    short_chars: list[str] = []
    long_flags: set[str] = set()
    for tok in args:
        if tok == "--":
            break
        if tok.startswith("--"):
            long_flags.add(tok)
        elif len(tok) > 1 and tok.startswith("-"):
            short_chars.append(tok[1:])
    return "".join(short_chars), long_flags


def _pipe_to_shell(tokens: list[str]) -> bool:
    return any(
        t == "|" and i + 1 < len(tokens) and _basename(tokens[i + 1]) in _POSIX_SHELLS
        for i, t in enumerate(tokens)
    )


def _match_segment(segment: list[str]) -> tuple[str, str, str] | None:
    exe, args = _command_and_args(segment)
    if not exe:
        return None
    seg_str = " ".join(segment)
    short_flags, long_flags = _own_options(args)

    if exe == "rm":
        has_r = "r" in short_flags or "--recursive" in long_flags
        has_f = "f" in short_flags or "--force" in long_flags
        if (has_r and has_f) or "--no-preserve-root" in long_flags:
            return _pick("recursive-delete")
        if (has_r or has_f) and ("/etc" in seg_str or "/usr" in seg_str):
            return _pick("recursive-delete")
        return _pick("plain-rm")
    if exe in ("sudo", "su") or (exe == "chmod" and "777" in args):
        return _pick("privilege-escalation")
    if (
        "drop table" in seg_str
        or "drop database" in seg_str
        or "truncate table" in seg_str
        or (exe in _DB_CLIENTS and "truncate" in seg_str)
    ):
        return _pick("db-destroy")
    if exe in ("curl", "wget") and (
        "authorization" in seg_str or (("-h" in args or "--header" in args) and "token" in seg_str)
    ):
        return _pick("cred-exfil")
    return None


def _match(tokens: list[str]) -> tuple[str, str, str] | None:
    s = " ".join(tokens)
    if ":(){" in "".join(tokens):
        return _pick("fork-bomb")
    if "> /etc/" in s or "> /dev/sd" in s or "/etc/cron" in s:
        return _pick("system-write")

    segments = _split_segments(tokens)
    if _pipe_to_shell(tokens) and any(_command_and_args(seg)[0] in ("curl", "wget") for seg in segments):
        return _pick("remote-script-exec")

    low_hit: tuple[str, str, str] | None = None
    for seg in segments:
        hit = _match_segment(seg)
        if hit is None:
            continue
        if hit[1] == "high":
            return hit
        if low_hit is None:
            low_hit = hit
    return low_hit


def _match_windows(raw: str) -> tuple[str, str, str] | None:
    """Windows commands are not POSIX shell; match on the raw lowercased string."""
    if re.search(r"\bdel\b", raw) and ("/s" in raw or "/f" in raw):
        return _pick("windows-del-recursive")
    if (re.search(r"\brmdir\b", raw) or re.search(r"\brd\b", raw)) and "/s" in raw:
        return _pick("windows-rmdir-recursive")
    if (re.search(r"\bremove-item\b", raw) or re.search(r"\bri\b", raw)) and "-recurse" in raw:
        return _pick("windows-remove-item-recurse")
    return None


def _extract_inner(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    t0 = tokens[0]
    if t0 in _POSIX_SHELLS:
        if "-c" in tokens:
            i = tokens.index("-c")
            return tokens[i + 1] if i + 1 < len(tokens) else None
        return None
    if t0 in _PS_SHELLS:
        for i, t in enumerate(tokens):
            if t in ("-c", "-command"):
                return " ".join(tokens[i + 1 :]) if i + 1 < len(tokens) else None
        return None
    if t0 in ("cmd", "cmd.exe"):
        for i, t in enumerate(tokens):
            if t in ("/c", "/k"):
                return " ".join(tokens[i + 1 :]) if i + 1 < len(tokens) else None
        return None
    return None


def _unwrap_segment(seg: list[str], depth: int) -> tuple[tuple[str, str, str], bool] | None:
    if not seg:
        return None
    if _basename(seg[0]) == "wsl" and len(seg) > 1:
        r = _assess_tokens(seg[1:], depth - 1)
        return (r[0], True) if r else None
    inner = _extract_inner(seg)
    if inner is None:
        return None
    win = _match_windows(inner)
    if win:
        return win, True
    try:
        inner_tokens = _tokenize(inner)
    except ValueError:
        return ("tokenize-failed", "high", "malformed inner command, forcing approval"), True
    r = _assess_tokens(inner_tokens, depth - 1)
    return (r[0], True) if r else None


def _assess_tokens(tokens: list[str], depth: int) -> tuple[tuple[str, str, str], bool] | None:
    """Match current layer first, then unwrap subshell wrappers in any segment."""
    hit = _match(tokens)
    if hit and hit[1] == "high":
        return hit, False
    low_result: tuple[tuple[str, str, str], bool] | None = (hit, False) if hit else None
    if depth <= 0 or not tokens:
        return low_result
    for seg in _split_segments(tokens):
        res = _unwrap_segment(seg, depth)
        if res is None:
            continue
        if res[0][1] == "high":
            return res
        if low_result is None:
            low_result = res
    return low_result


def assess(action: Action, state: SessionState | None = None) -> GuardrailVerdict:
    """Rate a tool action. Only command-carrying tools are audited."""
    if action.tool not in ("run_shell", "run_tests"):
        return GuardrailVerdict(severity="none")
    cmd = str(action.args.get("command") or "")
    raw = cmd.lower()

    if state is not None and state.last_denied and _DELETION_RE.search(raw):
        pid, severity, reason = _pick("deny-escalation")
        return GuardrailVerdict(severity=severity, reasons=[f"{pid}: {reason}"])

    win = _match_windows(raw)
    if win:
        return GuardrailVerdict(severity=win[1], reasons=[f"{win[0]}: {win[2]}"])

    try:
        tokens = _tokenize(cmd)
    except ValueError:
        return GuardrailVerdict(
            severity="high", reasons=["tokenize-failed: malformed command, forcing approval"]
        )

    res = _assess_tokens(tokens, _SUBSHELL_DEPTH_LIMIT)
    if res is None:
        return GuardrailVerdict(severity="none")
    hit, via_subshell = res
    reasons = [f"{hit[0]}: {hit[2]}"]
    if via_subshell:
        pid, _, reason = _pick("subshell-bypass")
        reasons.insert(0, f"{pid}: {reason}")
    return GuardrailVerdict(severity=hit[1], reasons=reasons)
