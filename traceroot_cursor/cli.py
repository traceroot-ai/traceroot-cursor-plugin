"""Explicit setup, fail-open hook entrypoint and detached sender."""

import argparse
import fcntl
import getpass
import hashlib
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterator

from .adapter import (
    EVENTS,
    MAX_ATTEMPTS,
    count,
    parse_config,
    read_config,
    reconcile,
    record,
    recover,
    state,
)
from .transport import deliver


@contextmanager
def sender_lock(home: Path, blocking: bool = True, filename: str = "sender.lock") -> Iterator[None]:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.is_symlink():
        raise ValueError("invalid state directory")
    home.chmod(0o700)
    fd = os.open(home / filename, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def send(home: Path) -> None:
    try:
        with sender_lock(home, blocking=False, filename="worker.lock"):
            while True:
                with sender_lock(home):
                    delay = send_once(home)
                if delay is None:
                    return
                if delay:
                    time.sleep(min(delay, 5))
    except (BlockingIOError, OSError):
        return


@contextmanager
def _sender_state(home: Path) -> Iterator[sqlite3.Connection]:
    # Under sender.lock the previous request has finished or its sender exited.
    with state(home) as db:
        db.execute("delete from metadata where name='in_flight'")
        yield db


def send_once(home: Path) -> float | None:
    now = time.time()
    with _sender_state(home) as db:
        config = read_config(home)
        recover(db, config, now)
        if config is None:
            return None
        batch = db.execute(
            "select rowid,id,payload,checksum,attempts,next_attempt,created from batches order by next_attempt limit 1"
        ).fetchone()
        if batch is None:
            active = db.execute("select min(updated) from turns").fetchone()[0]
            return max(0, active + 86400 - now) if active is not None else None
        row_id, identity, payload, checksum, attempts, due, created = batch
        if (
            not isinstance(identity, str)
            or re.fullmatch(r"[a-f0-9]{64}", identity) is None
            or not isinstance(payload, bytes)
            or len(payload) > 1024 * 1024
            or hashlib.sha256(payload).hexdigest() != checksum
            or type(attempts) is not int
            or not 0 <= attempts < MAX_ATTEMPTS
            or type(due) not in (int, float)
            or not math.isfinite(due)
            or type(created) not in (int, float)
            or not math.isfinite(created)
        ):
            db.execute("delete from batches where rowid=?", (row_id,))
            count(db, "invalid_batch")
            return 0
        if due > now:
            return float(due - now)
        db.execute(
            "update batches set attempts=attempts+1,next_attempt=? where id=?", (now + 60, identity)
        )
        db.execute("insert into metadata values ('in_flight',?)", (identity,))
    current = read_config(home)
    if current is None or current["binding"] != config["binding"]:
        with _sender_state(home) as db:
            reconcile(db, current, time.time())
        return 0
    code, header = deliver(current["endpoint"], current["api_key"], payload)
    accepted = code == 200
    retry = code == 0 or code == 429 or 500 <= code < 600 or 200 < code < 300
    delay = min(60, 2 ** min(attempts, 6))
    if retry:
        try:
            retry_after = (
                int(header) if header.isdigit() else parsedate_to_datetime(header).timestamp() - now
            )
            delay = max(delay, min(86400, retry_after))
        except (ValueError, TypeError, OverflowError):
            pass
    with _sender_state(home) as db:
        if retry:
            db.execute("update batches set next_attempt=? where id=?", (time.time() + delay, identity))
        else:
            removed = db.execute("delete from batches where id=?", (identity,)).rowcount
            count(db, "accepted" if accepted else "permanent_error", removed)
        reconcile(db, read_config(home), time.time())
    return 0


def launch(home: Path) -> None:
    subprocess.Popen(
        [sys.executable, "-I", "-m", "traceroot_cursor.cli", "--home", str(home), "send"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


DEFAULT_HOST_URL = "https://app.traceroot.ai"
UNCHANGED = object()
WORKER_DRAIN_SECONDS = 10.0


def drain_worker(home: Path) -> None:
    """Wait while OFF for an already-loaded sender to release its lifetime lock."""
    deadline = time.monotonic() + WORKER_DRAIN_SECONDS
    while True:
        try:
            with sender_lock(home, blocking=False, filename="worker.lock"):
                return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError("Sender did not stop; keep capture OFF and retry maintenance")
            time.sleep(0.05)


def _disable_locked(home: Path) -> None:
    with sender_lock(home):
        atomic_json(home / "config.json", {"enabled": False})
        with state(home) as db:
            reconcile(db, None, time.time())
    # A worker owns worker.lock before taking sender.lock: never wait under sender.lock.
    drain_worker(home)


def configure(home: Path, config: dict[str, Any]) -> None:
    with sender_lock(home, filename="configuration.lock"):
        if config.get("enabled") is not True:
            _disable_locked(home)
            return
        if read_config(home) is None:
            drain_worker(home)
        if parse_config(config) is None:
            raise ValueError("Invalid configuration")
        with sender_lock(home):
            atomic_json(home / "config.json", config)
            with state(home) as db:
                reconcile(db, read_config(home), time.time())
            if read_config(home) is None:
                raise ValueError("Invalid configuration")
        # The drained worker lock must be free when the child starts.
        launch(home)


def atomic_json(path: Path, data: dict, expected: object = UNCHANGED) -> None:
    atomic_text(path, json.dumps(data, indent=2), expected)


def atomic_text(path: Path, data: str, expected: object = UNCHANGED) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not UNCHANGED:
            current = path.read_bytes() if path.exists() else None
            if current != expected:
                raise ValueError("Hooks changed during update; try again")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def owned_hook(entry: Any, home: Path) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("command"), str):
        return False
    try:
        args = shlex.split(entry["command"])
    except ValueError:
        return False
    if args[1:2] == ["-I"]:
        args = args[:1] + args[2:]
    return (
        len(args) == 6
        and re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?w?", Path(args[0]).name) is not None
        and args[1:] == ["-m", "traceroot_cursor.cli", "--home", str(home), "hook"]
    )


def install(home: Path, hooks_file: Path, remove: bool = False, plugin: bool = False) -> None:
    with sender_lock(home, filename="configuration.lock"):
        if remove:
            _disable_locked(home)
        else:
            if read_config(home) is not None:
                raise ValueError("Stop agents and disable capture before install or runtime update")
            drain_worker(home)
        if plugin:
            with sender_lock(home):
                if remove:
                    _purge_locked(home)
                else:
                    if read_config(home) is not None:
                        raise ValueError("Keep capture disabled throughout installation")
                    _register_runtime_locked(home)
        else:
            _install_locked(home, hooks_file, remove)


def _register_runtime_locked(home: Path) -> None:
    executable = sys.executable
    if not Path(executable).is_absolute() or "\n" in executable or "\r" in executable:
        raise ValueError("Invalid Python executable")
    atomic_text(home / "python-path", executable + "\n")


def _purge_locked(home: Path) -> None:
    (home / "python-path").unlink(missing_ok=True)
    (home / "config.json").unlink(missing_ok=True)
    with state(home) as db:
        reconcile(db, None, time.time())


def user_hook_registered(home: Path, hooks_file: Path, kind: Any) -> bool:
    try:
        settings = json.loads(hooks_file.read_bytes())
        entries = settings.get("hooks", {}).get(kind, [])
        if settings.get("version", 1) != 1 or not isinstance(entries, list):
            return True
        return any(owned_hook(entry, home) for entry in entries)
    except FileNotFoundError:
        return False
    except (OSError, ValueError, TypeError, AttributeError):
        # An unknown inventory must not create a second capture path.
        return True


def _install_locked(home: Path, hooks_file: Path, remove: bool) -> None:
    with sender_lock(home):
        if read_config(home) is not None:
            raise ValueError("Keep capture disabled throughout installation")
        existing = hooks_file.read_bytes() if hooks_file.exists() else None
        settings = json.loads(existing) if existing is not None else {"version": 1, "hooks": {}}
        if not isinstance(settings, dict) or settings.get("version", 1) != 1:
            raise ValueError("Unsupported hooks file")
        hooks = settings.setdefault("hooks", {})
        if not isinstance(hooks, dict) or any(not isinstance(v, list) for v in hooks.values()):
            raise ValueError("Invalid hooks file")
        marker = f"-m traceroot_cursor.cli --home {shlex.quote(str(home))} hook"
        command = shlex.quote(sys.executable) + " -I " + marker
        for name in EVENTS:
            entries = hooks.get(name, [])
            retained = [entry for entry in entries if not owned_hook(entry, home)]
            if not remove:
                retained.append({"command": command, "timeout": 2})
            if retained:
                hooks[name] = retained
            else:
                hooks.pop(name, None)
        if (hooks_file.read_bytes() if hooks_file.exists() else None) != existing:
            raise ValueError("Hooks changed during update; try again")
        if existing is not None:
            backup = hooks_file.with_name(hooks_file.name + ".traceroot-backup")
            atomic_json(backup, json.loads(existing))
        atomic_json(hooks_file, settings, expected=existing)
        if remove:
            _purge_locked(home)
        else:
            _register_runtime_locked(home)


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, default=Path.home() / ".traceroot-cursor")
    parser.add_argument("--hooks-file", type=Path, default=Path.home() / ".cursor/hooks.json")
    parser.add_argument(
        "action", choices=["hook", "send", "install", "uninstall", "enable", "disable", "status"]
    )
    parser.add_argument(
        "--host-url", default=DEFAULT_HOST_URL, help="traceroot base URL (default: %(default)s)"
    )
    parser.add_argument("--metadata-only", action="store_true")
    parser.add_argument("--loopback-test", action="store_true")
    parser.add_argument(
        "--plugin", action="store_true", help="Use marketplace hooks without editing user hooks"
    )
    args = parser.parse_args()
    home = args.home.resolve()
    if args.action == "hook":
        reply: dict[str, Any] = {}
        try:
            payload = json.loads(sys.stdin.read(2 * 1024 * 1024))
            kind = payload.get("hook_event_name")
            if kind == "beforeSubmitPrompt":
                reply = {"continue": True}
            elif kind == "preToolUse":
                reply = {"permission": "allow"}
            if not args.plugin or not user_hook_registered(home, args.hooks_file, kind):
                record(home, payload)
                if read_config(home):
                    launch(home)
        except Exception:
            # With no known event, an empty successful response can block a
            # permission hook. A non-2 failure exit lets the host continue.
            if not reply:
                raise SystemExit(1)
        print(json.dumps(reply))
    elif args.action == "status":
        with state(home) as db:
            print(json.dumps(dict(db.execute("select reason,count from diagnostics").fetchall())))
    elif args.action == "send":
        send(home)
    elif args.action in ("install", "uninstall"):
        install(home, args.hooks_file, remove=args.action == "uninstall", plugin=args.plugin)
    else:
        config: dict[str, Any] = {"enabled": False}
        if args.action == "enable":
            config = {
                "enabled": True,
                "host_url": args.host_url,
                "api_key": getpass.getpass("traceroot API key: "),
                "capture_content": not args.metadata_only,
                "loopback_test": args.loopback_test,
            }
        configure(home, config)


if __name__ == "__main__":
    main()
