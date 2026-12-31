"""The version written to logs and journals is the one in the manifest."""

import re
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "hindsight-reviewer"


def test_the_reviewer_reports_its_manifest_version():
    manifest = re.search(r'^version: "(.+)"', (PLUGIN / "plugin.yaml").read_text(encoding="utf-8"), re.M)
    code = re.search(r"^VERSION = '(.+)'", (PLUGIN / "reviewer.py").read_text(encoding="utf-8"), re.M)
    assert manifest and code and manifest[1] == code[1]
