"""Append a compact batching reminder after consecutive single-call read-only terminal turns.

Tracks per-session streaks using ``api_request_id`` (falling back to ``turn_id``)
so parallel tool calls emitted in the same assistant response reset the streak
rather than counting as sequential round-trips. Compound commands, heredocs,
writes, batch CLIs (``repo-read``, ``gh-ctx``), and failed commands also reset
the streak. Every error path fails open and returns ``None``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import threading
from collections import OrderedDict
from typing import Any, Optional

try:
    from hermes_sdk import Plugin, tool
    from hermes_sdk.hooks import ReplaceResult
except ModuleNotFoundError as error:
    if error.name != "hermes_sdk":
        raise
    Plugin = None

DEFAULT_THRESHOLD = 3
MAX_SESSIONS = 512

_CD_PREFIX_RE = re.compile(
    r"""^\s*cd\s+(?:"[^"]*"|'[^']*'|\S+)\s*(?:&&|;|\n)\s*"""
)
_COMPOUND_RE = re.compile(r"(?:&&|\|\||;|<<|\n|(?<![0-9])>|>>)")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_BATCH_CLIS = frozenset({"repo-read", "gh-ctx"})
_SIMPLE_READ_VERBS = frozenset({
    "awk", "cat", "df", "diff", "du", "file", "find", "grep", "head", "jq",
    "ls", "lsof", "nl", "ps", "pwd", "readlink", "rg", "stat", "tail", "tree",
    "wc", "which",
})
_GIT_READ_SUBS = frozenset({
    "blame", "branch", "diff", "grep", "log", "ls-files", "ls-tree",
    "merge-base", "remote", "rev-parse", "show", "status", "tag",
})
_GH_READ_PAIRS = frozenset({
    ("pr", "view"), ("pr", "list"), ("pr", "diff"), ("pr", "checks"), ("pr", "status"),
    ("issue", "view"), ("issue", "list"), ("issue", "status"),
    ("run", "view"), ("run", "list"),
})


class _SessionState:
    __slots__ = ("last_req_id", "streak", "parallel_req")

    def __init__(self) -> None:
        self.last_req_id = ""
        self.streak = 0
        self.parallel_req = False


_LOCK = threading.Lock()
_SESSIONS: "OrderedDict[str, _SessionState]" = OrderedDict()


def reset_state() -> None:
    """Clear all tracked session streaks (intended for tests and clean reloads)."""
    with _LOCK:
        _SESSIONS.clear()


def _peel_cd(command: str) -> str:
    """Strip one leading ``cd <dir>`` separator prefix."""
    return _CD_PREFIX_RE.sub("", command.strip(), count=1).strip()


def _first_pipeline_tokens(segment: str) -> list[str]:
    """Tokenize the first command in a pipeline, failing open to whitespace split."""
    first = segment.split("|", 1)[0].strip()
    if not first:
        return []
    try:
        tokens = shlex.split(first)
    except ValueError:
        tokens = first.split()
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ASSIGN_RE.match(tok) or tok in ("env", "command", "time"):
            idx += 1
            continue
        break
    return tokens[idx:]


def _is_git_readonly(tokens: list[str]) -> bool:
    """Return True when a git command is a read-only inspection subcommand."""
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("-C", "-c", "--git-dir", "--work-tree"):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return tok in _GIT_READ_SUBS
    return False


def _is_gh_readonly(tokens: list[str]) -> bool:
    """Return True when a gh command is a read-only inspection subcommand."""
    if len(tokens) < 2:
        return False
    sub = tokens[1]
    if sub == "search":
        return True
    if sub == "api":
        write_flags = {"-f", "-F", "--raw-field", "--field", "--input"}
        for i, tok in enumerate(tokens[2:], start=2):
            if tok in ("-X", "--method") and i + 1 < len(tokens):
                if tokens[i + 1].upper() != "GET":
                    return False
            elif tok in write_flags:
                return False
        return True
    return len(tokens) >= 3 and (sub, tokens[2]) in _GH_READ_PAIRS


def _is_sed_readonly(tokens: list[str]) -> bool:
    """Return True for ``sed -n`` reads and False for in-place edits."""
    has_n = False
    for tok in tokens[1:]:
        if tok.startswith("-i") or tok == "--in-place":
            return False
        if tok == "-n" or (tok.startswith("-") and not tok.startswith("--") and "n" in tok[1:]):
            has_n = True
    return has_n


def is_single_readonly_terminal(command: Any) -> bool:
    """Classify whether a terminal command is a single unbatched read-only inspection."""
    if not isinstance(command, str) or not command.strip():
        return False
    peeled = _peel_cd(command)
    if not peeled or _COMPOUND_RE.search(peeled):
        return False
    tokens = _first_pipeline_tokens(peeled)
    if not tokens:
        return False
    verb = os.path.basename(tokens[0])
    if verb in _BATCH_CLIS:
        return False
    if verb in _SIMPLE_READ_VERBS:
        return True
    if verb == "sed":
        return _is_sed_readonly(tokens)
    if verb == "git":
        return _is_git_readonly(tokens)
    if verb == "gh":
        return _is_gh_readonly(tokens)
    return False


def _get_session_state(session_key: str) -> _SessionState:
    state = _SESSIONS.get(session_key)
    if state is None:
        state = _SessionState()
        _SESSIONS[session_key] = state
        while len(_SESSIONS) > MAX_SESSIONS:
            _SESSIONS.popitem(last=False)
    else:
        _SESSIONS.move_to_end(session_key)
    return state


def _record_call(session_key: str, req_id: str, is_single_ro: bool) -> int:
    """Update per-session streak and return the active streak count."""
    with _LOCK:
        state = _get_session_state(session_key)
        if req_id and req_id == state.last_req_id:
            state.parallel_req = True
            state.streak = 0
            return 0
        state.last_req_id = req_id
        state.parallel_req = False
        if not is_single_ro:
            state.streak = 0
            return 0
        state.streak += 1
        return state.streak


def transform_tool_result(
    tool_name: Any = None,
    args: Any = None,
    result: Any = None,
    session_id: Any = None,
    task_id: Any = None,
    api_request_id: Any = None,
    turn_id: Any = None,
    status: Any = None,
    **kwargs: Any,
) -> Optional[str]:
    """Append a compact batching note when single read-only terminal turns repeat."""
    try:
        session_key = str(session_id or task_id or "default")
        req_id = str(api_request_id or turn_id or "")

        if tool_name != "terminal":
            _record_call(session_key, req_id, False)
            return None

        if not isinstance(args, dict) or args.get("background") or not isinstance(result, str):
            _record_call(session_key, req_id, False)
            return None

        if status is not None and status != "ok":
            _record_call(session_key, req_id, False)
            return None

        payload = json.loads(result)
        if not isinstance(payload, dict) or not isinstance(payload.get("output"), str):
            _record_call(session_key, req_id, False)
            return None
        if payload.get("exit_code") not in (0, None):
            _record_call(session_key, req_id, False)
            return None

        single_ro = is_single_readonly_terminal(args.get("command"))
        streak = _record_call(session_key, req_id, single_ro)
        if streak < DEFAULT_THRESHOLD or streak % DEFAULT_THRESHOLD != 0:
            return None

        note = (
            f"\n[batch-nudge: {streak} consecutive single read-only terminal turns — "
            "batch remaining reads/greps/checks in one script or parallel tool calls]"
        )
        updated = dict(payload)
        updated["output"] = payload["output"] + note
        return json.dumps(updated)
    except Exception:
        return None


if Plugin is None:
    def register(ctx: Any) -> None:
        """Entry point for a Hermes that has no plugin SDK yet."""
        ctx.register_hook("transform_tool_result", transform_tool_result)
else:
    plugin = Plugin()

    @plugin.on(tool.transform_result)
    def on_tool_result(ctx, event):
        text = transform_tool_result(
            event.tool_name, event.args, event.result, session_id=event.session_id or "",
            task_id=event.task_id, api_request_id=event.api_request_id or "", turn_id=event.turn_id or "", status=event.status,
        )
        return ReplaceResult(text) if text is not None else None
