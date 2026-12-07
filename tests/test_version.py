import json
import tomllib
from pathlib import Path

from traceroot_cursor.spans import SDK_VERSION

ROOT = Path(__file__).resolve().parent.parent


def test_plugin_version_matches_everywhere():
    plugin = json.loads((ROOT / ".cursor-plugin" / "plugin.json").read_text())["version"]
    market = json.loads((ROOT / ".cursor-plugin" / "marketplace.json").read_text())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]

    assert plugin == SDK_VERSION
    assert market["metadata"]["version"] == plugin
    assert project == plugin


def test_grok_manifest_has_the_same_version():
    """One plugin, two apps: the version must not drift between them."""
    cursor = json.loads((ROOT / ".cursor-plugin" / "plugin.json").read_text())["version"]
    plugin = json.loads((ROOT / ".grok-plugin" / "plugin.json").read_text())["version"]

    assert plugin == cursor
