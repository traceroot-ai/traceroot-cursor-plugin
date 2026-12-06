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


@dataclass
class ConversationState:
    emitted_keys: list = field(default_factory=list)
    # Transcript index of the last turn sent; a stop that finds this turn (or an
    # older one) as the transcript's last turn is reading a transcript that lags.
    last_turn_index: int = -1
    # User lines in the transcript at the last sent turn. Fewer lines later means
    # Cursor rewrote the transcript, so a lower last index is a new turn, not lag.
    last_turn_count: int = 0
    # Prompt head of a turn built from hook events whose line was not on disk yet.
    # last_turn_index then points at where that line should land; a different
    # prompt at that index is a new turn (the predicted line never came).
    predicted_prompt: str | None = None
    git_repo: str | None = None
    git_ref: str | None = None


def _safe(conversation_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", conversation_id)[:128] or "unknown"


def _dir(conversation_id: str) -> Path:
    d = STATE_ROOT / _safe(conversation_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


@contextmanager
def conversation_lock(conversation_id: str):
    with open(_dir(conversation_id) / ".lock", "a+") as fh:
        if fcntl:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_state(conversation_id: str) -> ConversationState:
    f = _dir(conversation_id) / "state.json"
    try:
        data = json.loads(f.read_text())
        known = {k: v for k, v in data.items() if k in ConversationState.__dataclass_fields__}
        return ConversationState(**known)
    except Exception:
        return ConversationState()


def save_state(conversation_id: str, st: ConversationState) -> None:
    f = _dir(conversation_id) / "state.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(st)))
    os.replace(tmp, f)


def append_event(conversation_id: str, event: dict) -> None:
    """Append one event. Call with the conversation lock held."""
    with open(_dir(conversation_id) / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, default=str) + "\n")


def read_events(conversation_id: str) -> list[dict]:
    f = _dir(conversation_id) / "events.jsonl"
    out = []
    try:
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    except FileNotFoundError:
        pass
    return out


def write_events(conversation_id: str, events: list[dict]) -> None:
    """Replace the event file. Call with the conversation lock held."""
    f = _dir(conversation_id) / "events.jsonl"
    tmp = f.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(e, default=str) + "\n" for e in events), encoding="utf-8")
    os.replace(tmp, f)


def drop_stale(events: list[dict], now_ns: int | None = None) -> list[dict]:
    now_ns = now_ns or time.time_ns()
    return [e for e in events if now_ns - int(e.get("ts_ns") or 0) < EVENT_TTL_NS]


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
    return next(
        (f for f in _pending_dir(conversation_id).glob("*.json") if _key_of(f) == want),
        None,
    )


def save_pending(conversation_id: str, key: str, record: dict) -> list[str]:
    """Store a turn until the server accepts it. Call with the conversation lock held.

    File names start with the zero-padded stop time, so name order is age order.
    Returns the keys dropped to stay within PENDING_MAX.
    """
    d = _pending_dir(conversation_id)
    f = d / f"{int(record['stop_ns']):020d}-{_safe(key)}.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, default=str), encoding="utf-8")
    os.replace(tmp, f)
    dropped = []
    turns = [p for p in sorted(d.glob("*.json")) if _key_of(p)]
    for old in turns[:-PENDING_MAX]:
        old.unlink(missing_ok=True)
        dropped.append(_key_of(old))
    return dropped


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
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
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
