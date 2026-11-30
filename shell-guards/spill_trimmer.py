"""Query-aware, anchor-preserving overflow rescue for spilled terminal outputs.

When a foreground terminal command exceeds Hermes core's ``tool_output.max_bytes``
capture window, core truncates the delivered text to a 40% head / 60% tail slice
and writes the complete, redacted output to ``full_output_path``. Blind head/tail
truncation hides mid-log crashes, stack traces, and test failures, forcing follow-up
turns to re-read the spill file.

This module replaces only that spilled ``output`` field inside
``transform_tool_result`` while preserving every other JSON key (including
``exit_code``, ``cwd``, ``hint``, ``verification_evidence``, and ``full_output_path``
as the native recovery pointer):

- ``record_prompt`` observes ``pre_api_request`` (read-only, always returns ``None``)
  to cache the latest substantive user ask per ``(task_id, session_id)``, stripping
  ``<memory-context>`` blocks and CLI/worker launch wrapper boilerplate.
- ``rescue`` fast-exits on the ~97% of terminal calls without ``"full_output_path"``.
- On spilled calls it fails closed for explicit char/byte slices (``cut -c``,
  ``head -c``, ``tail -c``), pure JSON documents, exhaustive user asks (``whole file``,
  ``line by line``), files over 4 MiB, and successful single-file reads
  (``cat``/``sed``/``head``/``tail``/``nl``/``bat``) with no failure anchors and no
  specific prompt hit in the hidden middle.
- Otherwise it clips runaway non-JSON lines, deduplicates repetitive error floods
  across file paths, pins head/tail and structural failure/summary anchors regardless
  of query wording, scores remaining lines against the captured query plus command
  terms (with identifier splitting and compact coding synonyms), and packs verbatim
  original-order lines strictly inside ``max_bytes``.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_LOCK = threading.Lock()
_MAX_CACHE_ENTRIES = 256
_CACHE_TTL_S = 1800.0
_MAX_SPILL_BYTES = 4 * 1024 * 1024

_PROMPT_BY_KEY: OrderedDict[str, tuple[float, str]] = OrderedDict()

_EXPLICIT_CHAR_SLICE = re.compile(
    r"(?:^|[;&|\n]\s*)(?:cut\s+[^;&|\n]*-c|(?:head|tail)\s+[^;&|\n]*-c)(?=[\s0-9]|$)"
)
_SINGLE_FILE_READ_CMD = re.compile(
    r"^\s*(?:cd\s+[^;&|\n]+&&\s*)?(?:cat|nl|bat|sed|head|tail)\b"
)
_HAS_PIPE_OR_CHAIN = re.compile(r"[|;]|&&|\|\|")
_EXHAUSTIVE_QUERY = re.compile(
    r"\b(?:whole\s+file|entire\s+file|full\s+file|line\s+by\s+line|every\s+line|"
    r"all\s+lines|full\s+output|complete\s+output|verbatim|raw\s+output|"
    r"do\s+not\s+truncate|don't\s+truncate|list\s+every|show\s+everything)\b",
    re.I,
)
_HERMES_SENTINEL = re.compile(r"^__HERMES_(?:PIPE|CWD)_[0-9a-f]+__")
_HERMES_SENTINEL_MULTILINE = re.compile(r"(?m)^__HERMES_(?:PIPE|CWD)_[0-9a-f]+__.*$\n?")
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_WRAPPER_BLOCK_RE = re.compile(
    r"(?is)<memory-context>.*?</memory-context>|"
    r"\[OUT-OF-BAND USER MESSAGE[^\]]*\]|\[/OUT-OF-BAND USER MESSAGE\]|"
    r"\[IMPORTANT:\s*The user launched this CLI session[^\]]*\]|"
    r"\[System(?:\s+note)?:[^\]]*\]"
)
_WRAPPER_LINE_PREFIX = re.compile(
    r"^\s*(?:\[IMPORTANT:|You are an autonomous|You are a worker|Follow the repository|"
    r"Remember to obey|Standing rules?:|Do not skip|NON-NEGOTIABLE:)",
    re.I,
)

_ERROR_ANCHOR = re.compile(
    r"(?:Traceback \(most recent call last\):|"
    r"\b(?:AssertionError|TypeError|NameError|AttributeError|ValueError|KeyError|"
    r"RuntimeError|ImportError|ModuleNotFoundError|OperationalError|SyntaxError|"
    r"ReferenceError|RangeError|IndexError|FileNotFoundError|ZeroDivisionError|"
    r"CalledProcessError|TimeoutError|OSError|PermissionError|ConnectionError)\b|"
    r"(?:^|\s)(?:FAILED|FAIL)\s+\S|"
    r"\berror\s+TS\d+:|ERROR\([^)]+\)|"
    r"^\s*E\s{2,}\S|"
    r"\b(?:panic:|fatal:|CRITICAL|SEVERE)\b|"
    r"(?:^|\s)(?:Error|Exception):\s+\S)"
)
_SUMMARY_ANCHOR = re.compile(
    r"(?:\b\d+\s+failed\b|\b\d+\s+passed\b|"
    r"\bFound\s+\d+\s+errors?\b|"
    r"\bfixable\s+with\b|"
    r"^\s*Tests\s+\d+|^\s*Test Files\s+\d+|"
    r"^===+\s*(?:FAILURES|ERRORS|short test summary)|"
    r"^\s*Finished\s+in\s+\d|"
    r"^\s*\d+\s+files?\s+changed,)"
)
_BLOCK_HEADER = re.compile(
    r"^(?:diff --git\s+|@@\s+-\d+|---\s+[ab]/|\+\+\+\s+[ab]/|"
    r"===+\s+\S|---\s+\S|\s*(?:async\s+)?def\s+\w+|\s*class\s+\w+|"
    r"\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|interface|type)\s+\w+|"
    r"\s*FAIL\s+\S|_+ [a-zA-Z0-9_]+ _+)"
)

_NORM_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b|\b[0-9a-fA-F]{8,}\b")
_NORM_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_NORM_TS = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_NORM_LOC = re.compile(r"(?:\(\d+,\d+\)|:\d+(?::\d+)?)")
_NORM_NUM = re.compile(r"\b\d+\b")
_NORM_PATH = re.compile(r"(?:[\w.@~-]+/)+[\w.@~-]+")

_SYNONYMS: dict[str, tuple[str, ...]] = {
    "undefined": ("not", "defined", "nameerror", "referenceerror", "undeclared", "initialization"),
    "undeclared": ("not", "defined", "declaration", "nameerror", "referenceerror"),
    "mismatch": ("assignable", "incompatible", "typeerror", "ts2345", "ts2322", "expected"),
    "type": ("typeerror", "ts2345", "ts2322", "ts2339", "assignable", "typescript"),
    "database": ("sqlite", "sqlite3", "postgres", "postgresql", "psycopg", "sql", "column", "table", "operationalerror"),
    "db": ("sqlite", "sqlite3", "postgres", "sql", "column", "table", "operationalerror"),
    "crash": ("traceback", "exception", "error", "panic", "fatal", "abort", "failed"),
    "crashed": ("traceback", "exception", "error", "panic", "fatal", "failed"),
    "broke": ("failed", "fail", "error", "exception", "assertionerror", "traceback"),
    "broken": ("failed", "fail", "error", "exception", "assertionerror", "traceback"),
    "fail": ("failed", "failure", "error", "assertionerror", "exception", "traceback"),
    "failed": ("fail", "failure", "error", "assertionerror", "exception", "traceback"),
    "failure": ("fail", "failed", "error", "assertionerror", "exception", "traceback"),
    "missing": ("no", "such", "not", "found", "attributeerror", "keyerror", "filenotfounderror", "modulenotfounderror"),
    "lint": ("eslint", "ruff", "oxlint", "warning", "unused", "fixable", "errors"),
    "unused": ("no-unused-vars", "f401", "f841", "unused"),
    "autofix": ("fixable", "fix"),
    "auto-fixable": ("fixable", "fix"),
    "fixable": ("fix", "errors"),
    "enum": ("attributeerror", "attribute", "member", "valueerror"),
    "null": ("none", "nonetype", "nullpointer", "undefined"),
    "import": ("importerror", "modulenotfounderror", "cannot", "resolve", "module"),
    "timeout": ("timed", "timeout", "timeouterror", "deadline", "124"),
    "permission": ("permissionerror", "eacces", "denied", "403", "401", "unauthorized"),
    "diff": ("diff", "changed", "insertions", "deletions"),
}

_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "for", "of", "in", "on", "to", "is", "are",
    "was", "were", "be", "been", "with", "that", "this", "it", "at", "by", "from",
    "as", "do", "does", "did", "what", "which", "why", "how", "where", "when",
    "can", "could", "would", "should", "me", "my", "our", "your", "please", "check",
    "run", "show", "see", "look", "get", "there", "any", "into", "about", "file",
    "code", "repo", "task", "work", "make", "need", "want", "just", "also", "then",
})

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+")
_CAMEL_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


@dataclass(frozen=True)
class PruneResult:
    """Structured outcome of pruning a single spilled terminal log."""

    output: str
    changed: bool
    reason: str
    raw_bytes: int
    out_bytes: int
    raw_lines: int
    kept_lines: int


def reset_prompt_cache() -> None:
    """Clear cached turn prompts (used by tests for clean isolation)."""
    with _LOCK:
        _PROMPT_BY_KEY.clear()


def _prune_cache_locked(now: float) -> None:
    """Evict stale or overflow entries from the bounded prompt cache."""
    while len(_PROMPT_BY_KEY) > _MAX_CACHE_ENTRIES:
        _PROMPT_BY_KEY.popitem(last=False)
    expired = [k for k, v in _PROMPT_BY_KEY.items() if now - v[0] > _CACHE_TTL_S]
    for k in expired:
        _PROMPT_BY_KEY.pop(k, None)


def strip_prompt_wrappers(raw: str) -> str:
    """Strip memory-context and CLI/worker wrapper boilerplate to keep the real user ask."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw
    mem_idx = text.find("<memory-context>")
    if mem_idx >= 0:
        text = text[:mem_idx]
    text = _WRAPPER_BLOCK_RE.sub(" ", text)
    kept: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if _WRAPPER_LINE_PREFIX.match(s):
            continue
        kept.append(s)
        if sum(len(x) + 1 for x in kept) >= 1200:
            break
    cleaned = "\n".join(kept).strip()
    if cleaned:
        return cleaned[:1200]
    return text.strip()[:1200]


def _content_to_text(content: Any) -> str:
    """Flatten string or multimodal text-part lists into plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        ]
        return "\n".join(parts)
    return ""


def _extract_latest_user_text(user_message: Any, conversation_history: Any) -> str:
    """Return the newest substantive user ask, preferring steered conversation rows."""
    if isinstance(conversation_history, list):
        for msg in reversed(conversation_history):
            if isinstance(msg, dict) and msg.get("role") == "user":
                cleaned = strip_prompt_wrappers(_content_to_text(msg.get("content")))
                if cleaned:
                    return cleaned
    return strip_prompt_wrappers(_content_to_text(user_message))


def record_prompt(
    *,
    session_id: str = "",
    task_id: str = "",
    user_message: Any = "",
    conversation_history: Any = None,
    **kwargs: Any,
) -> None:
    """Read-only ``pre_api_request`` observer that caches the turn's cleaned user ask."""
    try:
        prompt = _extract_latest_user_text(user_message, conversation_history)
        if not prompt:
            return None
        now = time.monotonic()
        with _LOCK:
            for key in (task_id, session_id):
                if key:
                    _PROMPT_BY_KEY[key] = (now, prompt)
                    _PROMPT_BY_KEY.move_to_end(key)
            _prune_cache_locked(now)
    except Exception:
        pass
    return None


def resolve_prompt(task_id: str = "", session_id: str = "") -> str:
    """Look up the most recent cached user prompt for ``task_id`` or ``session_id``."""
    now = time.monotonic()
    with _LOCK:
        for key in (task_id, session_id):
            if not key:
                continue
            entry = _PROMPT_BY_KEY.get(key)
            if entry and (now - entry[0]) <= _CACHE_TTL_S:
                return entry[1]
    return ""


def _command_header(command: str) -> str:
    """Return the command text before any heredoc body."""
    if "<<" not in command:
        return command
    return command.splitlines()[0]


def _is_pure_single_file_read(command: str) -> bool:
    """True when the command header is a plain single-file read without downstream pipes."""
    header = _command_header(command or "").strip()
    if not header or not _SINGLE_FILE_READ_CMD.match(header):
        return False
    without_cd = re.sub(r"^\s*cd\s+[^;&|\n]+&&\s*", "", header)
    return not bool(_HAS_PIPE_OR_CHAIN.search(without_cd))


def _is_pure_json_document(text: str) -> bool:
    """True when *text* is a single complete JSON object or array."""
    stripped = text.strip()
    if len(stripped) < 2:
        return False
    if not ((stripped[0] == "{" and stripped[-1] == "}") or (stripped[0] == "[" and stripped[-1] == "]")):
        return False
    if len(stripped) <= 2_000_000:
        try:
            json.loads(stripped)
            return True
        except Exception:
            return False
    return True


def _is_complete_json_line(line: str) -> bool:
    """True when a single line looks like a complete JSON object or array."""
    stripped = line.strip()
    return len(stripped) >= 2 and (
        (stripped[0] == "{" and stripped[-1] == "}")
        or (stripped[0] == "[" and stripped[-1] == "]")
    )


def _tokenize(text: str) -> list[str]:
    """Split text into lowercase tokens plus camelCase/snake_case/path sub-tokens."""
    out: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        low = raw.lower()
        if len(low) >= 2 and low not in _STOPWORDS:
            out.append(low)
        for part in re.split(r"[/._-]+", raw):
            if not part:
                continue
            for sub in _CAMEL_SPLIT.split(part):
                sub_low = sub.lower()
                if len(sub_low) >= 2 and sub_low != low and sub_low not in _STOPWORDS:
                    out.append(sub_low)
    return out


def _expand_query(query: str, command: str) -> tuple[dict[str, float], list[str], set[str]]:
    """Return weighted terms, literal code/file anchors, and specific user-prompt tokens."""
    weights: dict[str, float] = {}
    exact_anchors: list[str] = []
    specific_prompt_terms: set[str] = set()

    for match in re.findall(
        r"[A-Za-z0-9_.-]+\.[A-Za-z]{1,5}\b|\bTS\d{3,5}\b|\b[A-Z][0-9]{3,4}\b|\b[a-z]+_[a-z0-9_]+\b",
        query + " " + command,
    ):
        ml = match.lower()
        if len(ml) >= 3:
            exact_anchors.append(ml)

    for tok in _tokenize(query):
        weights[tok] = max(weights.get(tok, 0.0), 2.5 if len(tok) >= 4 else 1.5)
        if len(tok) >= 4:
            specific_prompt_terms.add(tok)
        for syn in _SYNONYMS.get(tok, ()):
            weights[syn] = max(weights.get(syn, 0.0), 1.1)

    generic_cmd_tokens = frozenset({
        "python", "python3", "pytest", "pnpm", "npm", "npx", "node", "git", "rg",
        "grep", "cat", "sed", "ruff", "vitest", "tsc", "test", "tests", "run", "check",
    })
    for tok in _tokenize(command):
        if tok in generic_cmd_tokens:
            weights[tok] = max(weights.get(tok, 0.0), 0.35)
        else:
            weights[tok] = max(weights.get(tok, 0.0), 1.2)
            for syn in _SYNONYMS.get(tok, ()):
                weights[syn] = max(weights.get(syn, 0.0), 0.7)

    return weights, list(dict.fromkeys(exact_anchors)), specific_prompt_terms


def _template_sig(line: str) -> str:
    """Normalize paths, locations, hex, UUIDs, timestamps, and numbers for flood dedup."""
    s = line.strip()[:220]
    s = _NORM_UUID.sub("<UUID>", s)
    s = _NORM_TS.sub("<TS>", s)
    s = _NORM_LOC.sub(":<N>", s)
    s = _NORM_PATH.sub("<PATH>", s)
    s = _NORM_HEX.sub("<HEX>", s)
    s = _NORM_NUM.sub("<N>", s)
    return s


def _clip_long_line(line: str, exact_anchors: list[str], max_len: int = 800) -> str:
    """Clip runaway non-JSON lines while preserving head, tail, and any matched anchor window."""
    if len(line) <= max_len or _is_complete_json_line(line):
        return line
    low = line.lower()
    anchor_pos = -1
    for anchor in exact_anchors:
        pos = low.find(anchor)
        if pos >= 0:
            anchor_pos = pos
            break
    head_n = 420
    tail_n = 140
    if head_n < anchor_pos < len(line) - tail_n - 120:
        w_start = max(head_n, anchor_pos - 120)
        w_end = min(len(line) - tail_n, anchor_pos + 160)
        om1 = w_start - head_n
        om2 = (len(line) - tail_n) - w_end
        return (
            f"{line[:head_n]}...[+{om1:,} chars]..."
            f"{line[w_start:w_end]}...[+{om2:,} chars]...{line[-tail_n:]}"
        )
    omitted = len(line) - head_n - tail_n
    return f"{line[:head_n]}...[+{omitted:,} chars clipped]...{line[-tail_n:]}"


def prune_output(
    output: str,
    *,
    query: str = "",
    command: str = "",
    returncode: Optional[int] = 0,
    max_bytes: int = 8000,
    max_line_chars: int = 800,
) -> PruneResult:
    """Prune oversized *output* into ``<= max_bytes`` preserving anchors and query lines."""
    if not isinstance(output, str):
        return PruneResult("", False, "not-str", 0, 0, 0, 0)

    raw_len = len(output)
    target = max(1200, max_bytes - 280)
    raw_line_count = output.count("\n") + 1

    if raw_len <= max_bytes:
        return PruneResult(output, False, "under-trigger", raw_len, raw_len, raw_line_count, raw_line_count)

    header = _command_header(command or "")
    if _EXPLICIT_CHAR_SLICE.search(header):
        return PruneResult(output, False, "explicit-char-slice", raw_len, raw_len, raw_line_count, raw_line_count)

    if query and _EXHAUSTIVE_QUERY.search(query):
        return PruneResult(output, False, "exhaustive-query", raw_len, raw_len, raw_line_count, raw_line_count)

    if _is_pure_json_document(output):
        return PruneResult(output, False, "pure-json", raw_len, raw_len, raw_line_count, raw_line_count)

    raw_lines = [
        line.rsplit("\r", 1)[-1] if "\r" in line else line
        for line in output.replace("\r\n", "\n").split("\n")
    ]
    n = len(raw_lines)
    q_weights, exact_anchors, specific_prompt_terms = _expand_query(query, command)

    if n <= 12:
        clipped = [_clip_long_line(line, exact_anchors, max_line_chars) for line in raw_lines]
        joined = "\n".join(clipped)
        if len(joined) < raw_len - 120:
            return PruneResult(joined, True, "line-clip-only", raw_len, len(joined), n, n)
        return PruneResult(output, False, "too-few-lines", raw_len, raw_len, n, n)

    lines = [_clip_long_line(line, exact_anchors, max_line_chars) for line in raw_lines]
    clipped_joined = "\n".join(lines)
    if len(clipped_joined) <= target and len(clipped_joined) < raw_len - 120:
        return PruneResult(clipped_joined, True, "line-clip-fit", raw_len, len(clipped_joined), n, n)

    has_structural_anchor = any(
        _ERROR_ANCHOR.search(line) or _SUMMARY_ANCHOR.search(line) for line in lines
    )
    if returncode in (0, None) and _is_pure_single_file_read(command) and not has_structural_anchor:
        head_budget = int(max_bytes * 0.4)
        tail_budget = max_bytes - head_budget
        hidden_middle = output[head_budget:-tail_budget] if raw_len > max_bytes else ""
        mid_low = hidden_middle.lower()
        mid_toks = set(_tokenize(hidden_middle))
        has_specific_mid_hit = any(
            term in mid_toks or (len(term) >= 6 and term in mid_low)
            for term in specific_prompt_terms
        )
        if not has_specific_mid_hit:
            return PruneResult(output, False, "single-file-read-no-target", raw_len, raw_len, n, n)

    sigs = [_template_sig(line) for line in lines]
    sig_counts = Counter(sigs)
    sig_seen: dict[str, int] = defaultdict(int)
    sig_last_idx: dict[str, int] = {}
    for idx, sig in enumerate(sigs):
        sig_last_idx[sig] = idx

    line_toks: list[set[str]] = []
    df: Counter[str] = Counter()
    for line in lines:
        toks = set(_tokenize(line))
        line_toks.append(toks)
        for tok in toks:
            if tok in q_weights:
                df[tok] += 1

    enclosing_header: list[int] = [-1] * n
    cur_hdr = -1
    for idx, line in enumerate(lines):
        if _BLOCK_HEADER.match(line):
            cur_hdr = idx
        enclosing_header[idx] = cur_hdr

    scores = [0.0] * n
    pinned: set[int] = set()
    error_indices: list[int] = []

    head_pinned = 0
    for idx in range(n):
        if lines[idx].strip() and not _HERMES_SENTINEL.match(lines[idx]):
            pinned.add(idx)
            scores[idx] += 18.0
            head_pinned += 1
            if head_pinned >= 5:
                break

    tail_pinned = 0
    for idx in range(n - 1, -1, -1):
        if lines[idx].strip() and not _HERMES_SENTINEL.match(lines[idx]):
            pinned.add(idx)
            scores[idx] += 22.0
            tail_pinned += 1
            if tail_pinned >= 8:
                break

    err_sig_kept: dict[str, int] = defaultdict(int)
    for idx, line in enumerate(lines):
        if not line.strip() or _HERMES_SENTINEL.match(line):
            continue
        sig = sigs[idx]
        sig_seen[sig] += 1
        occ = sig_seen[sig]
        total_occ = sig_counts[sig]

        rep_mult = 1.0
        if total_occ >= 6 and occ > 2 and idx != sig_last_idx[sig]:
            rep_mult = 0.08
        elif total_occ >= 4 and occ > 2 and idx != sig_last_idx[sig]:
            rep_mult = 0.25

        if _SUMMARY_ANCHOR.search(line):
            if err_sig_kept[sig] < 3 or idx == sig_last_idx[sig]:
                pinned.add(idx)
                scores[idx] += 40.0 * rep_mult
                err_sig_kept[sig] += 1

        if _ERROR_ANCHOR.search(line):
            error_indices.append(idx)
            if err_sig_kept[sig] < 2 or idx == sig_last_idx[sig]:
                scores[idx] += (32.0 if total_occ <= 10 else 22.0) * rep_mult
                err_sig_kept[sig] += 1
                if total_occ <= 12 or occ == 1 or idx == sig_last_idx[sig]:
                    pinned.add(idx)
            else:
                scores[idx] += 1.5 * rep_mult

        if q_weights:
            q_score = 0.0
            low = line.lower()
            for anchor in exact_anchors:
                if anchor in low:
                    q_score += 18.0
            for tok in line_toks[idx]:
                weight = q_weights.get(tok)
                if weight:
                    idf = math.log(1.0 + (n - df[tok] + 0.5) / (df[tok] + 0.5))
                    q_score += weight * min(4.5, idf)
            if q_score > 0:
                scores[idx] += q_score * rep_mult

        if _BLOCK_HEADER.match(line):
            scores[idx] += 2.0 * rep_mult

    bonus = [0.0] * n
    for idx in range(n):
        sc = scores[idx]
        if sc >= 14.0:
            for delta in (-2, -1, 1, 2):
                nbr = idx + delta
                if 0 <= nbr < n:
                    bonus[nbr] = max(bonus[nbr], sc * (0.45 if abs(delta) == 1 else 0.22))
            hdr = enclosing_header[idx]
            if hdr >= 0 and hdr != idx:
                bonus[hdr] = max(bonus[hdr], sc * 0.65)
                if idx in pinned and sc >= 25.0:
                    pinned.add(hdr)
    for idx in range(n):
        scores[idx] += bonus[idx]

    note_reserve = 95
    budget = max(1000, target - note_reserve)
    selected: set[int] = set()
    used_bytes = 0
    gap_count = 1

    def _marker_overhead(gaps: int) -> int:
        return gaps * 48

    def _try_add(idx: int) -> bool:
        nonlocal used_bytes, gap_count
        if idx in selected:
            return True
        cost = len(lines[idx]) + 1
        left_sel = (idx - 1) in selected or idx == 0
        right_sel = (idx + 1) in selected or idx == n - 1
        delta_gaps = -1 if (left_sel and right_sel) else (0 if (left_sel or right_sel) else 1)
        new_gaps = max(0, gap_count + delta_gaps)
        if used_bytes + cost + _marker_overhead(new_gaps) > budget:
            return False
        selected.add(idx)
        used_bytes += cost
        gap_count = new_gaps
        return True

    for idx in sorted(pinned, key=lambda i: (-scores[i], i)):
        _try_add(idx)

    remaining = [i for i in range(n) if i not in selected and scores[i] > 0.5]
    remaining.sort(key=lambda i: (-scores[i], i))
    for idx in remaining:
        if used_bytes + _marker_overhead(gap_count) >= budget - 40:
            break
        _try_add(idx)

    sorted_sel = sorted(selected)
    for left, right in zip(sorted_sel, sorted_sel[1:]):
        if 1 < (right - left) <= 3:
            gap_cost = sum(len(lines[k]) + 1 for k in range(left + 1, right))
            if gap_cost <= 160 and used_bytes + gap_cost + _marker_overhead(max(0, gap_count - 1)) <= budget:
                for k in range(left + 1, right):
                    selected.add(k)
                used_bytes += gap_cost
                gap_count = max(0, gap_count - 1)

    err_set = set(error_indices)

    def _render(sel: set[int]) -> str:
        parts: list[str] = []
        pos = 0
        while pos < n:
            if pos in sel:
                parts.append(lines[pos])
                pos += 1
            else:
                end = pos
                om_errs = 0
                while end < n and end not in sel:
                    if end in err_set:
                        om_errs += 1
                    end += 1
                om_count = end - pos
                if om_errs > 0:
                    parts.append(f"… {om_count} lines omitted ({om_errs} extra error lines) …")
                else:
                    parts.append(f"… {om_count} lines omitted …")
                pos = end
        return "\n".join(parts)

    body = _render(selected)
    if len(body) > budget:
        droppable = sorted([i for i in selected if i not in pinned], key=lambda i: (scores[i], -i))
        while len(body) > budget and droppable:
            selected.remove(droppable.pop(0))
            body = _render(selected)

    note = f"[spill-trim: {raw_len:,}B -> {len(body):,}B | {n}->{len(selected)} lines kept]"
    final = body + "\n" + note
    if len(final) >= raw_len * 0.92:
        return PruneResult(output, False, "cut-below-min", raw_len, raw_len, n, n)

    return PruneResult(final, True, "pruned", raw_len, len(final), n, len(selected))


_TOOL_OUTPUT_BLOCK_RE = re.compile(r"(?m)^tool_output:\s*\n((?:[ \t]+[^\n]*\n?)*)")
_MAX_BYTES_LINE_RE = re.compile(r"(?m)^[ \t]+max_bytes:\s*(\d+)\b")


def _resolve_max_bytes(override: Optional[int] = None, delivered_len: int = 0) -> int:
    """Resolve ``tool_output.max_bytes`` from active ``HERMES_HOME/config.yaml`` without core imports."""
    if isinstance(override, int) and override >= 2000:
        return override
    try:
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
        cfg = home / "config.yaml"
        if cfg.is_file():
            text = cfg.read_text(encoding="utf-8", errors="replace")
            block = _TOOL_OUTPUT_BLOCK_RE.search(text)
            if block:
                match = _MAX_BYTES_LINE_RE.search(block.group(1))
                if match:
                    val = int(match.group(1))
                    if val >= 2000:
                        return val
    except Exception:
        pass
    if delivered_len >= 2000:
        return min(50_000, max(8000, delivered_len))
    return 50_000


def _strip_ansi(text: str) -> str:
    """Strip ANSI escape sequences using stdlib regex without core imports."""
    return _ANSI_RE.sub("", text)


def rescue(
    *,
    tool_name: str = "",
    args: Optional[dict] = None,
    result: Any = None,
    task_id: str = "",
    session_id: str = "",
    max_bytes: Optional[int] = None,
) -> Optional[str]:
    """Replace blind head/tail truncation on spilled terminal tool results, else ``None``."""
    if tool_name != "terminal" or not isinstance(result, str):
        return None
    if '"full_output_path"' not in result:
        return None

    try:
        payload = json.loads(result)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None

    spill_path_str = payload.get("full_output_path")
    if not isinstance(spill_path_str, str) or not spill_path_str:
        return None

    spill_path = Path(spill_path_str)
    try:
        if not spill_path.is_file() or spill_path.stat().st_size > _MAX_SPILL_BYTES:
            return None
        raw_text = spill_path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None

    raw_text = _HERMES_SENTINEL_MULTILINE.sub("", raw_text)
    raw_text = _strip_ansi(raw_text).strip()
    if not raw_text:
        return None

    delivered = payload.get("output")
    cap = _resolve_max_bytes(max_bytes, delivered_len=len(delivered) if isinstance(delivered, str) else 0)
    command = str((args or {}).get("command") or "")
    returncode = payload.get("exit_code")
    query = resolve_prompt(task_id=task_id, session_id=session_id)

    pruned = prune_output(
        raw_text,
        query=query,
        command=command,
        returncode=returncode if isinstance(returncode, int) else 0,
        max_bytes=cap,
    )
    if not pruned.changed:
        return None

    updated = dict(payload)
    updated["output"] = pruned.output
    total_chars = payload.get("output_total_chars") or pruned.raw_bytes
    updated["truncation_note"] = (
        f"Output exceeded the capture window — kept {pruned.kept_lines}/{pruned.raw_lines} "
        f"high-signal lines ({pruned.out_bytes:,} of {total_chars:,} chars). "
        f"Full redacted output saved to {spill_path_str} — search it with search_files or page it with read_file."
    )
    return json.dumps(updated, ensure_ascii=False)
