"""Per-conversation state on disk.

Layout: STATE_ROOT/<conversation_id>/
  .lock         flock target; every hook of one conversation takes turns
  state.json    which turns were already sent, last sent turn index, cached git info
  events.jsonl  hook events (prompt, tool results, final text) waiting for Stop
  pending/      one <turn key>.json per turn the server has not accepted yet

The transcript has no tool results or timestamps, so the recording hooks
write them here and the Stop hook joins them back in.
"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .text import event_ns
from .transcript import read_records

try:
    import fcntl
except ImportError:  # Windows: run without a lock rather than fail
    fcntl = None

STATE_ROOT = Path.home() / ".cursor" / "state" / "traceroot"

# Events whose Stop never came (crash, window closed) are dropped after this.
# Turns the server never accepted are dropped after the same time.
EVENT_TTL_NS = 24 * 3600 * 10**9
# Unsent turns kept per conversation; the oldest goes first.
PENDING_MAX = 50
# A conversation's folder is removed after this long without a write.
UNUSED_TTL_NS = 30 * EVENT_TTL_NS


@dataclass
class ConversationState:
    emitted_keys: list = field(default_factory=list)
    # Transcript index of the last turn sent; a stop that finds this turn (or an
    # older one) as the transcript's last turn is reading a transcript that lags.
    last_turn_index: int = -1
    # User lines in the transcript at the last sent turn. Fewer lines later means
    # Cursor rewrote the transcript, so a lower last index is a new turn, not lag.
    last_turn_count: int = 0
    # Prompt head of the turn at last_turn_index. A different prompt at that index
    # is a new turn: the user edited and resent the message.
    last_prompt: str | None = None
    last_prompt_cut: bool = False  # last_prompt is only the start of the prompt
    # Prompt time of the newest turn taken from events.jsonl. A turn still there with
    # an older prompt is over, even after the newer turn's own events are gone.
    newest_start_ns: int = 0
    # Transcript turns already used for a trace. A lost turn with the same prompt
    # must not be sent with their steps.
    claimed_turns: list = field(default_factory=list)
    git_repo: str | None = None
    git_ref: str | None = None


def _safe(conversation_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", conversation_id)[:128] or "unknown"


def _dir(conversation_id: str) -> Path:
    d = STATE_ROOT / _safe(conversation_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _replace(f: Path, text: str) -> None:
    """Write a file in one step, so a killed hook never leaves half of it."""
    tmp = f.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, f)


@contextmanager
def conversation_lock(conversation_id: str):
    with open(_dir(conversation_id) / ".lock", "a+") as fh:  # closing the file unlocks it
        if fcntl:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield


@contextmanager
def send_lock(conversation_id: str):
    """Skip a chat another stop is exporting, without blocking recording hooks."""
    with try_lock(_dir(conversation_id) / ".send-lock") as acquired:
        yield acquired


@contextmanager
def try_lock(path: Path):
    with path.open("a+") as fh:
        if fcntl:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True


def load_state(conversation_id: str) -> ConversationState:
    try:
        data = json.loads((_dir(conversation_id) / "state.json").read_text())
        known = {k: v for k, v in data.items() if k in ConversationState.__dataclass_fields__}
        return ConversationState(**known)
    except Exception:
        return ConversationState()


def save_state(conversation_id: str, st: ConversationState) -> None:
    _replace(_dir(conversation_id) / "state.json", json.dumps(asdict(st)))


def append_event(conversation_id: str, event: dict) -> None:
    """Append one event. Call with the conversation lock held."""
    with open(_dir(conversation_id) / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, default=str) + "\n")


def read_events(conversation_id: str) -> list[dict]:
    return read_records(_dir(conversation_id) / "events.jsonl")


def write_events(conversation_id: str, events: list[dict]) -> None:
    """Replace the event file. Call with the conversation lock held."""
    text = "".join(json.dumps(e, default=str) + "\n" for e in events)
    _replace(_dir(conversation_id) / "events.jsonl", text)


def drop_stale(events: list[dict]) -> list[dict]:
    now_ns = time.time_ns()
    return [e for e in events if now_ns - event_ns(e) < EVENT_TTL_NS]


def _remove_if_unused(d: Path) -> None:
    """Remove a conversation's folder, unless it was used lately or pending/ holds a file."""
    try:
        with conversation_lock(d.name):
            if time.time_ns() - max(f.stat().st_mtime_ns for f in d.iterdir()) < UNUSED_TTL_NS:
                return
            if (d / "pending").exists():
                (d / "pending").rmdir()  # fails if not empty, which keeps the folder
            # A hook killed in the middle of a write leaves a .tmp file.
            names = ("events.jsonl", "events.tmp", "state.json", "state.tmp", ".send-lock", ".lock")
            for name in names:
                (d / name).unlink(missing_ok=True)
            d.rmdir()
    except OSError:
        pass


def event_conversations():
    return (f.parent.name for f in STATE_ROOT.glob("*/events.jsonl"))


def drop_stale_everywhere() -> None:
    """Drop expired events and unused folders, also of chats that never get another stop."""
    for lock in STATE_ROOT.glob("*/.lock"):
        _remove_if_unused(lock.parent)
    for cid in event_conversations():
        with conversation_lock(cid):
            events = read_events(cid)
            kept = drop_stale(events)
            if len(kept) < len(events):
                write_events(cid, kept)


def _pending_dir(conversation_id: str) -> Path:
    d = _dir(conversation_id) / "pending"
    d.mkdir(exist_ok=True)
    return d


def _key_of(f: Path) -> str | None:
    """The turn key in "<stop time>-<key>.json", or None for a name not in that shape."""
    parts = f.stem.split("-", 1)
    return parts[1] if len(parts) == 2 else None


def _pending_file(conversation_id: str, key: str) -> Path | None:
    # Match the key part exactly: a glob on "*-1.json" also finds "...-turn-1.json".
    want = _safe(key)
    files = _pending_dir(conversation_id).glob("*.json")
    return next((f for f in files if _key_of(f) == want), None)


def save_pending(conversation_id: str, key: str, record: dict) -> list[str]:
    """Store a turn until the server accepts it. Call with the conversation lock held.

    File names start with the zero-padded stop time, so name order is age order.
    Returns the keys dropped to stay within PENDING_MAX.
    """
    d = _pending_dir(conversation_id)
    name = f"{int(record['stop_ns']):020d}-{_safe(key)}.json"
    _replace(d / name, json.dumps(record, default=str))
    dropped = [p for p in sorted(d.glob("*.json")) if _key_of(p)][:-PENDING_MAX]
    for old in dropped:
        old.unlink(missing_ok=True)
    return [_key_of(old) for old in dropped]


def load_pending(conversation_id: str, key: str) -> dict | None:
    f = _pending_file(conversation_id, key)
    return json.loads(f.read_text(encoding="utf-8")) if f else None


def replace_pending(conversation_id: str, key: str, record: dict) -> None:
    f = _pending_file(conversation_id, key)
    if f:
        _replace(f, json.dumps(record, default=str))


def has_pending(conversation_id: str, key: str) -> bool:
    return _pending_file(conversation_id, key) is not None


def drop_pending(conversation_id: str, key: str) -> None:
    f = _pending_file(conversation_id, key)
    if f:
        f.unlink(missing_ok=True)


def requeue_pending(conversation_id: str, key: str, now_ns: int) -> None:
    """Move a turn to the back of the retry line. Call with the conversation lock held.

    Only the file name changes; the 24h limit still counts from the record's stop time.
    """
    f = _pending_file(conversation_id, key)
    if f:
        os.replace(f, f.with_name(f"{now_ns:020d}-{_safe(key)}.json"))


def list_pending(now_ns: int | None = None) -> list[dict]:
    """Every conversation's unsent turns, oldest first. Expired ones are deleted."""
    from .debug import debug_log  # debug imports this module

    now_ns = now_ns or time.time_ns()
    out = []
    for f in sorted(STATE_ROOT.glob("*/pending/*.json"), key=lambda f: f.name):
        if not _key_of(f):
            continue  # not a turn, so not ours to delete
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(rec, dict):
                raise ValueError("not a turn")
        except FileNotFoundError:
            continue  # another stop sent it meanwhile
        except Exception:
            f.unlink(missing_ok=True)
            debug_log(f"stop: dropped turn {f.stem}, its pending file is unreadable")
            continue
        if now_ns - int(rec.get("stop_ns") or 0) >= EVENT_TTL_NS:
            f.unlink(missing_ok=True)
            debug_log(f"stop: dropped turn {rec.get('key')}, unsent for 24h")
            continue
        out.append(rec)
    return out
