"""Grok CLI hooks, notes, subagents, and the worker's pass over the notes.

The CLI's hooks write a note per turn. A background worker reads the note and
the CLI transcript, builds the finished turn, saves it as pending and sends it.
Only turn_completed ends a turn: an end hook alone proves nothing, because
another plugin's hook can keep the agent working.

The Send half is shared with Cursor (emit.py, send.py, spans.py). This module is
the CLI's Collect half: what a turn is, when it is over, and what its tokens are.
No third-party imports: hooks run under plain python3.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict
from pathlib import Path

from . import app
from . import grok_transcript as _gt
from . import state as _state
from .config import load_config
from .debug import debug_log
from .subagents import is_spawn_name
from .text import TOKEN_ATTRS, head
from .transcript import Step, Turn

PROMPT_EVENT = "UserPromptSubmit"
END_EVENTS = ("Stop", "StopFailure", "StopCancelled")
TOOL_EVENTS = ("PostToolUse", "PostToolUseFailure", "SubagentStop")
# A turn that is over gets a quiet minute: a late turn_completed can still bring tokens.
LOST_QUIET_NS = 60 * 10**9
# Nothing says it is over, like a long silent build: this long without data ends it.
SILENT_NS = 30 * 60 * 10**9
LIVE_AFTER_NS = 60 * 10**9
LIVE_EVERY_S = 30.0
SESSION_END_WAIT_S = 4.0
TICKS_PER_USD = 10_000_000_000
TOTAL_KEYS = tuple(TOKEN_ATTRS)
_ERROR_REASONS = ("error", "rate_limit", "refusal")
WAKE = ".wake"
# What a subagent that still works needs to be read again.
_META_KEYS = (
    "subagent_id",
    "child_session_id",
    "subagent_type",
    "effective_model_id",
    "model",
    "prompt",
    "started_at",
    "file",
)


def _turn_id(payload: dict) -> str:
    return str(payload.get("promptId") or "")


def _session(payload: dict) -> str:
    return str(payload.get("sessionId") or "")


def _folders(source: dict) -> list:
    """The folder of a hook payload or a note, for its settings and git."""
    cwd = source.get("cwd")
    return [str(cwd)] if cwd else []


def _find_transcript(session: str) -> str:
    """A session's transcript, "" if it has none yet.

    The CLI names the folder above it after the working folder, in its own encoding.
    The session id is unique, so that name is not needed.
    """
    if not re.fullmatch(r"[\w.-]*\w[\w.-]*", session):
        return ""  # not a plain folder name
    found = (app.home() / "sessions").glob(f"*/{session}/updates.jsonl")
    return str(max(found, key=_mtime, default=""))


# ---------------------------------------------------------------------------
# Notes: one per turn, saved from the hooks
# ---------------------------------------------------------------------------


def _find(notes: list[dict], turn: str) -> dict | None:
    return next((n for n in notes if str(n.get("turn")) == turn), None)


def _put(notes: list[dict], note: dict) -> None:
    old = _find(notes, str(note.get("turn")))
    if old is not None:
        notes[notes.index(old)] = note
    else:
        notes.append(note)


def _save_note(cid: str, note: dict) -> None:
    with _state.conversation_lock(cid):
        notes = _state.read_notes(cid)
        _put(notes, note)
        _state.write_notes(cid, notes)


def _drop_note(cid: str, turn: str) -> None:
    """Remove a note whose turn is complete. Call without the conversation lock."""
    with _state.conversation_lock(cid):
        notes = _state.read_notes(cid)
        kept = [n for n in notes if str(n.get("turn")) != turn]
        if len(kept) != len(notes):
            _state.write_notes(cid, kept)


def _change(cid: str, turn: str, change) -> dict | None:
    """Update one note under the conversation lock. None if there is no such note."""
    with _state.conversation_lock(cid):
        notes = _state.read_notes(cid)
        note = _find(notes, turn)
        if note is None:
            return None
        change(note)
        _state.write_notes(cid, notes)
        return note


def _touch_wake() -> None:
    try:
        _state.ensure_root()
        (_state.STATE_ROOT / WAKE).touch()
    except OSError:
        pass


def _start_worker(cfg) -> None:
    from . import emit  # emit imports grok lazily, so not at load time

    emit._start_recovery(cfg)


def _warm() -> None:
    from . import emit

    emit._warm_uv()


def _on_prompt(payload: dict) -> None:
    cfg = load_config(_folders(payload))
    cid, tid = _session(payload), _turn_id(payload)
    if not cfg.api_key or not cfg.enabled or not cid or not tid:
        return
    now = time.time_ns()
    note = {
        "session": cid,
        "turn": tid,
        "start_ns": now,
        "prompt": str(payload.get("prompt") or ""),
        "cwd": str(payload.get("cwd") or ""),
        # Missing on a session's first prompt, when the file is not there yet.
        "transcript": str(payload.get("transcriptPath") or ""),
        "updated_ns": now,
    }
    with _state.conversation_lock(cid):
        notes = _state.read_notes(cid)
        old = _find(notes, tid)
        if old:
            note["start_ns"] = old.get("start_ns") or now
            note["read"] = old.get("read", 0)
        _put(notes, note)
        _state.write_notes(cid, notes)
    _warm()
    _start_worker(cfg)


def _on_end(payload: dict, event: str) -> None:
    cfg = load_config(_folders(payload))
    cid, tid = _session(payload), _turn_id(payload)
    if not cid or not tid:
        return
    now = time.time_ns()
    status = {"Stop": "completed", "StopFailure": "error", "StopCancelled": "cancelled"}[event]
    # A normal Stop has a reason too ("end_turn"), which is no error.
    why = {"StopFailure": "error", "StopCancelled": "reason"}.get(event, "")
    error = str(payload.get(why) or "")
    answer = str(payload.get("lastAssistantMessage") or "")
    git = _git(payload)

    def change(note):
        note["status"] = status
        note["error"] = error
        note["answer"] = answer
        note["git"] = git or note.get("git") or []
        note["updated_ns"] = now

    if _change(cid, tid, change):
        _touch_wake()
        _start_worker(cfg)


def _git(payload: dict) -> list:
    from . import emit

    try:
        # The CLI gives the folder as cwd, not workspace_roots.
        roots = {"workspace_roots": _folders(payload)}
        repo, ref = emit._resolve_git(roots, _state.ConversationState())
        return [repo, ref]
    except Exception:
        return []


def _on_session_end(payload: dict) -> None:
    """The last Stop of a CLI run: mark the session ended, save, and wait briefly."""
    cfg = load_config(_folders(payload))
    cid = _session(payload)
    if not cid:
        return
    now = time.time_ns()
    with _state.conversation_lock(cid):
        notes = _state.read_notes(cid)
        for note in notes:
            note["session_end"] = True  # not a sign of life: the turn's own times stay
        _state.write_notes(cid, notes)
    _touch_wake()
    _start_worker(cfg)
    if not cfg.api_key or not cfg.enabled:
        return
    until = time.monotonic() + SESSION_END_WAIT_S
    collect(now, until, None, send=False)  # save finished turns as pending, no packages here
    _touch_wake()  # again, for a worker that looked before they were saved
    while time.monotonic() < until and _session_pending(cid):
        time.sleep(0.1)


def _session_pending(cid: str) -> bool:
    return _state.session_pending(cid)


def handle_hook(payload: dict) -> None:
    """One CLI hook. Never raises: the hook script always exits 0."""
    event = str(payload.get("hook_event_name") or "")
    try:
        # A hook from inside a subagent has the subagent's own session and turn id. It can
        # start the worker, but never starts or ends a turn.
        inside = bool(payload.get("subagentType"))
        if event in TOOL_EVENTS or (inside and event in (PROMPT_EVENT, *END_EVENTS)):
            cfg = load_config(_folders(payload))
            if cfg.api_key:
                _start_worker(cfg)
        elif event == PROMPT_EVENT:
            _on_prompt(payload)
        elif event == "Stop" and not _turn_id(payload):
            _on_session_end(payload)
        elif event in END_EVENTS:
            _on_end(payload, event)
    except Exception as e:
        debug_log(f"grok: hook {event} failed: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# The worker: collect notes into traces
# ---------------------------------------------------------------------------


def _mtime(path) -> int:
    if not path:
        return 0  # Path("") is the current folder
    try:
        return Path(path).stat().st_mtime_ns
    except (OSError, TypeError):
        return 0


def collect(now_ns: int, deadline: float, pace=None, send: bool = True) -> bool:
    """One worker pass over the notes. True while a turn still waits for an end.

    send=False only saves finished turns as pending: the hook has no packages.
    """
    unfinished = False
    for note in _state.list_notes():
        if time.monotonic() >= deadline:
            break
        key = ("note", note.get("session"), note.get("turn"))
        if pace and not pace.due(key):
            continue
        began = time.monotonic()
        try:
            unfinished |= _collect_note(note, now_ns, deadline, pace, send)
        except Exception as e:
            debug_log(f"grok: collect failed for {key}: {type(e).__name__}: {e}")
        if pace:
            pace.done(key, began)
    return unfinished


def _collect_note(note: dict, now_ns: int, deadline: float, pace, send: bool) -> bool:
    cfg = load_config(_folders(note))
    cid, tid = str(note.get("session") or ""), str(note.get("turn") or "")
    if not cfg.api_key or not cfg.enabled or not cid or not tid:
        return False
    path = note.get("transcript") or ""
    mtime = _mtime(path)
    if not mtime:
        path = note["transcript"] = _find_transcript(cid)
        mtime = _mtime(path)
    # A lost turn was already sent up to this file. Only new lines can add to it,
    # and a later hook starts a worker then. Reading it again every pass is waste.
    if note.get("lost_ns") and mtime <= int(note.get("read_mtime") or 0):
        return False
    start_ns = int(note.get("start_ns") or 0)
    upd = _gt.read_updates(path, tid, note.get("prompt") or "", start_ns)
    base = max(upd.last_ns, int(note.get("updated_ns") or 0))
    if upd.newer_working and upd.newer_ns:
        # A newer turn writing says nothing about ours: bound ours by its start.
        last = min(base, upd.newer_ns) if base else upd.newer_ns
    elif upd.newer_working:
        last = base
    else:
        last = max(base, mtime)
    quiet = now_ns - last
    over = upd.complete or upd.newer_working or bool(note.get("session_end"))
    if not over and quiet >= SILENT_NS:
        # The parent writes nothing while it waits for a subagent that works.
        ids = [str(m.get("child_session_id") or "") for m in _metas(note, upd).values()]
        quiet = now_ns - max([last, *(_mtime(_find_transcript(i)) for i in ids)])
    lost = not upd.complete and ((over and quiet >= LOST_QUIET_NS) or quiet >= SILENT_NS)

    if upd.complete or lost:
        note["read_mtime"] = mtime  # what was read, not what landed while reading
        return _build(cfg, note, upd, now_ns, deadline, pace, send, lost)
    if note.get("status"):
        return True  # an end hook came; the worker still waits for turn_completed
    if send and upd.turn and now_ns - start_ns >= LIVE_AFTER_NS:
        _live(cfg, note, upd, now_ns, deadline, pace)
    return False


def _status(upd) -> str:
    if not upd.complete:
        return ""
    if upd.status in ("cancelled", "max_turn_requests"):
        return "cancelled"
    # An error can also come with another stop reason, like an answer that was cut.
    return "error" if upd.error or upd.status in _ERROR_REASONS else "completed"


def _reply_turn(note: dict, upd) -> Turn | None:
    """The turn to send. None for a prompt that another hook blocked, or that never ran."""
    if upd.blocked:
        return None
    answer = note.get("answer") or ""
    if not upd.turn:
        return Turn(0, note.get("prompt") or "", [Step(answer)]) if answer else None
    if not upd.turn.steps and answer:
        upd.turn.steps = [Step(answer)]
    return upd.turn


def _events(note: dict, upd) -> list[dict]:
    """The turn's hook events as the span builder knows them: its start and tool results."""
    start = {"event": "beforeSubmitPrompt", "ts_ns": int(note.get("start_ns") or 0)}
    return [start, *upd.events]


def _payload(cfg, note: dict, upd, lost: bool) -> dict:
    out = {
        "model": upd.model,
        "status": _status(upd) or note.get("status") or "",
        "workspace_roots": _folders(note),
    }
    if not lost:
        out.update(upd.usage)
    return out


def _labels(upd, note: dict, lost: bool) -> dict:
    tag = app.current.tag
    out = {}
    status, saved = _status(upd) or note.get("status"), str(note.get("error") or "")
    if status == "cancelled":
        out[f"{tag}.cancel_reason"] = upd.cancel or saved or "cancelled"
    elif status == "error":
        out[f"{tag}.error_kind"] = upd.error or saved or upd.status or "error"
    if upd.incomplete:
        out[f"{tag}.incomplete"] = True
    if lost:
        out[f"{tag}.lost"] = True
    return out


def _stop_ns(note: dict, upd, lost: bool) -> int:
    """When the turn ended: its last line or hook. A lost turn ends at its last saved line."""
    if upd.complete and upd.last_ns:
        return upd.last_ns  # later lines, like a subagent's end, are not this turn's
    last = max(upd.last_ns, int(note.get("updated_ns") or 0))
    if lost or upd.newer_ns:
        return last  # a newer turn's file time is not this turn's end
    return max(last, _mtime(note.get("transcript")))


def _decorate(rec: dict, note: dict, upd, waiting: bool, lost: bool) -> None:
    rec["labels"] = {**rec.get("labels", {}), **_labels(upd, note, lost)}
    rec["usage"] = dict(rec.get("usage") or {})
    if not lost:
        rec["usage"].update({k: v for k, v in upd.usage.items() if k not in rec["usage"]})
    rec["exact_zeros"] = any(True for _ in _children(rec.get("turn") or {}))
    known_cost = not (lost or upd.incomplete)
    rec["cost_ticks"] = (upd.cost or None) if known_cost else None
    rec["cost_total"] = _gt.cost_usd(upd.cost) if rec["cost_ticks"] else None
    rec["incomplete"] = upd.incomplete
    if waiting:
        rec["subagent_wait"] = {"until": time.time_ns() + 60 * 10**9}
    if lost:
        rec["lost"] = True


def _build(
    cfg, note: dict, upd, now_ns: int, deadline: float, pace, send: bool, lost: bool
) -> bool:
    from . import emit

    cid, tid = note["session"], note["turn"]
    read_before = int(note.get("read") or 0)
    turn = _reply_turn(note, upd)
    waiting, rec = False, None
    if turn is not None:
        subs = _subagents(note, upd, turn, now_ns)
        waiting = any(not s.get("over") for s in subs)
        payload = _payload(cfg, note, upd, lost)
        stop_ns = _stop_ns(note, upd, lost)
        git = note.get("git") or _git(note)
        with _state.conversation_lock(cid):
            st = _state.load_state(cid)
            events = _events(note, upd)
            rec = emit._queue_turn(cfg, cid, st, tid, turn, None, events, payload, stop_ns, git)
            if rec:
                _decorate(rec, note, upd, waiting, lost)
                if subs and not waiting:
                    _split(rec)
                _state.replace_pending(cid, tid, rec)
            _state.save_state(cid, st)
    # A note lives until its turn has a turn_completed. A lost turn stays, because
    # it can go on, but only new lines move its time, so the 7-day prune reaches it.
    note["read"] = upd.lines
    if upd.lines > read_before:
        note["updated_ns"] = max(int(note.get("updated_ns") or 0), upd.last_ns)
    if lost:
        note["lost_ns"] = now_ns
    if upd.complete:
        _drop_note(cid, tid)
    else:
        _save_note(cid, note)
    if rec and send:
        emit._send_pending(cfg, rec, deadline, pace)
    return waiting or (bool(note.get("status")) and not upd.complete and not lost)


def _live(cfg, note: dict, upd, now_ns: int, deadline: float, pace) -> None:
    from . import emit

    key = ("live", note.get("session"), note.get("turn"))
    if pace and not pace.due(key):
        return
    turn = upd.turn
    if turn is None:
        return
    _subagents(note, upd, turn, now_ns)  # links the children into the turn
    payload = _payload(cfg, note, upd, lost=False)
    rec = emit._turn_record(
        cfg,
        note["session"],
        note["turn"],
        turn,
        _events(note, upd),
        payload,
        max(upd.last_ns, int(note.get("updated_ns") or 0)),
        note.get("git") or [],
    )
    _decorate(rec, note, upd, waiting=False, lost=False)
    began = time.monotonic()
    with _state.send_lock(note["session"]) as acquired:
        if not acquired:
            return
        if not _state.has_pending(note["session"], note["turn"]):
            try:
                emit._send(cfg, rec, deadline, live=True, running=True)
            except Exception as e:
                debug_log(f"grok: live send failed: {type(e).__name__}: {e}")
    if pace:
        pace.done(key, began, LIVE_EVERY_S)


# ---------------------------------------------------------------------------
# Subagents: find each run, link it to its spawn_subagent call, split the tokens
# ---------------------------------------------------------------------------


def _read_json(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _call_prompt(call: dict) -> str:
    args = call.get("input")
    return head(args.get("prompt")) if isinstance(args, dict) else ""


def _metas(note: dict, upd) -> dict[str, dict]:
    """The subagents this turn started: id -> what the CLI saved about it.

    The parent's transcript names the turn that started each one. The result of a
    spawn call proves it too. meta.json adds the prompt, the times and the status.
    """
    out = {sid: dict(line) for sid, line in upd.spawned.items()}
    for event in upd.events:
        if event.get("subagent_id"):
            out.setdefault(event["subagent_id"], {})
    path = note.get("transcript")
    files = Path(path).parent.glob("subagents/*/meta.json") if path else ()
    for file in files:
        meta = _read_json(file)
        sid = str(meta.get("subagent_id") or file.parent.name)
        if sid in out:
            out[sid].update(meta, file=str(file))
    return {sid: {**meta, "subagent_id": sid} for sid, meta in out.items()}


def _child(meta: dict, now_ns: int) -> dict:
    """Read one subagent. It is a session of its own, in its own folder."""
    since = _gt.ns(meta.get("started_at"))
    upd = _gt.read_run(_find_transcript(str(meta.get("child_session_id") or "")), since)
    prompt = str(meta.get("prompt") or "")
    turn = upd.turn or Turn(0, prompt, [])
    turn.user_text = turn.user_text or prompt
    saved = str(meta.get("status") or "")
    if saved in ("", "running"):
        # With no saved status, its transcript is all there is.
        over = upd.complete and not saved
    else:
        # Its last lines can still be on their way. A cancelled one may never write an end.
        last = max(upd.last_ns, since, _gt.ns(meta.get("completed_at")))
        over = upd.complete or now_ns - last >= LOST_QUIET_NS
    status = {"failed": "error", "running": ""}.get(saved, saved) or _status(upd)
    return {
        "id": meta["subagent_id"],
        "type": str(meta.get("subagent_type") or ""),
        "model": str(meta.get("effective_model_id") or meta.get("model") or upd.model),
        "meta": {k: v for k, v in meta.items() if k in _META_KEYS},
        "over": over,
        "error": str(meta.get("error") or "") or upd.error,
        "usage": upd.usage if upd.complete else {},
        "cost": upd.cost,
        "finished_ns": upd.last_ns if upd.complete else 0,
        "turn": asdict(turn),
        "events": upd.events,
        "stop": {"status": status},
        "end_ns": upd.last_ns,
    }


def _refresh(sub: dict, now_ns: int) -> None:
    """Read a subagent that still works again: its new steps, its end and its tokens."""
    saved = sub.get("meta") or {"subagent_id": sub["id"]}
    meta = {**saved, **(_read_json(saved["file"]) if saved.get("file") else {})}
    # A later turn can wake the same subagent, which starts a new run. Ours began here.
    meta["started_at"] = saved.get("started_at") or meta.get("started_at")
    new = _child(meta, now_ns)
    if new["end_ns"] >= int(sub.get("end_ns") or 0):  # else its session was deleted
        sub.update(new)


def _subagents(note: dict, upd, turn: Turn, now_ns: int) -> list[dict]:
    """Find this turn's subagent runs, hang known ones on their call, return all."""
    metas = _metas(note, upd)
    spawns = [c for s in turn.steps for c in s.tool_calls if is_spawn_name(c.get("name"))]
    ids = {e.get("tool_use_id"): e.get("subagent_id") for e in upd.events}
    left = dict(metas)
    children = []

    def take(sid: str) -> dict:
        children.append(_child(left.pop(sid), now_ns))
        return children[-1]

    for call in spawns:
        sid = ids.get(call.get("id"))
        if sid in left:
            call["subagent"] = take(sid)
    for call in spawns:
        prompt = _call_prompt(call)
        if call.get("subagent") or not prompt:
            continue
        # A failed call has no id. Only one call and one run with that prompt is sure.
        same_calls = [c for c in spawns if _call_prompt(c) == prompt]
        same = [sid for sid, m in metas.items() if head(m.get("prompt")) == prompt]
        if len(same_calls) == 1 and len(same) == 1 and same[0] in left:
            call["subagent"] = take(same[0])
    turn.subagents = [take(sid) for sid in list(left)]
    return children


def _children(turn: dict):
    """Every subagent stored in a turn, attached to a call or under the turn."""
    for step in turn.get("steps") or []:
        for call in step.get("tool_calls") or []:
            child = call.get("subagent")
            if child:
                yield child
                yield from _children(child.get("turn") or {})
    for child in turn.get("subagents") or []:
        yield child
        yield from _children(child.get("turn") or {})


def finish_subagents(cfg, rec: dict, start_until: float, pace) -> bool:
    """True when the root can go. Splits tokens once, when every subagent is over."""
    subs = list(_children(rec.get("turn") or {}))
    for sub in subs:
        if not sub.get("over"):
            _refresh(sub, time.time_ns())
    if any(not s.get("over") for s in subs):
        # A background child gets 30 quiet minutes. One never seen at work gets a minute.
        still = [s for s in subs if not s.get("over")]
        seen = [s.get("end_ns") or 0 for s in still]
        last = max(seen) if any(seen) else int(rec.get("stop_ns") or 0)
        until = last + (SILENT_NS if any(seen) else LOST_QUIET_NS)
        wait = rec.get("subagent_wait") or {}
        if time.time_ns() < until:
            if until - int(wait.get("until") or 0) > LOST_QUIET_NS:
                wait["until"] = until
                rec["subagent_wait"] = wait
                _save(rec)
            live_key = ("live", rec["conversation_id"], rec["key"])
            if (
                pace
                and pace.due(live_key)
                and time.time_ns() - int(rec.get("stop_ns") or 0) >= LIVE_AFTER_NS
            ):
                # Send the child's finished steps while the parent waits for it.
                began = time.monotonic()
                try:
                    from . import emit

                    emit._send(cfg, rec, start_until, live=True)
                except Exception as e:
                    debug_log(f"grok: live subagent send failed: {type(e).__name__}: {e}")
                pace.done(live_key, began, LIVE_EVERY_S)
            return False
        for sub in still:
            sub["over"] = True  # its wait is over: send what we have and close the trace
    if not rec.get("split"):
        _split(rec)
    rec.pop("subagent_wait", None)
    _save(rec)
    return True


def _save(rec: dict) -> None:
    with _state.conversation_lock(rec["conversation_id"]):
        _state.replace_pending(rec["conversation_id"], rec["key"], rec)


def _split(rec: dict) -> None:
    """Take each subagent's counts off the parent's total once, and the cost too."""
    total = dict(rec.get("usage") or {})
    subs = list(_children(rec.get("turn") or {}))
    incomplete = bool(rec.get("incomplete"))
    done_ns = int(rec.get("stop_ns") or 0)
    for sub in subs if total else ():  # a lost turn has no total to take from
        if incomplete and int(sub.get("finished_ns") or 0) > done_ns:
            continue  # it finished after the total was made, so it is not in it
        own = dict(sub.get("usage") or {})
        if not own or any(total.get(k, 0) - v < 0 for k, v in own.items()):
            # No count, or more than the parent has: it stays on the parent.
            sub["usage"] = dict.fromkeys(TOTAL_KEYS, 0)
            continue
        for k, v in own.items():
            total[k] = total.get(k, 0) - v

    cost = rec.get("cost_ticks")
    shares = [s.get("cost") or 0 for s in subs]
    known = cost is not None and all(shares) and sum(shares) <= cost
    for sub, share in zip(subs, shares):
        sub["cost_total"] = share / TICKS_PER_USD if known else None  # None sends no cost
    rec["usage"] = total
    rec["cost_total"] = (cost - sum(shares)) / TICKS_PER_USD if known else None
    rec["exact_zeros"] = True
    rec["split"] = True
