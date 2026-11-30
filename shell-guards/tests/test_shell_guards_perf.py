"""Performance and posix_spawn regression tests for shell-guards."""
import os
import subprocess
import time
from unittest import mock

import pytest
import shell_guards
from shell_guards import base_branch_gate, paas_promote_gate, signed_commit_gate


def test_large_heredoc_scales_linearly_not_quadratically():
    """A 12KB heredoc stays linear (<100ms) instead of quadratic (~635ms)."""
    cmd_4k = "python3 - <<'EOF'\n" + ("x = 1\n" * 600) + "EOF"
    cmd_12k = "python3 - <<'EOF'\n" + ("x = 1\n" * 1800) + "EOF"
    shell_guards._pre_tool_call(tool_name="terminal", args={"command": "ls"}, session_id="p", turn_id="0")
    t0 = time.monotonic()
    res = shell_guards._pre_tool_call(tool_name="terminal", args={"command": cmd_12k}, session_id="p", turn_id="1")
    dt_ms = (time.monotonic() - t0) * 1000
    assert res is None or res.get("action") == "modify"
    assert dt_ms < 100.0, f"12KB heredoc took {dt_ms:.1f} ms (expected linear < 100 ms)"
    res4 = shell_guards._pre_tool_call(tool_name="terminal", args={"command": cmd_4k}, session_id="p", turn_id="2")
    assert res4 is None or res4.get("action") == "modify"


def test_git_helpers_use_posix_spawn_on_posix(tmp_path):
    """Git helpers resolve executable and pass close_fds=False so posix_spawn is taken."""
    if os.name != "posix":
        pytest.skip("POSIX only")
    seen = []
    orig = subprocess.Popen._posix_spawn

    def _spy(self, args, executable, *a, **kw):
        seen.append(list(args))
        return orig(self, args, executable, *a, **kw)

    with mock.patch.object(subprocess.Popen, "_posix_spawn", _spy):
        base_branch_gate.default_branch(str(tmp_path))
        signed_commit_gate._run(["git", "--version"], cwd=str(tmp_path))
    assert any(a and a[0] == "git" and "symbolic-ref" in a for a in seen)
    assert any(a and a[0] == "git" and "--version" in a for a in seen)


def test_paas_promote_fast_path_preserves_blocking():
    """Fast-path skips unrelated commands while still blocking des dispatches lacking auto-approval."""
    assert paas_promote_gate.check("terminal", {"command": "echo hello"}) is None
    blocked = paas_promote_gate.check(
        "terminal",
        {"command": "gh workflow run paas-promote.yml -f ENVS=des -f LABELS=foo"},
    )
    assert blocked is not None
