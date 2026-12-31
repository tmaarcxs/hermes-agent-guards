"""Unit tests for the read-streak-guard plugin."""

import importlib.util
import json
from pathlib import Path

from hermes_sdk.hooks import ToolResultReady

PLUGIN_PATH = Path(__file__).resolve().parent.parent / "__init__.py"


def _load_plugin():
    spec = importlib.util.spec_from_file_location("read_streak_guard_under_test", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.reset_state()
    return module


def _ok_result(text: str = "ok") -> str:
    return json.dumps({"output": text, "exit_code": 0, "error": None})


def test_registers_canonical_hook_name():
    mod = _load_plugin()
    assert mod.plugin.declarations()["provides_hooks"] == ["transform_tool_result"]


def test_the_sdk_hook_replaces_the_third_result():
    mod = _load_plugin()
    replies = [
        mod.on_tool_result(None, ToolResultReady(
            tool_name="terminal", args={"command": f"cat {n}"}, result=_ok_result(),
            session_id="sdk", api_request_id=f"r{n}", status="ok",
        ))
        for n in range(3)
    ]
    assert replies[:2] == [None, None]
    assert "batch-nudge: 3" in json.loads(replies[2].text)["output"]


def test_nudges_on_third_and_sixth_consecutive_single_readonly_turns():
    mod = _load_plugin()
    cmds = [
        "cat a.py",
        "cd /tmp/repo && git show origin/main:src/a.py | sed -n '1,120p'",
        "rg foo src/",
        "git log -n 5",
        "gh pr view 42",
        "ls -la src/",
    ]
    outputs = []
    for i, cmd in enumerate(cmds, 1):
        res = mod.transform_tool_result(
            tool_name="terminal",
            args={"command": cmd},
            result=_ok_result(f"line {i}"),
            session_id="sess-1",
            api_request_id=f"req-{i}",
            status="ok",
        )
        outputs.append(res)

    assert outputs[0] is None
    assert outputs[1] is None
    assert outputs[2] is not None
    p3 = json.loads(outputs[2])
    assert "3 consecutive single read-only terminal turns" in p3["output"]
    assert p3["exit_code"] == 0
    assert outputs[3] is None
    assert outputs[4] is None
    assert outputs[5] is not None
    assert "6 consecutive single read-only terminal turns" in json.loads(outputs[5])["output"]


def test_parallel_calls_same_request_reset_streak():
    mod = _load_plugin()
    assert mod.transform_tool_result("terminal", {"command": "cat a.py"}, _ok_result(), session_id="s", api_request_id="r1", status="ok") is None
    assert mod.transform_tool_result("terminal", {"command": "cat b.py"}, _ok_result(), session_id="s", api_request_id="r2", status="ok") is None
    assert mod.transform_tool_result("terminal", {"command": "cat c.py"}, _ok_result(), session_id="s", api_request_id="r2", status="ok") is None
    assert mod.transform_tool_result("terminal", {"command": "cat d.py"}, _ok_result(), session_id="s", api_request_id="r3", status="ok") is None


def test_compound_batch_clis_writes_and_errors_reset_streak():
    mod = _load_plugin()
    resetters = [
        ("terminal", {"command": "cat a.py && cat b.py"}, _ok_result(), "ok"),
        ("terminal", {"command": "repo-read --files a.py b.py"}, _ok_result(), "ok"),
        ("terminal", {"command": "gh-ctx pr 12"}, _ok_result(), "ok"),
        ("terminal", {"command": "sed -i '' 's/a/b/' a.py"}, _ok_result(), "ok"),
        ("terminal", {"command": "cat a.py > out.txt"}, _ok_result(), "ok"),
        ("terminal", {"command": "python3 - <<'EOF'\nprint(1)\nEOF"}, _ok_result(), "ok"),
        ("terminal", {"command": "cat a.py"}, json.dumps({"output": "err", "exit_code": 1}), "error"),
        ("skill_view", {"name": "git-ops"}, "{}", "ok"),
    ]
    for idx, (tname, targs, tres, st) in enumerate(resetters):
        sid = f"reset-{idx}"
        assert mod.transform_tool_result("terminal", {"command": "cat 1"}, _ok_result(), session_id=sid, api_request_id="r1", status="ok") is None
        assert mod.transform_tool_result("terminal", {"command": "cat 2"}, _ok_result(), session_id=sid, api_request_id="r2", status="ok") is None
        assert mod.transform_tool_result(tname, targs, tres, session_id=sid, api_request_id="r3", status=st) is None
        assert mod.transform_tool_result("terminal", {"command": "cat 4"}, _ok_result(), session_id=sid, api_request_id="r4", status="ok") is None


def test_fails_open_on_malformed_inputs():
    mod = _load_plugin()
    assert mod.transform_tool_result("terminal", None, "not-json", session_id="bad", api_request_id="r1") is None
    assert mod.transform_tool_result("terminal", {"command": 123}, _ok_result(), session_id="bad", api_request_id="r2") is None
    assert mod.transform_tool_result("terminal", {"command": "cat a", "background": True}, _ok_result(), session_id="bad", api_request_id="r3") is None
