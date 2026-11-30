"""Config cache hit and invalidation tests for hindsight-reviewer."""
import json
from unittest import mock

import hermes_yaml
from hindsight_reviewer import reviewer


def test_config_yaml_cached_until_mtime_or_size_changes(tmp_path):
    """cron_route and notices_mode share mtime-cached YAML and invalidate on edit."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("cron:\n  model: m1\nplugins:\n  entries:\n    hermes-agent-guards/hindsight-reviewer:\n      notices: false\n", encoding="utf-8")
    reviewer._YAML_CACHE.clear()
    orig = hermes_yaml.safe_load
    calls = {"n": 0}

    def _spy(text):
        calls["n"] += 1
        return orig(text)

    with mock.patch.object(hermes_yaml, "safe_load", side_effect=_spy):
        assert reviewer.cron_route(tmp_path) == {"model": "m1"}
        assert reviewer.notices_mode(tmp_path) == "off"
        assert calls["n"] == 1
        cfg.write_text("cron:\n  model: m2-updated\nplugins:\n  entries:\n    hermes-agent-guards/hindsight-reviewer:\n      notices: always\n", encoding="utf-8")
        assert reviewer.cron_route(tmp_path) == {"model": "m2-updated"}
        assert reviewer.notices_mode(tmp_path) == "always"
        assert calls["n"] == 2


def test_hindsight_connection_json_cached_until_modified(tmp_path):
    """Hindsight config.json cache invalidates when file changes."""
    hs = tmp_path / "hindsight"
    hs.mkdir()
    cfile = hs / "config.json"
    cfile.write_text(json.dumps({"api_url": "http://127.0.0.1:8888", "apiKey": "k1"}), encoding="utf-8")
    reviewer._JSON_CACHE.clear()
    assert reviewer._connection(tmp_path) == ("http://127.0.0.1:8888", "k1")
    cfile.write_text(json.dumps({"api_url": "http://127.0.0.1:9999", "apiKey": "k2-longer"}), encoding="utf-8")
    assert reviewer._connection(tmp_path) == ("http://127.0.0.1:9999", "k2-longer")
