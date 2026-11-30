"""Performance and posix_spawn regression tests for workspace-guards."""
import os
import subprocess
import sys
from unittest import mock

import pytest
from workspace_guards import _paths, home_litter_gate, plugin_local_edit_gate


def test_plugin_local_edit_git_uses_posix_spawn_on_posix(tmp_path):
    """Plugin local edit gate git helper uses posix_spawn on POSIX."""
    if os.name != "posix":
        pytest.skip("POSIX only")
    seen = []
    orig = subprocess.Popen._posix_spawn

    def _spy(self, args, executable, *a, **kw):
        seen.append(list(args))
        return orig(self, args, executable, *a, **kw)

    with mock.patch.object(subprocess.Popen, "_posix_spawn", _spy):
        plugin_local_edit_gate._git(tmp_path, "--version")
    assert any(a and a[0] == "git" and "--version" in a for a in seen)


def test_resolved_cwd_does_not_import_terminal_tool_when_unloaded(monkeypatch):
    """Avoid importing tools.terminal_tool on cold path when it is not yet loaded."""
    monkeypatch.delitem(sys.modules, "tools.terminal_tool", raising=False)
    monkeypatch.setattr(home_litter_gate, "_config_cwd", lambda: "/tmp/fallback")
    assert home_litter_gate._resolved_cwd({}, {}) == "/tmp/fallback"
    assert "tools.terminal_tool" not in sys.modules


def test_outside_quote_split_preserves_single_and_double_quotes():
    """Precompiled match(command, index) preserves quote handling without O(N^2) slicing."""
    cmd = "echo 'a;b' && echo \"c;d\"; ls"
    parts = _paths._outside_quote_split(cmd, r"&&|[;\n]")
    assert [p.strip() for p in parts] == ["echo 'a;b'", 'echo "c;d"', "ls"]
