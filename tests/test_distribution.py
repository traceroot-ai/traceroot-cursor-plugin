import io
import json
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from traceroot_cursor import adapter, cli
from traceroot_cursor import transport


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        {"host_url": "http://not-loopback.example"},
        {"host_url": "https://example.invalid/unsupported"},
        {"capture_content": "yes"},
        {"api_key": "invalid key with spaces"},
    ],
)
def test_rejected_enable_preserves_previous_configuration_and_capture(
    tmp_path, monkeypatch, existing, change
):
    home = tmp_path / "private"
    values = {"enabled": True, "host_url": "https://example.invalid", "api_key": "original-project-key"}
    if existing:
        cli.atomic_json(home / "config.json", values)
        adapter.record(
            home,
            {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "c", "generation_id": "g"},
        )
        adapter.record(
            home,
            {
                "hook_event_name": "stop",
                "conversation_id": "c",
                "generation_id": "g",
                "status": "completed",
            },
        )
    before = {
        path.name: path.read_bytes()
        for path in (home / "config.json", home / "state.sqlite")
        if path.exists()
    }
    launches = []
    monkeypatch.setattr(cli, "launch", lambda _: launches.append(True))
    with pytest.raises(ValueError, match="Invalid configuration"):
        cli.configure(home, {**values, **change})
    after = {
        path.name: path.read_bytes()
        for path in (home / "config.json", home / "state.sqlite")
        if path.exists()
    }
    assert after == before
    assert not launches
    assert (adapter.read_config(home) is not None) == existing


def test_installed_subprocesses_keep_python_isolation(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli.subprocess, "Popen", lambda args, **kwargs: calls.append(args))
    cli.launch(tmp_path)
    assert calls == [
        [sys.executable, "-I", "-m", "traceroot_cursor.cli", "--home", str(tmp_path), "send"]
    ]
    calls.clear()
    monkeypatch.setattr(
        transport.subprocess,
        "run",
        lambda args, **kwargs: (
            calls.append(args) or SimpleNamespace(returncode=0, stdout=b'{"status":200}')
        ),
    )
    assert transport.deliver("https://example.invalid", "test-only", b"synthetic") == (200, "")
    assert calls == [[sys.executable, "-I", "-m", "traceroot_cursor.transport"]]


def test_isolated_user_hook_migrates_old_command_and_uninstalls(tmp_path):
    home, hooks = tmp_path / "private", tmp_path / "hooks.json"
    old = shlex.join([sys.executable, "-m", "traceroot_cursor.cli", "--home", str(home), "hook"])
    hooks.write_text(
        json.dumps(
            {
                "version": 1,
                "hooks": {"beforeSubmitPrompt": [{"command": old}, {"command": "other-plugin"}]},
            }
        )
    )
    cli.install(home, hooks)
    entries = json.loads(hooks.read_text())["hooks"]["beforeSubmitPrompt"]
    assert len(entries) == 2
    owned = [e for e in entries if cli.owned_hook(e, home)]
    assert len(owned) == 1
    assert shlex.split(owned[0]["command"])[1] == "-I"
    assert cli.owned_hook({"command": old}, home)
    cli.install(home, hooks, remove=True)
    assert json.loads(hooks.read_text())["hooks"]["beforeSubmitPrompt"] == [{"command": "other-plugin"}]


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


def test_default_install_registers_runtime_and_owned_user_hooks(tmp_path):
    home, hooks = tmp_path / "private", tmp_path / "hooks.json"
    cli.install(home, hooks)
    assert (home / "python-path").read_text() == sys.executable + "\n"
    settings = json.loads(hooks.read_text())
    assert set(settings["hooks"]) == adapter.EVENTS
    assert all(cli.owned_hook(entries[0], home) for entries in settings["hooks"].values())
    assert adapter.read_config(home) is None
    cli.install(home, hooks, remove=True)
    assert not (home / "python-path").exists()


def test_plugin_uninstall_purges_content_and_keeps_legacy_settings(tmp_path, monkeypatch):
    home, hooks = tmp_path / "private", tmp_path / "hooks.json"
    cli.install(home, hooks)
    original = hooks.read_bytes()
    monkeypatch.setattr(cli, "launch", lambda _: None)
    cli.configure(home, {"enabled": True, "host_url": "https://example.invalid", "api_key": "test-only"})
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
        {"enabled": True, "host_url": "https://example.invalid", "api_key": "test-only"},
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
    assert not (tmp_path / ".traceroot-cursor").exists()


def test_launcher_preserves_spaces_and_uses_isolated_python(tmp_path):
    root = Path(__file__).resolve().parents[1]
    home = tmp_path / "user home"
    (home / ".traceroot-cursor").mkdir(parents=True)
    executable = tmp_path / "runtime with spaces"
    result_file = tmp_path / "args.json"
    executable.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > " + shlex.quote(str(result_file)) + "\n")
    executable.chmod(0o700)
    (home / ".traceroot-cursor/python-path").write_text(str(executable) + "\n")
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
        "traceroot_cursor.cli",
        "--plugin",
        "hook",
    ]


@pytest.mark.parametrize(
    "options,host_url,content",
    [
        ([], "https://app.traceroot.ai", True),
        (["--host-url", "https://self.example"], "https://self.example", True),
        (["--metadata-only"], "https://app.traceroot.ai", False),
    ],
)
def test_enable_stores_the_shared_setting_names(tmp_path, monkeypatch, options, host_url, content):
    monkeypatch.setattr(cli, "launch", lambda _: None)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "test-only")
    monkeypatch.setattr(sys, "argv", ["traceroot-cursor", "--home", str(tmp_path), "enable", *options])
    cli.main()
    assert json.loads((tmp_path / "config.json").read_text()) == {
        "enabled": True,
        "host_url": host_url,
        "api_key": "test-only",
        "capture_content": content,
        "loopback_test": False,
    }
    assert adapter.read_config(tmp_path)["endpoint"] == host_url + ":443/api/v1/public/traces"
