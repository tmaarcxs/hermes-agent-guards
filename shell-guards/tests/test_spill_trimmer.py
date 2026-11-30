"""Tests for shell-guards spilled-output rescue on transform_tool_result."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

guards = sys.modules["shell_guards"]
st = guards.spill_trimmer
transform = guards._transform_tool_result
observe = guards._pre_api_request


@pytest.fixture(autouse=True)
def _clean_prompt_cache():
    st.reset_prompt_cache()
    yield
    st.reset_prompt_cache()


def _make_spilled_payload(spill_path: Path, raw_text: str, *, exit_code: int = 0) -> str:
    spill_path.write_text(raw_text, encoding="utf-8")
    head = raw_text[:3200]
    tail = raw_text[-4800:]
    return json.dumps({
        "output": head + "\n... [OUTPUT TRUNCATED] ...\n" + tail,
        "exit_code": exit_code,
        "error": None,
        "output_total_chars": len(raw_text),
        "full_output_path": str(spill_path),
        "truncation_note": f"Full output saved to {spill_path}",
    })


def _noisy_log_with_mid_crash() -> str:
    lines = [f"2026-11-30T10:00:{i % 60:02d}Z INFO worker step {i} completed normally" for i in range(420)]
    lines[195] = "Traceback (most recent call last):"
    lines[196] = '  File "demo/db_query.py", line 88, in fetch_task'
    lines[197] = "sqlite3.OperationalError: no such column: workspace_spec"
    return "\n".join(lines) + "\n"


def test_rescues_buried_mid_log_error_with_indirect_prompt_and_preserves_spill_pointer(tmp_path):
    """Indirect synonym query and structural pinning recover hidden mid-log crashes within max_bytes."""
    raw = _noisy_log_with_mid_crash()
    spill = tmp_path / "spill-crash.log"
    payload = _make_spilled_payload(spill, raw, exit_code=1)

    observe(
        session_id="sess-1",
        task_id="task-1",
        user_message="why did the database lookup crash?",
        conversation_history=[{"role": "user", "content": "why did the database lookup crash?"}],
    )
    rewritten = transform(
        tool_name="terminal",
        args={"command": "python3 demo/run_jobs.py"},
        result=payload,
        task_id="task-1",
        session_id="sess-1",
    )
    assert isinstance(rewritten, str)
    data = json.loads(rewritten)
    assert data["exit_code"] == 1
    assert data["full_output_path"] == str(spill)
    assert data["output_total_chars"] == len(raw)
    assert "sqlite3.OperationalError: no such column: workspace_spec" in data["output"]
    assert "Traceback (most recent call last):" in data["output"]
    assert "[spill-trim:" in data["output"]
    assert len(data["output"]) <= 8000
    assert str(spill) in data["truncation_note"]


def test_rescues_buried_error_even_without_recorded_prompt(tmp_path):
    """Structural failure anchors still recover buried errors when pre_api_request has not fired."""
    raw = _noisy_log_with_mid_crash()
    spill = tmp_path / "spill-noprompt.log"
    payload = _make_spilled_payload(spill, raw, exit_code=1)

    rewritten = transform(
        tool_name="terminal",
        args={"command": "pytest tests/test_jobs.py"},
        result=payload,
        task_id="task-cold",
        session_id="sess-cold",
    )
    assert isinstance(rewritten, str)
    data = json.loads(rewritten)
    assert "sqlite3.OperationalError: no such column: workspace_spec" in data["output"]
    assert len(data["output"]) <= 8000


def test_deduplicates_error_flood_across_paths_so_distinct_error_survives(tmp_path):
    """Hundreds of repeated TS2686 errors across many files do not starve a distinct TS2345 error."""
    lines = [
        f"src/components/widget_{i:03d}.tsx({i + 1},4): error TS2686: 'React' refers to a UMD global, but the current file is a module."
        for i in range(450)
    ]
    lines[230] = "src/shared/recovery.test.ts(136,36): error TS2345: Argument of type 'Mock' is not assignable to parameter."
    raw = "\n".join(lines) + "\n"
    spill = tmp_path / "spill-tsc.log"
    payload = _make_spilled_payload(spill, raw, exit_code=2)

    observe(session_id="s-ts", task_id="t-ts", user_message="what non-React type mismatch errors exist")
    rewritten = transform(
        tool_name="terminal",
        args={"command": "tsc --noEmit"},
        result=payload,
        task_id="t-ts",
        session_id="s-ts",
    )
    assert isinstance(rewritten, str)
    data = json.loads(rewritten)
    assert "error TS2345:" in data["output"]
    assert "error TS2686:" in data["output"]
    assert len(data["output"]) <= 8000


def test_strips_cli_worker_wrapper_boilerplate_and_memory_context():
    """Wrapper envelopes and memory-context blocks are removed before query scoring."""
    wrapped = (
        "[IMPORTANT: The user launched this CLI session with custom automation flags.]\n"
        "You are an autonomous worker executing a card.\n"
        "Follow the repository conventions strictly.\n"
        "Fix billing_ledger_drift in checkout_service.py when retrying invoices.\n"
        "<memory-context>\n"
        "Old unrelated memory mentioning alpha_legacy_token.\n"
        "</memory-context>\n"
    )
    cleaned = st.strip_prompt_wrappers(wrapped)
    assert "billing_ledger_drift" in cleaned
    assert "checkout_service.py" in cleaned
    assert "launched this CLI session" not in cleaned
    assert "autonomous worker" not in cleaned
    assert "alpha_legacy_token" not in cleaned


def test_mid_turn_steering_overrides_initial_user_message(tmp_path):
    """Newest user row in conversation_history takes precedence over the turn's first prompt."""
    lines = [f"step {i}: ordinary diagnostic output payload line" for i in range(500)]
    lines[150] = "MARKER_ALPHA: alpha_widget_config = 42"
    lines[260] = "MARKER_BETA: beta_ledger_reconcile_delta = 999"
    raw = "\n".join(lines) + "\n"
    spill = tmp_path / "spill-steer.log"
    payload = _make_spilled_payload(spill, raw, exit_code=0)

    observe(
        session_id="s-steer",
        task_id="t-steer",
        user_message="inspect alpha_widget_config",
        conversation_history=[
            {"role": "user", "content": "inspect alpha_widget_config"},
            {"role": "assistant", "content": "checking..."},
            {"role": "user", "content": "actually check beta_ledger_reconcile_delta instead"},
        ],
    )
    rewritten = transform(
        tool_name="terminal",
        args={"command": "python3 inspect_state.py"},
        result=payload,
        task_id="t-steer",
        session_id="s-steer",
    )
    assert isinstance(rewritten, str)
    data = json.loads(rewritten)
    assert "MARKER_BETA: beta_ledger_reconcile_delta = 999" in data["output"]
    assert len(data["output"]) <= 8000


def test_single_file_read_guard_fails_closed_without_errors_or_middle_query_hit(tmp_path):
    """Error-free single-file cat/sed spills stay untouched unless the user asked about hidden lines."""
    lines = [f"export const ROW_{i:03d} = 'ordinary source code entry number {i}';" for i in range(420)]
    lines[210] = "export function reconcileStaleInvoiceBatch(items: string[]) { return items.length; }"
    raw = "\n".join(lines) + "\n"
    spill = tmp_path / "spill-source.log"
    payload = _make_spilled_payload(spill, raw, exit_code=0)

    observe(session_id="s-cat", task_id="t-cat", user_message="read the module")
    untouched = transform(
        tool_name="terminal",
        args={"command": "cat src/invoice_table.ts"},
        result=payload,
        task_id="t-cat",
        session_id="s-cat",
    )
    assert untouched is None

    observe(session_id="s-cat2", task_id="t-cat2", user_message="how does reconcileStaleInvoiceBatch work?")
    rescued = transform(
        tool_name="terminal",
        args={"command": "cat src/invoice_table.ts"},
        result=payload,
        task_id="t-cat2",
        session_id="s-cat2",
    )
    assert isinstance(rescued, str)
    data = json.loads(rescued)
    assert "reconcileStaleInvoiceBatch" in data["output"]
    assert len(data["output"]) <= 8000


def test_negative_controls_fail_closed(tmp_path):
    """Pure JSON, explicit -c slices, exhaustive asks, non-spilled calls, and oversized spills stay untouched."""
    raw = _noisy_log_with_mid_crash()
    spill = tmp_path / "spill-neg.log"
    payload = _make_spilled_payload(spill, raw, exit_code=0)

    assert transform(tool_name="terminal", args={"command": "echo ok"}, result='{"output": "ok", "exit_code": 0}') is None
    assert transform(tool_name="read_file", args={"path": "a.py"}, result=payload) is None
    assert transform(tool_name="terminal", args={"command": "cat x"}, result={"not": "a str"}) is None
    assert transform(tool_name="terminal", args={"command": "cat x"}, result='{"full_output_path": "/no/such/file.log"}') is None

    assert transform(tool_name="terminal", args={"command": "head -c 12000 big.log"}, result=payload) is None
    assert transform(tool_name="terminal", args={"command": "cut -c1-12000 big.log"}, result=payload) is None

    observe(session_id="s-exh", task_id="t-exh", user_message="review the entire file line by line")
    assert transform(
        tool_name="terminal",
        args={"command": "python3 dump.py"},
        result=payload,
        task_id="t-exh",
        session_id="s-exh",
    ) is None

    json_spill = tmp_path / "spill-json.log"
    big_json = json.dumps({"items": [{"id": i, "label": f"row_{i}"} for i in range(400)]}, indent=2)
    json_payload = _make_spilled_payload(json_spill, big_json, exit_code=0)
    assert transform(
        tool_name="terminal",
        args={"command": "curl -s https://example.test/api"},
        result=json_payload,
        task_id="t-json",
        session_id="s-json",
    ) is None


def test_poll_rewrite_takes_precedence_over_spill_rescue(tmp_path, monkeypatch):
    """Promoted-process poll note rewriting runs first on transform_tool_result."""
    monkeypatch.setattr(guards._policy, "configured_worker", lambda: "worker")
    raw = _noisy_log_with_mid_crash()
    spill = tmp_path / "spill-poll.log"
    spill.write_text(raw, encoding="utf-8")
    poll_payload = json.dumps({
        "session_id": "proc_1",
        "command": "python3 big.py",
        "status": "running",
        "full_output_path": str(spill),
        "promoted_from_foreground": (
            "Requested foreground timeout 900s exceeds the 600s cap, so this command was started "
            "as a tracked background process instead of being refused. Do NOT re-run it. "
            'This session cannot receive completion notifications, so poll it with '
            'process(action="poll", session_id=...) until it exits.'
        ),
    })
    rewritten = transform(
        tool_name="terminal",
        args={"command": "python3 big.py"},
        result=poll_payload,
        task_id="t-poll",
        session_id="s-poll",
    )
    assert isinstance(rewritten, str)
    data = json.loads(rewritten)
    assert 'process_manage(action="wait", session_id=<session_id>)' in data["promoted_from_foreground"]
    assert "[spill-trim:" not in rewritten


def test_e2e_real_hermes_terminal_tool_rescues_spilled_log(tmp_path):
    """Real Hermes PluginManager and handle_function_call('terminal') in a clean child subprocess."""
    import os
    import shutil
    import subprocess

    core = Path(os.environ.get("HERMES_SPILL_E2E_CORE", Path.home() / ".hermes/hermes-agent"))
    if not (core / "model_tools.py").is_file() or not (core / "hermes_cli/plugins.py").is_file():
        pytest.skip("Requires the installed Hermes runtime checkout")

    home = tmp_path / "isolated_home"
    plugin_dest = home / "plugins" / "shell-guards"
    plugin_src = Path(__file__).resolve().parents[1]
    shutil.copytree(
        plugin_src,
        plugin_dest,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
    )
    (home / "config.yaml").write_text(
        "approvals:\n  mode: off\ntool_output:\n  max_bytes: 8000\n"
        "plugins:\n  enabled:\n    - shell-guards\n",
        encoding="utf-8",
    )
    log_file = tmp_path / "buried_crash.log"
    log_file.write_text(_noisy_log_with_mid_crash(), encoding="utf-8")

    driver = tmp_path / "e2e_driver.py"
    driver.write_text(
        "import json, sys\n"
        f"sys.path.insert(0, {str(core)!r})\n"
        "import hermes_cli.plugins as hp\n"
        "from model_tools import handle_function_call\n"
        "mgr = hp.PluginManager()\n"
        "mgr.discover_and_load()\n"
        "hp._plugin_manager = mgr\n"
        "hp._delivery_manager = lambda: mgr\n"
        "mgr.invoke_hook('pre_api_request', session_id='e2e-sess', task_id='e2e-task', "
        "user_message='why did the database lookup crash?', "
        "conversation_history=[{'role': 'user', 'content': 'why did the database lookup crash?'}])\n"
        f"res = handle_function_call('terminal', {{'command': 'cat ' + {str(log_file)!r}}}, task_id='e2e-task')\n"
        "print('SPILL_E2E_RESULT=' + res)\n",
        encoding="utf-8",
    )
    env = dict(os.environ, HERMES_HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run([sys.executable, str(driver)], capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    prefix = "SPILL_E2E_RESULT="
    lines = [line[len(prefix):] for line in proc.stdout.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1, proc.stdout + "\n" + proc.stderr
    data = json.loads(lines[0])
    assert data["exit_code"] == 0
    assert "sqlite3.OperationalError: no such column: workspace_spec" in data["output"]
    assert "[spill-trim:" in data["output"]
    assert len(data["output"]) <= 8000
    assert Path(data["full_output_path"]).exists()
    assert str(home) in str(data["full_output_path"])


def test_multimodal_user_content_and_cr_progress_frames_and_yaml_cap_scoping(tmp_path, monkeypatch):
    """Multimodal prompt lists, carriage-return progress redraws, and scoped config.yaml parsing work."""
    home = tmp_path / "cfg_home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "tool_output:\n  max_lines: 200\nother_section:\n  max_bytes: 999999\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert st._resolve_max_bytes(delivered_len=8120) == 8120

    (home / "config.yaml").write_text(
        "tool_output:\n  max_bytes: 9000\nother_section:\n  max_bytes: 999999\n",
        encoding="utf-8",
    )
    assert st._resolve_max_bytes(delivered_len=8120) == 9000

    observe(
        session_id="s-mm",
        task_id="t-mm",
        user_message=[{"type": "image_url", "image_url": {}}, {"type": "text", "text": "why did database lookup crash?"}],
    )
    assert "database lookup crash" in st.resolve_prompt(task_id="t-mm")

    progress_lines = [f"downloading 10%\rdownloading 50%\rdownloading 100% step {i}" for i in range(420)]
    progress_lines[200] = "sqlite3.OperationalError: no such column: workspace_spec"
    raw = "\n".join(progress_lines) + "\n"
    res = st.prune_output(raw, query="database lookup crash", command="python3 sync.py", max_bytes=8000)
    assert res.changed
    assert "sqlite3.OperationalError: no such column: workspace_spec" in res.output
    assert "downloading 10%" not in res.output
    assert len(res.output) <= 8000
