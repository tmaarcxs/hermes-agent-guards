"""A Hermes without hermes_sdk still loads the migrated plugins through register(ctx)."""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name, hook", [
    ("provider-guards", "transform_api_error_classification"),
    ("read-streak-guard", "transform_tool_result"),
])
@pytest.mark.parametrize("has_sdk", [True, False])
def test_each_hermes_gets_one_entry_point(monkeypatch, name, hook, has_sdk):
    if has_sdk:
        pytest.importorskip("hermes_sdk")
    else:
        for module in [m for m in sys.modules if m.split(".")[0] == "hermes_sdk"]:
            monkeypatch.delitem(sys.modules, module)

        class Missing:
            def find_spec(self, module, path=None, target=None):
                if module.split(".")[0] == "hermes_sdk":
                    raise ModuleNotFoundError("No module named 'hermes_sdk'", name="hermes_sdk")

        monkeypatch.setattr(sys, "meta_path", [Missing(), *sys.meta_path])
    spec = importlib.util.spec_from_file_location("entry_point_probe", ROOT / name / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    assert hasattr(plugin, "register") is not has_sdk
    assert hasattr(plugin, "plugin") is has_sdk
    if not has_sdk:
        seen = {}
        ctx = type("Ctx", (), {"register_hook": lambda self, key, fn: seen.update({key: fn})})()
        plugin.register(ctx)
        assert list(seen) == [hook]
