"""Find the subagents a turn started and hang each one on its tool call.

Cursor writes a subagent's transcript next to its parent's:
  <transcripts>/<parent id>/<parent id>.jsonl
  <transcripts>/<parent id>/subagents/<subagent id>.jsonl

The parent's Task call does not name the subagent, but the subagent's user line
is exactly the call's prompt, so that links the two. Hooks inside a subagent
carry the subagent's own conversation id, so its events sit in their own state
folder. Its subagentStop event is filed under the parent.

No third-party imports: a stop hook without uv still has to save the turn.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from . import state as _state
from . import transcript as _t
from .debug import debug_log
from .text import event_ns

# Subagents can start subagents. This keeps a runaway chain off Python's recursion
# limit. The Codex plugin stops at the same depth.
MAX_DEPTH = 32
# File times can be coarser than the hook clock.
_MTIME_SLACK_NS = 2 * 10**9


def is_subagent(payload: dict) -> bool:
    """True if this hook ran inside a subagent, whose steps go in its parent's trace."""
    tpath = payload.get("transcript_path")
    if tpath:
        return Path(tpath).parent.name == "subagents"
    return bool(payload.get("parent_agent_id"))


def _norm(text) -> str:
    return " ".join(text.split()) if isinstance(text, str) else ""


def _prompt(call: dict) -> str:
    """The prompt a tool call was given, or "" for a call that cannot be a Task."""
    args = call.get("input")
    return _norm(args.get("prompt")) if isinstance(args, dict) else ""


def _stops_of(child_id: str, events: list[dict]) -> list[dict]:
    """This subagent's subagentStop events, oldest first. A resumed one has several."""

    def ids(e: dict) -> tuple:
        path = e.get("agent_transcript_path")
        return e.get("child_conversation_id"), e.get("subagent_id"), path and Path(path).stem

    stops = [e for e in events if e.get("event") == "subagentStop" and child_id in ids(e)]
    return sorted(stops, key=event_ns)


def _load_runs(
    dirs: list[Path], events: list[dict], since_ns: int, parsed: dict[Path, list[_t.Turn]]
) -> list[dict]:
    """Every prompt given to a subagent in dirs, in the order the runs finished.

    A file last written before this turn started belongs to an older turn.
    parsed keeps the files already read, since every parent looks in the shared folder.
    """
    files = []
    for f in {f for d in dirs for f in d.glob("*.jsonl")}:
        try:
            mtime_ns = f.stat().st_mtime_ns
        except OSError:
            continue
        if mtime_ns >= since_ns - _MTIME_SLACK_NS:
            files.append((mtime_ns, f))

    runs = []
    for mtime_ns, f in sorted(files):
        try:
            if f not in parsed:
                parsed[f] = _t.all_turns(_t.read_records(f))
            turns = parsed[f]
        except Exception as e:
            debug_log(f"stop: skipped subagent {f.stem}: {type(e).__name__}: {e}")
            continue
        stops = _stops_of(f.stem, events)
        for turn in turns:
            # The recorded task can be cut in the middle, so compare its start.
            head = _norm(turn.user_text)[:200]
            only_stop = stops[0] if len(turns) == len(stops) == 1 else {}
            stop = next((e for e in stops if _norm(e.get("task"))[:200] == head), only_stop)
            if stop:
                stops.remove(stop)
            runs.append(
                {"id": f.stem, "turn": turn, "stop": stop, "end_ns": event_ns(stop) or mtime_ns}
            )
    return sorted(runs, key=lambda r: (r["end_ns"], r["turn"].index))


def is_spawn_name(name) -> bool:
    """True for a tool that starts a subagent: Cursor's Task, or the Grok CLI's names for it."""
    return name in ("Task", "task", "spawn_subagent")


def is_background(call: dict) -> bool:
    """True if this tool call started a subagent that can outlive the turn."""
    args = call.get("input")
    if not isinstance(args, dict) or not is_spawn_name(call.get("name")):
        return False
    run = args.get("run_in_background")
    # The Grok CLI spawns subagents in the background unless told otherwise.
    return run is True or (call["name"] != "Task" and run is None)


def attach_subagents(
    turn: _t.Turn, events: list[dict], tpath: str, stop_ns: int
) -> tuple[dict[str, list[dict]], bool]:
    """Set call["subagent"] on every tool call of turn that started one.

    A subagent that cannot be found or read is left out; the turn itself still
    goes out. Returns used events and whether a background child is unfinished.
    """
    path = Path(tpath)
    top = path.parent if path.parent.name == path.stem else path.with_suffix("")
    since_ns = min((event_ns(e) for e in events if e.get("ts_ns")), default=0)
    taken: set[tuple[str, int]] = set()
    used: dict[str, list[dict]] = {}
    parsed: dict[Path, list[_t.Turn]] = {}
    waiting = False

    def own_events(run: dict, stops: list[dict]) -> list[dict]:
        # A subagent resumed in the same turn has one event file for all its runs.
        end_ns = event_ns(run["stop"]) or stop_ns
        begin_ns = max([event_ns(e) for e in stops if event_ns(e) < end_ns], default=since_ns - 1)
        with _state.conversation_lock(run["id"]):
            recorded = _state.read_events(run["id"])
        return [e for e in recorded if begin_ns < event_ns(e) <= end_ns]

    def attach(parent: _t.Turn, parent_events: list[dict], dirs: list[Path], depth: int) -> None:
        nonlocal waiting
        groups: dict[str, list[dict]] = {}
        for call in (c for step in parent.steps for c in step.tool_calls):
            if prompt := _prompt(call):
                groups.setdefault(prompt, []).append(call)
        if not groups:
            return
        if depth > MAX_DEPTH:
            debug_log(f"stop: left out subagents nested deeper than {MAX_DEPTH}")
            return

        runs_by_prompt: dict[str, list[dict]] = {}
        for run in _load_runs(dirs, parent_events, since_ns, parsed):
            runs_by_prompt.setdefault(_norm(run["turn"].user_text), []).append(run)
        linked = []
        for prompt, calls in groups.items():
            same = [
                r for r in runs_by_prompt.get(prompt, ()) if (r["id"], r["turn"].index) not in taken
            ]
            unlinked = []
            pairs = []
            for call in calls:
                previous = call.get("subagent")
                if not previous:
                    unlinked.append(call)
                    continue
                run = next(
                    (
                        r
                        for r in same
                        if (r["id"], r["turn"].index) == (previous["id"], previous["turn"]["index"])
                    ),
                    None,
                )
                if run:
                    same.remove(run)
                    pairs.append((call, run))
                elif is_background(call):
                    waiting |= not (previous["stop"] or previous["turn"]["ended"])
            # Two calls with one prompt but a single run: whose it is, is unknown.
            if len(same) >= len(unlinked) and unlinked:
                pairs.extend(zip(unlinked, same[-len(unlinked) :]))
            else:
                waiting |= any(is_background(c) for c in unlinked)
            for call, run in pairs:
                taken.add((run["id"], run["turn"].index))
                linked.append((call, run))

        # This level claims its runs before any of them looks for its own subagents.
        for call, run in linked:
            child_id, child, stop = run["id"], run["turn"], run["stop"]
            try:
                child_events = own_events(run, _stops_of(child_id, parent_events))
                below = [top.parent / child_id / "subagents", top / "subagents"]
                attach(child, child_events, below, depth + 1)
                args = call["input"]
                waiting |= is_background(call) and not (stop or child.ended)
                call["subagent"] = {
                    "id": child_id,
                    "type": stop.get("subagent_type") or args.get("subagent_type") or "",
                    "model": stop.get("model_id") or stop.get("model") or args.get("model") or "",
                    "stop": stop,
                    "end_ns": run["end_ns"],
                    "turn": asdict(child),
                    "events": child_events,
                }
                used.setdefault(child_id, []).extend(child_events)
            except Exception as e:
                debug_log(f"stop: skipped subagent {child_id}: {type(e).__name__}: {e}")

    attach(turn, events, [top / "subagents"], 1)
    return used, waiting


def is_over(child: dict) -> bool:
    """True if a linked subagent (call["subagent"]) has finished.

    Grok children carry an "over" flag, because their "stop" is a status dict
    that is always truthy. Cursor children have no "over"; their stop event or
    ended turn says the child is done.
    """
    if "over" in child:
        return bool(child["over"])
    return bool(child["stop"] or child["turn"]["ended"])


def last_background_sign(turn: _t.Turn) -> int:
    """When a background subagent that still runs last did something, 0 if none runs."""
    newest = 0
    for child in (c.get("subagent") for step in turn.steps for c in step.tool_calls):
        if not child:
            continue
        below = last_background_sign(_t.turn_from_dict(child["turn"]))
        own = 0 if is_over(child) else max([child["end_ns"], *map(event_ns, child["events"])])
        newest = max(newest, own, below)
    return newest


def forget_events(used: dict[str, list[dict]]) -> None:
    """Drop subagent events that are now stored in a pending turn."""
    for child_id, events in used.items():
        if events:
            with _state.conversation_lock(child_id):
                rest = _state.without(_state.read_events(child_id), events)
                _state.write_events(child_id, rest)
