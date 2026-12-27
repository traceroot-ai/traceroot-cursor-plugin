import json
import subprocess
import sys
import time

import pytest

from traceroot_cursor import cli


def configuration(home, enabled):
    home.mkdir(exist_ok=True)
    path = home / "config.json"
    path.write_text(
        json.dumps(
            {
                "enabled": enabled,
                "host_url": "https://example.invalid",
                "api_key": "test-only",
                "capture_content": True,
            }
        )
    )
    path.chmod(0o600)


def holder(home, tmp_path):
    ready, release = tmp_path / "ready", tmp_path / "release"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
import sys,time
from pathlib import Path
from traceroot_cursor.cli import sender_lock
home,ready,release=map(Path,sys.argv[1:])
with sender_lock(home,filename='worker.lock'):
    ready.touch()
    deadline=time.monotonic()+10
    while not release.exists() and time.monotonic()<deadline:
        time.sleep(.01)
""",
            str(home),
            str(ready),
            str(release),
        ]
    )
    deadline = time.monotonic() + 5
    while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not ready.exists():
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)
        raise AssertionError("worker fixture did not acquire its lock")
    return child, release


def test_enabled_install_refuses_without_hook_or_backup_changes(tmp_path):
    home, hooks = tmp_path / "state", tmp_path / "hooks.json"
    configuration(home, True)
    hooks.write_bytes(b'{"version":1,"hooks":{}}')
    backup = hooks.with_name(hooks.name + ".traceroot-backup")
    backup.write_bytes(b"previous")
    before = hooks.read_bytes(), backup.read_bytes()
    with pytest.raises(ValueError, match="disable"):
        cli.install(home, hooks)
    assert (hooks.read_bytes(), backup.read_bytes()) == before
    assert cli.read_config(home) is not None


def test_drain_timeout_keeps_capture_off_and_preserves_hooks(tmp_path, monkeypatch):
    home, hooks = tmp_path / "state", tmp_path / "hooks.json"
    configuration(home, False)
    hooks.write_bytes(b'{"version":1,"hooks":{}}')
    original = hooks.read_bytes()
    child, release = holder(home, tmp_path)
    monkeypatch.setattr(cli, "WORKER_DRAIN_SECONDS", 0.1)
    try:
        with pytest.raises(TimeoutError, match="OFF"):
            cli.install(home, hooks)
        with pytest.raises(TimeoutError, match="OFF"):
            cli.configure(home, {"enabled": True})
        with pytest.raises(TimeoutError, match="OFF"):
            cli.install(home, hooks, remove=True)
        assert cli.read_config(home) is None
        assert hooks.read_bytes() == original
        assert not hooks.with_name(hooks.name + ".traceroot-backup").exists()
    finally:
        release.touch()
        child.wait(timeout=5)


def test_disable_releases_sender_lock_before_waiting_for_worker(tmp_path):
    home = tmp_path / "state"
    configuration(home, True)
    ready = tmp_path / "ready"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
import sys,time
from pathlib import Path
from traceroot_cursor.cli import sender_lock,read_config
home,ready=map(Path,sys.argv[1:])
with sender_lock(home,filename='worker.lock'):
    ready.touch()
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        with sender_lock(home):
            if read_config(home) is None:
                sys.exit(0)
        time.sleep(.01)
sys.exit(2)
""",
            str(home),
            str(ready),
        ]
    )
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        cli.configure(home, {"enabled": False})
        assert child.wait(timeout=5) == 0
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)


def test_enable_releases_worker_lock_before_launch(tmp_path, monkeypatch):
    home = tmp_path / "state"
    configuration(home, False)
    seen = []

    def launch(target):
        with cli.sender_lock(target, blocking=False, filename="worker.lock"):
            seen.append(cli.read_config(target) is not None)

    monkeypatch.setattr(cli, "launch", launch)
    cli.configure(
        home,
        {
            "enabled": True,
            "host_url": "https://example.invalid",
            "api_key": "test-only",
            "capture_content": True,
        },
    )
    assert seen == [True]
