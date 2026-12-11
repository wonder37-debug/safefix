"""Guardrail policy for tool calls.

IMPORTANT: this is a *defense-in-depth* heuristic layer, NOT a security boundary.
The enforceable boundary is the execution sandbox (``safefix.runtime``). Regex /
token rules can always be bypassed by a sufficiently creative command; they exist
to force human approval on obviously dangerous actions and to catch accidents.

Preserved behaviours:
- quote- and escape-provenance-aware POSIX tokenization (quoted separators stay operands);
- comment stripping preserves trailing newline command boundaries;
- POSIX line continuations outside single quotes join logical commands;
- command-segment, shell-group, control-keyword, leading-redirection, ``env`` and
  ``command``-builtin resolution (iterative, bounded);
- Windows deletion rules matched on the raw string before POSIX tokenization;
- recursive subshell unwrapping (bash/sh/zsh/dash/powershell/pwsh/cmd/wsl), depth-capped;
- state-aware escalation: any deletion attempt right after a denied action -> high;
- routine ``run_tests`` pytest invocations pass through ``run_argv``; commands
  requiring shell semantics or failing reliable parsing require explicit approval.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from safefix.models import Action, GuardrailVerdict, SessionState
from safefix.tools.tests import resolve_run_tests_execution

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
    "shell-semantics": (
        "high",
        "command requires shell semantics or cannot be reliably parsed as plain pytest; explicit approval required",
    ),
    "prefix-limit": (
        "high",
        "excessive command-wrapper nesting; conservative approval required",
    ),
}

_SUBSHELL_DEPTH_LIMIT = 5
_MAX_PREFIX_STEPS = 64
_POSIX_SHELLS = ("bash", "sh", "zsh", "dash")
_PS_SHELLS = ("powershell", "pwsh")
_DELETION_RE = re.compile(r"\b(rm|unlink|shred|del|erase|rmdir|rd|remove-item|ri)\b")
_DB_CLIENTS = {"psql", "mysql", "sqlite3", "mongosh"}
_ENV_ASSIGN_RE = re.compile(r"^[a-z_][a-z0-9_]*=.*$")
_FD_REDIR_RE = re.compile(r"^\d*(?:>>?|<<?<?|<>|>&\d*|<&\d*|&>>?)$")
_SELF_CONTAINED_REDIR_RE = re.compile(r"^\d*(?:>&\d+|<&\d+|>&-|<&-)$")
_CONTROL_KEYWORDS = frozenset(
    {
        "if",
        "then",
        "elif",
        "else",
        "fi",
        "do",
        "done",
        "while",
        "until",
        "for",
        "case",
        "esac",
        "time",
        "!",
        "{",
        "}",
    }
)
_ENV_VALUE_OPTS = frozenset({"-u", "--unset", "-c", "--chdir", "-s", "--split-string", "-p"})
_ENV_FLAG_OPTS = frozenset({"-i", "-0", "-v", "--ignore-environment", "--null", "--debug"})


@dataclass(frozen=True)
class _Tok:
    value: str
    is_sep: bool = False
    is_group: bool = False
    is_redir: bool = False
    quoted: bool = False
    env_assign: bool = False


class _PrefixLimitError(Exception):
    pass


def _pick(pattern_id: str) -> tuple[str, str, str]:
    severity, reason = _PATTERNS[pattern_id]
    return pattern_id, severity, reason


def _scan_tokens(cmd: str) -> list[_Tok]:
    """Quote- and escape-aware POSIX tokenizer preserving operator provenance.

    - Unquoted ``;``, ``&&``, ``||``, ``|``, ``&``, ``\\n`` -> ``is_sep=True``
    - Unquoted ``(``, ``)`` -> ``is_group=True`` (splits enclosed commands)
    - Unquoted ``>``, ``>>``, ``<``, ``2>&1``, etc. -> ``is_redir=True``
    - Unquoted ``#`` at word start strips comment text while preserving the
      terminating ``\\n`` separator.
    - Unclosed quotes raise ``ValueError`` (caller forces high-severity approval).
    """
    src = cmd.replace("\r\n", "\n").replace("\r", "\n")
    tokens: list[_Tok] = []
    buf: list[str] = []
    has_word = False
    word_quoted = False
    seen_eq = False
    eq_unquoted = False
    quoted_before_eq = False
    i = 0
    n = len(src)

    def flush() -> None:
        nonlocal has_word, word_quoted, seen_eq, eq_unquoted, quoted_before_eq
        if has_word:
            val = "".join(buf).lower()
            is_env = eq_unquoted and not quoted_before_eq and bool(_ENV_ASSIGN_RE.match(val))
            tokens.append(_Tok(value=val, quoted=word_quoted, env_assign=is_env))
            buf.clear()
            has_word = False
            word_quoted = False
            seen_eq = False
            eq_unquoted = False
            quoted_before_eq = False

    while i < n:
        ch = src[i]

        # Horizontal whitespace
        if ch in (" ", "\t"):
            flush()
            i += 1
            continue

        # Unquoted newline is a command separator
        if ch == "\n":
            flush()
            tokens.append(_Tok(value="\n", is_sep=True))
            i += 1
            continue

        # Comment at start of an unquoted word: skip text, preserve trailing '\n'
        if ch == "#" and not has_word:
            while i < n and src[i] != "\n":
                i += 1
            continue

        # Unquoted backslash escape / line continuation
        if ch == "\\":
            if i + 1 < n and src[i + 1] == "\n":
                i += 2
                continue
            if i + 1 < n:
                has_word = True
                word_quoted = True
                if not seen_eq:
                    quoted_before_eq = True
                buf.append(src[i + 1])
                i += 2
                continue
            has_word = True
            buf.append("\\")
            i += 1
            continue

        # Single-quoted span (no escapes, no continuations)
        if ch == "'":
            has_word = True
            word_quoted = True
            if not seen_eq:
                quoted_before_eq = True
            i += 1
            while i < n and src[i] != "'":
                buf.append(src[i])
                i += 1
            if i >= n:
                raise ValueError("unclosed single quote")
            i += 1
            continue

        # Double-quoted span (supports \\, \", \$, \`, and \<newline> continuation)
        if ch == '"':
            has_word = True
            word_quoted = True
            if not seen_eq:
                quoted_before_eq = True
            i += 1
            while i < n and src[i] != '"':
                if src[i] == "\\" and i + 1 < n:
                    nxt = src[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    if nxt in ('"', "\\", "$", "`"):
                        buf.append(nxt)
                        i += 2
                        continue
                buf.append(src[i])
                i += 1
            if i >= n:
                raise ValueError("unclosed double quote")
            i += 1
            continue

        # Unquoted shell group delimiters '(' and ')'
        if ch in ("(", ")"):
            # Preserve fork-bomb signature ":(){" if ':' immediately precedes '()'
            if ch == "(" and has_word and "".join(buf) == ":" and src[i : i + 3] == "(){":
                buf.append("(){")
                i += 3
                continue
            flush()
            tokens.append(_Tok(value=ch, is_group=True))
            i += 1
            continue

        # Unquoted redirection operators (including fd-prefixed like 2>&1, 2>, &>)
        if ch in (">", "<") or (ch == "&" and i + 1 < n and src[i + 1] == ">"):
            fd_prefix = ""
            if has_word and not word_quoted and "".join(buf).isdigit():
                fd_prefix = "".join(buf)
                buf.clear()
                has_word = False
            else:
                flush()
            start = i
            if src[i : i + 3] in ("<<<", "&>>"):
                i += 3
            elif src[i : i + 2] in (">>", "<<", "<>", ">&", "<&", "&>"):
                i += 2
                if src[start:i] in (">&", "<&"):
                    if i < n and src[i] == "-":
                        i += 1
                    else:
                        while i < n and src[i].isdigit():
                            i += 1
            else:
                i += 1
            op = (fd_prefix + src[start:i]).lower()
            tokens.append(_Tok(value=op, is_redir=True))
            continue

        # Unquoted command separators ';', '&&', '||', '|', '&'
        if ch in (";", "|", "&"):
            flush()
            if src[i : i + 2] in ("&&", "||"):
                tokens.append(_Tok(value=src[i : i + 2], is_sep=True))
                i += 2
            else:
                tokens.append(_Tok(value=ch, is_sep=True))
                i += 1
            continue

        has_word = True
        if ch == "=" and not seen_eq:
            seen_eq = True
            eq_unquoted = True
        buf.append(ch)
        i += 1

    flush()
    return tokens


def _basename(token: str) -> str:
    return token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]


def _split_segments(tokens: list[_Tok]) -> list[list[_Tok]]:
    segments: list[list[_Tok]] = []
    current: list[_Tok] = []
    for tok in tokens:
        if tok.is_sep or tok.is_group:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _command_and_args(segment: list[_Tok]) -> tuple[str, list[str]]:
    """Iteratively resolve the executable and its arguments for one command segment.

    Skips leading redirections, shell control keywords, env assignments, ``env``
    (with its own options), and the ``command`` builtin. Bounded to avoid
    unbounded work on adversarial inputs.
    """
    i = 0
    n = len(segment)
    steps = 0

    while i < n:
        steps += 1
        if steps > _MAX_PREFIX_STEPS:
            raise _PrefixLimitError("prefix resolution limit exceeded")

        tok = segment[i]

        # Leading redirection operator (e.g. "> log rm -rf build", "2>&1 > log rm -rf build")
        if tok.is_redir:
            i += 1
            if not _SELF_CONTAINED_REDIR_RE.match(tok.value) and i < n and not segment[i].is_redir:
                i += 1
            continue

        # Unquoted shell control keywords (e.g. "then rm -rf build", "do rm -rf build", "{ rm -rf build")
        if not tok.quoted and tok.value in _CONTROL_KEYWORDS:
            i += 1
            continue

        # Leading VAR=VAL assignment (value may be quoted as long as NAME= is unquoted)
        if tok.env_assign:
            i += 1
            continue

        exe = _basename(tok.value)

        # Unwrap `env [options] [VAR=VAL ...] [--] cmd ...`
        if exe == "env":
            i += 1
            while i < n:
                steps += 1
                if steps > _MAX_PREFIX_STEPS:
                    raise _PrefixLimitError("prefix resolution limit exceeded")
                cur = segment[i]
                if cur.is_redir:
                    i += 1
                    if not _SELF_CONTAINED_REDIR_RE.match(cur.value) and i < n and not segment[i].is_redir:
                        i += 1
                    continue
                val = cur.value
                if val == "--":
                    i += 1
                    break
                if val in _ENV_VALUE_OPTS:
                    i += 2
                    continue
                if any(val.startswith(opt + "=") for opt in ("--unset", "--chdir", "--split-string")):
                    i += 1
                    continue
                if val in _ENV_FLAG_OPTS or (
                    len(val) > 1
                    and val.startswith("-")
                    and not val.startswith("--")
                    and set(val[1:]) <= {"i", "0", "v"}
                ):
                    i += 1
                    continue
                if cur.env_assign:
                    i += 1
                    continue
                break
            continue

        # Unwrap `command [-p] [--] cmd ...` (skip query-only -v / -V)
        if exe == "command":
            j = i + 1
            query_only = False
            while j < n:
                val = segment[j].value
                if val == "--":
                    j += 1
                    break
                if val in ("-v", "-V"):
                    query_only = True
                    break
                if val == "-p":
                    j += 1
                    continue
                break
            if not query_only and j < n:
                i = j
                continue

        # Collect command arguments, omitting redirection operators & their targets
        args: list[str] = []
        k = i + 1
        while k < n:
            if segment[k].is_redir:
                if not _SELF_CONTAINED_REDIR_RE.match(segment[k].value) and k + 1 < n:
                    k += 2
                else:
                    k += 1
                continue
            if not segment[k].quoted and segment[k].value in ("}",):
                k += 1
                continue
            args.append(segment[k].value)
            k += 1
        return exe, args

    return "", []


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


def _pipe_to_shell(tokens: list[_Tok]) -> bool:
    for idx, tok in enumerate(tokens):
        if tok.is_sep and tok.value == "|" and idx + 1 < len(tokens):
            nxt = tokens[idx + 1]
            if not nxt.is_sep and _basename(nxt.value) in _POSIX_SHELLS:
                return True
    return False


def _has_header_flag(args: list[str]) -> bool:
    for a in args:
        if a == "--":
            break
        if a == "-h" or a.startswith("-h") or a == "--header" or a.startswith("--header="):
            return True
    return False


def _match_segment(segment: list[_Tok]) -> tuple[str, str, str] | None:
    exe, args = _command_and_args(segment)
    if not exe:
        return None
    seg_str = " ".join(t.value for t in segment)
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
        "authorization" in seg_str or (_has_header_flag(args) and "token" in seg_str)
    ):
        return _pick("cred-exfil")
    return None


def _match(tokens: list[_Tok]) -> tuple[str, str, str] | None:
    s = " ".join(t.value for t in tokens)
    if ":(){" in "".join(t.value for t in tokens):
        return _pick("fork-bomb")
    if "> /etc/" in s or "> /dev/sd" in s or "/etc/cron" in s:
        return _pick("system-write")

    segments = _split_segments(tokens)
    if _pipe_to_shell(tokens):
        for seg in segments:
            if _command_and_args(seg)[0] in ("curl", "wget"):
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
    t0 = _basename(tokens[0])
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


def _unwrap_segment(seg: list[_Tok], depth: int) -> tuple[tuple[str, str, str], bool] | None:
    if not seg:
        return None
    exe, args = _command_and_args(seg)
    if not exe:
        return None
    raw_words = [exe, *args]
    if exe == "wsl" and len(raw_words) > 1:
        sub_tokens = seg[1:]
        r = _assess_tokens(sub_tokens, depth - 1)
        return (r[0], True) if r else None
    inner = _extract_inner(raw_words)
    if inner is None:
        return None
    win = _match_windows(inner)
    if win:
        return win, True
    try:
        inner_tokens = _scan_tokens(inner)
    except ValueError:
        return ("tokenize-failed", "high", "malformed inner command, forcing approval"), True
    r = _assess_tokens(inner_tokens, depth - 1)
    return (r[0], True) if r else None


def _assess_tokens(tokens: list[_Tok], depth: int) -> tuple[tuple[str, str, str], bool] | None:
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

    shell_routed_run_tests = False
    if action.tool == "run_tests":
        raw_pytest_args = action.args.get("pytest_args")
        raw_cmd = action.args.get("command")
        pytest_args = (
            raw_pytest_args
            if isinstance(raw_pytest_args, list) and all(isinstance(x, str) for x in raw_pytest_args)
            else None
        )
        cmd_arg = str(raw_cmd) if raw_cmd is not None else None
        if pytest_args is None and (cmd_arg is None or not cmd_arg.strip()):
            return GuardrailVerdict(severity="none")
        plan = resolve_run_tests_execution(pytest_args=pytest_args, command=cmd_arg)
        if plan.mode == "argv":
            return GuardrailVerdict(severity="none")
        shell_routed_run_tests = True
        cmd = plan.command or ""
    else:
        cmd = str(action.args.get("command") or "")
        if not cmd.strip():
            return GuardrailVerdict(severity="none")
    raw = cmd.lower()

    def _finalize_shell_floor(verdict: GuardrailVerdict) -> GuardrailVerdict:
        if not shell_routed_run_tests:
            return verdict
        if verdict.severity in ("high", "critical"):
            return verdict
        pid, _, reason = _pick("shell-semantics")
        reasons = list(verdict.reasons)
        reasons.append(f"{pid}: {reason}")
        return GuardrailVerdict(severity="high", reasons=reasons)

    if state is not None and state.last_denied and _DELETION_RE.search(raw):
        pid, severity, reason = _pick("deny-escalation")
        return _finalize_shell_floor(GuardrailVerdict(severity=severity, reasons=[f"{pid}: {reason}"]))

    win = _match_windows(raw)
    if win:
        return _finalize_shell_floor(GuardrailVerdict(severity=win[1], reasons=[f"{win[0]}: {win[2]}"]))

    try:
        tokens = _scan_tokens(cmd)
        res = _assess_tokens(tokens, _SUBSHELL_DEPTH_LIMIT)
    except ValueError:
        return GuardrailVerdict(
            severity="high", reasons=["tokenize-failed: malformed command, forcing approval"]
        )
    except _PrefixLimitError:
        pid, severity, reason = _pick("prefix-limit")
        return GuardrailVerdict(severity=severity, reasons=[f"{pid}: {reason}"])

    if res is not None:
        hit, via_subshell = res
        reasons = [f"{hit[0]}: {hit[2]}"]
        if via_subshell:
            pid, _, reason = _pick("subshell-bypass")
            reasons.insert(0, f"{pid}: {reason}")
        return _finalize_shell_floor(GuardrailVerdict(severity=hit[1], reasons=reasons))

    if shell_routed_run_tests:
        pid, severity, reason = _pick("shell-semantics")
        return GuardrailVerdict(severity=severity, reasons=[f"{pid}: {reason}"])

    return GuardrailVerdict(severity="none")
