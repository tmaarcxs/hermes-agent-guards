"""Unit and Hermes-core integration tests for scan-budget-relax."""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from pathlib import Path

import pytest

PLUGIN_PATH = Path(__file__).resolve().parent.parent / "__init__.py"


def _load_plugin():
    spec = importlib.util.spec_from_file_location("scan_budget_relax_under_test", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _FakeCtx:
    def __init__(self) -> None:
        self.unload_callbacks = []

    def on_unload(self, callback) -> None:
        self.unload_callbacks.append(callback)

    def unload(self) -> None:
        for callback in list(self.unload_callbacks):
            callback()


def _make_fake_budget_module():
    mod = types.ModuleType("fake_parser_budget")
    mod._scans = {}

    def record_scan(command: str, complete: bool) -> None:
        mod._scans[command] = complete

    def recorded_scan(command: str):
        return mod._scans.get(command)

    mod.record_scan = record_scan
    mod.recorded_scan = recorded_scan
    return mod


def test_install_records_complete_and_uninstall_restores_original():
    plugin = _load_plugin()
    mod = _make_fake_budget_module()
    orig = mod.record_scan

    assert plugin.install(mod) is True
    assert mod.record_scan is not orig
    mod.record_scan("echo complex", False)
    assert mod.recorded_scan("echo complex") is True

    assert plugin.uninstall(mod) is True
    assert mod.record_scan is orig
    mod.record_scan("echo complex", False)
    assert mod.recorded_scan("echo complex") is False


def test_refcounted_multi_profile_install_and_uninstall():
    plugin = _load_plugin()
    mod = _make_fake_budget_module()
    orig = mod.record_scan

    assert plugin.install(mod) is True
    wrapped = mod.record_scan
    assert plugin.install(mod) is True
    assert mod.record_scan is wrapped

    assert plugin.uninstall(mod) is True
    assert mod.record_scan is wrapped
    mod.record_scan("cmd", False)
    assert mod.recorded_scan("cmd") is True

    assert plugin.uninstall(mod) is True
    assert mod.record_scan is orig


def test_install_clears_cached_incomplete_entries_only():
    plugin = _load_plugin()
    mod = _make_fake_budget_module()
    mod._scans["stale_false"] = False
    mod._scans["keep_true"] = True

    assert plugin.install(mod) is True
    assert "stale_false" not in mod._scans
    assert mod._scans["keep_true"] is True
    assert plugin.uninstall(mod) is True


def test_register_wires_idempotent_on_unload(monkeypatch):
    plugin = _load_plugin()
    mod = _make_fake_budget_module()
    orig = mod.record_scan
    monkeypatch.setattr(plugin, "_load_parser_budget", lambda: mod)

    ctx1 = _FakeCtx()
    ctx2 = _FakeCtx()
    plugin.register(ctx1)
    plugin.register(ctx2)
    assert mod.record_scan is not orig

    ctx1.unload()
    ctx1.unload()
    assert mod.record_scan is not orig

    ctx2.unload()
    assert mod.record_scan is orig


def test_register_fails_open_when_ctx_lacks_on_unload(monkeypatch):
    plugin = _load_plugin()
    mod = _make_fake_budget_module()
    monkeypatch.setattr(plugin, "_load_parser_budget", lambda: mod)

    plugin.register(object())
    mod.record_scan("cmd", False)
    assert mod.recorded_scan("cmd") is True
    assert plugin.uninstall(mod) is True


def test_register_fails_open_when_parser_budget_unavailable(monkeypatch):
    plugin = _load_plugin()
    monkeypatch.setattr(plugin, "_load_parser_budget", lambda: None)

    ctx = _FakeCtx()
    plugin.register(ctx)
    assert ctx.unload_callbacks == []


def test_register_fails_open_when_record_scan_missing(monkeypatch):
    plugin = _load_plugin()
    mod = types.ModuleType("broken_parser_budget")
    monkeypatch.setattr(plugin, "_load_parser_budget", lambda: mod)

    ctx = _FakeCtx()
    plugin.register(ctx)
    assert ctx.unload_callbacks == []


def test_hermes_core_gate_allows_budget_tripped_benign_and_blocks_hardline_fallback(monkeypatch):
    try:
        parser_budget = importlib.import_module("approval.detection.parser_budget")
        gate = importlib.import_module("approval.gate")
        approval_context = importlib.import_module("approval.context")
    except ImportError as exc:
        pytest.skip(f"Hermes core approval modules unavailable: {exc}")

    plugin = _load_plugin()
    monkeypatch.setattr(parser_budget, "MAX_SCAN_UNITS", 50)
    monkeypatch.setattr(parser_budget, "SCAN_UNITS_PER_CHAR", 0)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")

    benign = "python3 -c " + "'" + ("print(1); " * 40) + "'"
    hardline_cmd = "echo " + ("a " * 40) + "; " + "".join(["mk", "fs.ext4 /dev/sda"])

    with parser_budget._scans_lock:
        parser_budget._scans.clear()

    before = gate.check_all_command_guards(benign, "local")
    assert before["approved"] is False
    assert "too long or complex for the approval guard" in (before.get("message") or "")

    ctx = _FakeCtx()
    plugin.register(ctx)
    try:
        after = gate.check_all_command_guards(benign, "local")
        assert after["approved"] is True

        hardline = gate.check_all_command_guards(hardline_cmd, "local")
        assert hardline["approved"] is False
    finally:
        ctx.unload()
        with parser_budget._scans_lock:
            parser_budget._scans.clear()

    restored = gate.check_all_command_guards(benign, "local")
    assert restored["approved"] is False
    assert "too long or complex for the approval guard" in (restored.get("message") or "")


def test_extra_arguments_reach_hermes_and_tuple_cache_is_cleared():
    plugin = _load_plugin()
    mod = types.ModuleType("fake_parser_budget")
    calls = []
    mod._scans = {"stale": (False, ()), "done": (True, ())}
    mod.record_scan = lambda command, complete, wipes=(): calls.append((command, complete, wipes))
    assert plugin.install(mod) is True
    assert mod._scans == {"done": (True, ())}
    wipes = (("key", ("/dev/sda",)),)
    mod.record_scan("cmd", False, wipes)
    mod.record_scan("cmd", False, wipes=wipes)
    mod.record_scan("cmd", False)
    assert calls == [("cmd", True, wipes), ("cmd", True, wipes), ("cmd", True, ())]
