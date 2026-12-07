"""One process serves one app: Cursor by default, or the Grok CLI with its own folders."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from traceroot_cursor import app, config

CODE = (
    "from traceroot_cursor import app; app.use('grok'); "
    "from traceroot_cursor import config, state; "
    "print(config.CONFIG_FILE); print(state.STATE_ROOT)"
)


def test_cursor_is_the_default_app():
    assert app.current is app.CURSOR
    assert app.home() == Path.home() / ".cursor"


def test_grok_home_replaces_only_the_grok_folder(tmp_path, monkeypatch):
    app.use("grok")
    assert app.home() == Path.home() / ".grok"
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok-home"))
    assert app.home() == tmp_path / "grok-home"
    app.use("cursor")
    assert app.home() == Path.home() / ".cursor"


def test_each_app_reads_only_its_own_env_prefix(isolated, monkeypatch):
    monkeypatch.setenv("TRACEROOT_CURSOR_API_KEY", "cursor-key")
    monkeypatch.setenv("TRACEROOT_GROK_API_KEY", "grok-key")
    app.use("grok")
    assert config.load_config().api_key == "grok-key"
    app.use("cursor")
    assert config.load_config().api_key == "cursor-key"


@pytest.mark.parametrize("name", ["cursor", "grok"])
def test_shared_switch_turns_tracing_off_for_both_apps(isolated, monkeypatch, name):
    monkeypatch.setenv("TRACEROOT_ENABLED", "false")
    app.use(name)
    assert config.load_config().enabled is False


@pytest.mark.parametrize(("name", "folder"), [("grok", ".cursor"), ("cursor", ".grok")])
def test_a_folder_speaks_only_to_its_own_app(isolated, tmp_path, name, folder):
    path = tmp_path / "repo" / folder / "traceroot.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"enabled": False}))
    app.use(name)
    assert config.load_config([str(tmp_path / "repo")]).enabled is True


def test_grok_home_does_not_replace_a_folder_s_own_settings(isolated, tmp_path, monkeypatch):
    """GROK_HOME moves the home folder; a repo's own .grok file still counts."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok-home"))
    path = tmp_path / "repo" / ".grok" / "traceroot.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"enabled": False}))
    app.use("grok")
    assert config.load_config([str(tmp_path / "repo")]).enabled is False


@pytest.mark.parametrize("grok_home", [None, "grok-home"], ids=["default", "GROK_HOME"])
def test_real_import_order_gives_grok_its_folders(tmp_path, grok_home):
    home = tmp_path / grok_home if grok_home else tmp_path / ".grok"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRACEROOT_")}
    env.pop("GROK_HOME", None)
    env["HOME"] = str(tmp_path)
    if grok_home:
        env["GROK_HOME"] = str(home)
    proc = subprocess.run(
        [sys.executable, "-c", CODE], capture_output=True, text=True, env=env, timeout=30
    )
    assert proc.returncode == 0
    assert proc.stdout.splitlines() == [
        str(home / "traceroot.json"),
        str(home / "state" / "traceroot"),
    ]
