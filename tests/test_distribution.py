import io
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from desktop_tracing import adapter, cli


def test_plugin_install_does_not_touch_user_settings(tmp_path):
    home, hooks = tmp_path / "private", tmp_path / "cursor/hooks.json"
    hooks.parent.mkdir()
    original = b'{"version": 1, "hooks": {}, "unrelated": true}\n'
    hooks.write_bytes(original)
    cli.install(home, hooks, plugin=True)
    assert hooks.read_bytes() == original
    assert not hooks.with_name("hooks.json.traceroot-backup").exists()
    assert (home / "python-path").read_text() == sys.executable + "\n"
    assert (home / "python-path").stat().st_mode & 0o777 == 0o600
    assert adapter.read_config(home) is None
    cli.install(home, hooks, remove=True, plugin=True)
    assert hooks.read_bytes() == original
    assert not (home / "python-path").exists()
    assert not (home / "config.json").exists()


def test_plugin_uninstall_purges_content_and_keeps_legacy_settings(tmp_path, monkeypatch):
    home, hooks = tmp_path / "private", tmp_path / "hooks.json"
    cli.install(home, hooks)
    original = hooks.read_bytes()
    monkeypatch.setattr(cli, "launch", lambda _: None)
    cli.configure(home, {"enabled": True, "endpoint": "https://example.invalid", "key": "test-only"})
    adapter.record(
        home,
        {
            "hook_event_name": "beforeSubmitPrompt",
            "conversation_id": "c",
            "generation_id": "g",
            "prompt": "synthetic",
        },
    )
    cli.install(home, hooks, remove=True, plugin=True)
    assert hooks.read_bytes() == original
    assert not (home / "config.json").exists()
    with adapter.state(home) as db:
        assert db.execute("select count(*) from turns").fetchone()[0] == 0
        assert db.execute("select count(*) from batches").fetchone()[0] == 0


def test_plugin_update_refuses_enabled_capture(tmp_path):
    home = tmp_path / "private"
    home.mkdir()
    cli.atomic_json(
        home / "config.json",
        {"enabled": True, "endpoint": "https://example.invalid", "key": "test-only"},
    )
    with pytest.raises(ValueError, match="disable"):
        cli.install(home, tmp_path / "hooks.json", plugin=True)
    assert not (home / "python-path").exists()


@pytest.mark.parametrize(
    "inventory,records", [(None, 1), ("unrelated", 1), ("owned", 0), ("malformed", 0)]
)
def test_plugin_dispatch_avoids_duplicate_legacy_capture(
    tmp_path, monkeypatch, capsys, inventory, records
):
    home, hooks = tmp_path / "private", tmp_path / "hooks.json"
    if inventory == "owned":
        cli.install(home, hooks)
    elif inventory == "unrelated":
        hooks.write_text(
            json.dumps({"version": 1, "hooks": {"beforeSubmitPrompt": [{"command": "other-plugin"}]}})
        )
    elif inventory == "malformed":
        hooks.write_text("{")
    calls = []
    monkeypatch.setattr(cli, "record", lambda *args: calls.append(args))
    monkeypatch.setattr(cli, "read_config", lambda _: None)
    monkeypatch.setattr(
        sys,
        "argv",
        ["traceroot-cursor", "--home", str(home), "--hooks-file", str(hooks), "--plugin", "hook"],
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "beforeSubmitPrompt"})))
    cli.main()
    assert json.loads(capsys.readouterr().out) == {"continue": True}
    assert len(calls) == records


def test_manifest_has_exact_supported_events_and_local_launcher():
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / ".cursor-plugin/plugin.json").read_text())
    config = json.loads((root / manifest["hooks"]).read_text())
    assert manifest["name"] == "traceroot-observability"
    assert set(config["hooks"]) == set(adapter.EVENTS)
    for entries in config["hooks"].values():
        assert entries == [
            {"command": 'sh "${CURSOR_PLUGIN_ROOT}/scripts/hook.sh"', "timeout": 2, "failClosed": False}
        ]


def test_launcher_missing_runtime_fails_open_without_creating_state(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/hook.sh"
    result = subprocess.run(
        ["/bin/sh", str(script)],
        input="{}",
        text=True,
        capture_output=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        timeout=3,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert not (tmp_path / ".traceroot-desktop").exists()


def test_launcher_preserves_spaces_and_uses_isolated_python(tmp_path):
    root = Path(__file__).resolve().parents[1]
    home = tmp_path / "user home"
    (home / ".traceroot-desktop").mkdir(parents=True)
    executable = tmp_path / "runtime with spaces"
    result_file = tmp_path / "args.json"
    executable.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > " + shlex.quote(str(result_file)) + "\n")
    executable.chmod(0o700)
    (home / ".traceroot-desktop/python-path").write_text(str(executable) + "\n")
    result = subprocess.run(
        ["/bin/sh", str(root / "scripts/hook.sh")],
        input="{}",
        text=True,
        capture_output=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        timeout=3,
    )
    assert result.returncode == 0
    assert result_file.read_text().splitlines() == [
        "-I",
        "-m",
        "desktop_tracing.cli",
        "--plugin",
        "hook",
    ]
