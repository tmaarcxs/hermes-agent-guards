"""Block a paas-promote dispatch to des that lacks the auto-approval label.

Applies in every process (lead and workers): a ``terminal`` command whose statement
dispatches the ``paas-promote`` workflow (``gh workflow run paas-promote`` or
``paas-promote.yml``) and whose inputs name ``des`` while ``LABELS`` does not contain
``auto-approval`` is blocked. The motivating incident: a dispatch without the label
produced a deployment pull request that stayed open for 45 minutes because only
``auto-approval`` makes the bot merge it, and nobody noticed because the worker only
heartbeated.

Inputs are read from ``-f``/``--field`` KEY=VALUE flags (value single-quoted or bare)
and from leading environment assignments of the dispatch statement
(``SUPRAENVS=des gh ...``; ``env``-wrapped dispatches are out of scope). ``SUPRAENVS``
is the comma/space-separated target list and defaults to ``des`` when absent or empty,
so the incident shape is blocked without naming it; a PRE-only or PRO-only dispatch is
a different promotion path and passes. ``LABELS`` items are compared case-insensitively
as whole tokens, so ``auto-approval,x`` or any case variant passes while a lookalike
substring inside another token does not. The block message names the missing label and
gives the exact corrected ``-f LABELS=...`` flag built from the dispatch's own value;
later flags win on a duplicated key.

Statements are the text between ``&&``, ``;``, ``|``, newlines and ``(``, stripped; a
statement blocks only when its head, after optional ``KEY=VALUE`` assignments, is the
dispatch, so ``echo``ing the workflow name or mentioning it inside a quoted string
passes. Deliberately out of scope (it catches slips, not deliberate evasion): shell
expansion in any value or outside quotes (``$``, backticks), unbalanced quotes,
file-based field payloads (``-F file``/``--field-file``, contents unreadable here), and
dispatches wrapped in ``env`` or another program — those fail open, as does any
unexpected parsing error.
"""

import json
import re
from typing import Optional

LABEL = "auto-approval"
DEFAULT_ENV = "des"

MESSAGE = (
    "agent-guards blocked terminal: a paas-promote dispatch that targets des without the "
    "'auto-approval' label produces a deployment pull request that stays open until someone "
    "notices — only 'auto-approval' makes the bot merge it (the release path always carries "
    "it). Add the label to the dispatch: {flag}."
)

_SINGLE = "\x01"
_DOUBLE = "\x02"
_QUOTED = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
_DYNAMIC = re.compile(r"[$`]")
_STATEMENTS = re.compile(r"&&|[;&|\n(]")
_LEAD = re.compile(rf"(?:[A-Za-z_][A-Za-z0-9_]*=(?:\x01[^\x01]*\x01|\x02[^\x02]*\x02|[^\s;&|]*)[ \t]+)*")
_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([^\s;&|]*)")
_FIELD = re.compile(r"(?:-f|--field)[ =]([A-Za-z_][A-Za-z0-9_]*)=(\x01[^\x01]*\x01|\x02[^\x02]*\x02|[^\s;&|]*)")
_BLOB_FIELD = re.compile(r"(?:-f|--field)[ =](\x01[^\x01]*\x01|\x02[^\x02]*\x02)")
_DISPATCH = re.compile(r"gh\s+workflow\s+run\s+(?:\S+[ \t]+)*?paas-promote(?:\.ya?ml)?(?![\w.-])")
_CURL_DISPATCH = re.compile(
    r"curl\s+(?:-[A-Za-z]+\s+)*"
    r"(?:-X\s*POST\s+|--request\s+POST\s+)?"
    r"https?://[^\s;\n]*api\.github\.com/repos/[^\s;\n]*/actions/workflows/"
    r"paas-promote(?:\.ya?ml)?/dispatches\b")
_JSON_PAYLOAD = re.compile(r"\s(?:-d|--data(?:-raw|-binary|-ascii)?)\s*(\x01[^\x01]*\x01|\x02[^\x02]*\x02|\S+)")
_FILE_FIELD = re.compile(r"(?:^|\s)--field-file[ =]\S+|(?:^|\s)-F[ =]\S+|\b-F\S+")
_JSON_LABEL_MESSAGE = (
    "agent-guards blocked terminal: a paas-promote dispatch to des without the \"LABELS\":\"auto-approval\" "
    "input produces a deployment pull request that stays open until someone notices — only the label "
    'makes the bot merge it. Add it to the JSON body: -d \'{{...,"LABELS":"auto-approval"}}\'.'
)


class _Unanalyzable(Exception):
    """A command shape this gate deliberately does not interpret."""


def _mask(command: str) -> str:
    """Quoted spans wrapped in sentinels so shell syntax inside them cannot act as code."""
    opener = lambda match: (_SINGLE if match.group(0)[0] == "'" else _DOUBLE) + match.group(0)[1:-1] + (_SINGLE if match.group(0)[0] == "'" else _DOUBLE)
    return _QUOTED.sub(opener, command)


def _unmask(raw: str) -> str:
    """The literal value of a sentinel-wrapped or bare token, before expansion checks."""
    if raw[:1] in (_SINGLE, _DOUBLE) and raw[-1:] == raw[:1]:
        return raw[1:-1]
    return raw


def _decode(raw: str) -> str:
    """The literal value of one field: strip sentinels, reject expansion shapes.

    An empty value means the flag carried none (``-f LABELS=``): treated as empty,
    not as a parse failure.
    """
    value = _unmask(raw)
    if raw.startswith(_DOUBLE) and _DYNAMIC.search(value):
        raise _Unanalyzable("shell expansion inside the double-quoted value")
    if not raw.startswith((_SINGLE, _DOUBLE)) and _DYNAMIC.search(value):
        raise _Unanalyzable("shell expansion in an unquoted value")
    return value


def _inputs(masked: str) -> dict[str, str]:
    """Every KEY=VALUE input of the dispatch: leading assignments, then ``-f`` flags."""
    fields: dict[str, str] = {}
    lead = _LEAD.match(masked)
    if lead:
        for key, raw in _ASSIGN.findall(lead.group(0)):
            fields[key.upper()] = _decode(raw)
    quoted_masked = _BLOB_FIELD.sub(" ", masked)
    for key, raw in _FIELD.findall(quoted_masked):
        fields[key.upper()] = _decode(raw)
    for blob in _BLOB_FIELD.findall(masked):
        pair = _decode(blob)
        name, sep, value = pair.partition("=")
        if sep and name.isidentifier():
            fields[name.upper()] = value
    return fields


def _json_inputs(masked: str) -> Optional[dict[str, str]]:
    """The ``inputs`` object of a dispatch JSON payload, when parsable.

    The payload is the ``-d``/``--data*`` argument: a quoted blob, so it is
    decoded as one literal (single-quoted bodies carry no double-quote
    expansion and vice versa). A body with shell expansion, unbalanced quotes
    or no JSON shape is out of scope and raises. ``inputs`` absent means the
    endpoint defaults (``des`` target with no label) — the incident shape.
    """
    match = _JSON_PAYLOAD.search(masked)
    if not match:
        return None
    body = _decode(match.group(1))
    try:
        data = json.loads(body)
    except ValueError:
        raise _Unanalyzable("payload is not JSON")
    if not isinstance(data, dict):
        raise _Unanalyzable("payload is not a JSON object")
    inputs = data.get("inputs")
    if inputs is None:
        return {}
    if not isinstance(inputs, dict):
        raise _Unanalyzable("inputs is not a JSON object")
    return {str(key).upper(): value for key, value in inputs.items()
            if isinstance(value, str)}


def _decision(fields: dict[str, str]) -> Optional[str]:
    raw_envs = fields.get("SUPRAENVS", "").strip()
    envs = [item.lower() for item in re.split(r"[,\s]+", raw_envs) if item] if raw_envs else [DEFAULT_ENV]
    if "des" not in envs:
        return None
    labels = [item.lower() for item in re.split(r"[,\s]+", fields.get("LABELS", "").strip()) if item]
    if LABEL in labels:
        return None
    given = fields.get("LABELS", "").strip()
    corrected = f"{given},{LABEL}" if given else LABEL
    return MESSAGE.format(flag=f"-f LABELS={corrected}")


def _json_decision(fields: Optional[dict[str, str]]) -> Optional[str]:
    """The curl-shape label check: same whole-token rule, JSON message."""
    if fields is None:
        return None
    raw_envs = str(fields.get("SUPRAENVS", "")).strip()
    envs = [item.lower() for item in re.split(r"[,\s]+", raw_envs) if item] if raw_envs else [DEFAULT_ENV]
    if "des" not in envs:
        return None
    labels = [item.lower().strip() for item in re.split(r"[,\s]+", str(fields.get("LABELS", "")).strip()) if item.strip()]
    if LABEL in labels:
        return None
    return _JSON_LABEL_MESSAGE.format()


def _statement_block(statement: str) -> Optional[str]:
    masked = _mask(statement.strip())
    stripped_of_quotes = re.sub(r"[\x01\x02]", "", masked)
    lead = _LEAD.match(masked)
    is_dispatch = _DISPATCH.match(masked, len(lead.group(0)) if lead else 0) is not None
    is_curl = _CURL_DISPATCH.search(masked) is not None
    if not (is_dispatch or is_curl):
        return None
    if "'" in stripped_of_quotes or (is_dispatch and '"' in stripped_of_quotes):
        raise _Unanalyzable("unbalanced quote")
    if _DYNAMIC.search(stripped_of_quotes):
        raise _Unanalyzable("shell expansion outside a quoted value")
    if _FILE_FIELD.search(stripped_of_quotes):
        raise _Unanalyzable("file-based field payload, contents unreadable here")
    if is_dispatch:
        return _decision(_inputs(masked))
    return _json_decision(_json_inputs(masked))


def check(tool_name: str, args) -> Optional[str]:
    """``pre_tool_call``: block the incident dispatch shape, fail open on everything else."""
    if tool_name != "terminal" or not isinstance(args, dict):
        return None
    command = str(args.get("command") or "")
    if "paas-promote" not in command:
        return None
    try:
        for statement in _STATEMENTS.split(command):
            if "paas-promote" not in statement:
                continue
            blocked = _statement_block(statement)
            if blocked:
                return blocked
    except _Unanalyzable:
        return None
    except Exception:
        return None
    return None
