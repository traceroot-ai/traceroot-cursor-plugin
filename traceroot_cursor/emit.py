"""Hook dispatch.

Recording hooks (fast, no traceroot import):
  beforeSubmitPrompt, postToolUse, postToolUseFailure, afterAgentThought,
  afterAgentResponse, subagentStop
  -> append one event to the conversation's events.jsonl

worker (started by the recording hooks, runs beside them):
  -> send the finished steps of a turn that has been running for a while
  -> send turns whose stop hook never came, and turns that failed to send

stop hook:
  -> wait briefly for the transcript to finish the turn
  -> join transcript structure with this turn's events
  -> add the steps of every subagent the turn started (subagents.py)
  -> store the turn as pending, then send what the worker has not sent, the root last
  -> mark it sent only when the server accepts it; a failed turn stays
     pending and the next stop (any conversation) sends it again

Fail open: every handler returns quietly on missing config or bad input.
`dispatch` always returns the JSON Cursor expects on stdout.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from . import app
from . import state as _state
from . import transcript as _t
from .config import load_config
from .debug import debug_log
from .subagents import attach_subagents, forget_events, is_subagent, last_background_sign
from .text import (
    TOKEN_ATTRS,
    TOOL_EVENTS,
    canonical_input,
    event_ns,
    input_hash,
    middle_truncate,
)

RECORD_EVENTS = {
    "beforeSubmitPrompt",
    *TOOL_EVENTS,
    "afterAgentResponse",
    "afterAgentThought",
    "subagentStop",
}
_KEEP_FIELDS = (
    "generation_id",
    "parent_agent_id",
    "transcript_path",  # on every event: the first prompt of a chat can have none yet
    "prompt",
    "text",
    "tool_name",
    "tool_input",
    "tool_output",
    "tool_use_id",
    "duration",
    "error_message",
    "error",
    "failure_type",
)
_EXTRA_FIELDS = {
    # Keep metadata stop would bring in case the hook never comes.
    "beforeSubmitPrompt": ("model", "model_id", "workspace_roots", "cursor_version"),
    "afterAgentThought": ("duration_ms",),
    "subagentStop": (
        "subagent_id",
        "child_conversation_id",
        "agent_transcript_path",
        "subagent_type",
        "model",
        "model_id",
        "status",
        "task",
        "summary",
        "duration_ms",
        *TOKEN_ATTRS,
    ),
}
_LONG_FIELDS = {"tool_output", "text", "prompt", "task", "summary"}

_LOST_QUIET_NS = 60 * 10**9
_SETTLE_TIMEOUT_S = 2.0
_SETTLE_POLL_S = 0.1
_SEND_TIMEOUT_S = 5.0
_PROMPT_MATCH_CHARS = 200
# Older unsent turns retried per stop, after this turn. The stop hook has 30s.
_RETRY_PER_STOP = 3
# Time one stop may spend from entry; an older turn starts only if a full send
# still fits. Leaves room under Cursor's 30s for uv start-up and process exit.
_STOP_BUDGET_S = 20.0
_WORKER_BUDGET_S = 120.0
_SUBAGENT_WAIT_NS = 60 * 10**9
# A background subagent that was seen at work gets longer: one command can take this long.
_BACKGROUND_QUIET_NS = 30 * 60 * 10**9
# A turn running this long is sent in pieces. Most turns are over sooner and go in one request.
_LIVE_AFTER_NS = 60 * 10**9
_LIVE_EVERY_S = 30.0
_WORKER_MAX_DELAY_S = 15.0
_WORKER_START_GRACE_S = 10.0
_HOOK = Path(__file__).resolve().parents[1] / "hooks" / "traceroot_hook.py"


def _exporter(cfg):
    # Imported here, like traceroot below: recording hooks run without them.
    from opentelemetry.exporter.otlp.proto.http import Compression
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(
        endpoint=f"{cfg.host_url.rstrip('/')}/api/v1/public/traces",
        headers={"Authorization": f"Bearer {cfg.api_key}"},
        timeout=_SEND_TIMEOUT_S,
        compression=Compression.Gzip,
    )


def _git(root: str, *args: str) -> str:
    """Output of a git command run in root, or "" if it fails."""
    import subprocess  # stop hook only, like traceroot

    try:
        return subprocess.check_output(
            ["git", *args], cwd=root, stderr=subprocess.DEVNULL, text=True, timeout=2
        ).strip()
    except Exception:
        return ""


def _resolve_git(payload: dict, st) -> tuple:
    # Read on every stop: the commit moves when the agent or user commits mid-conversation.
    roots = payload.get("workspace_roots") or []
    ctx: dict = {}
    try:
        from traceroot import git_context

        if roots:  # with no folder open, the hook's own folder is not the user's repo
            ctx = git_context.git_context_from_files(roots[0])
            st.git_repo = ctx.get("git_repo") or st.git_repo
            st.git_ref = ctx.get("git_ref")
    except Exception:
        pass
    # traceroot reads only <root>/.git. In a worktree that is a file, and in a
    # subfolder of a repo it is missing, so ask git itself.
    if roots and not ctx.get("git_ref"):
        st.git_ref = _git(roots[0], "rev-parse", "HEAD") or st.git_ref
    if roots and not st.git_repo:
        url = _git(roots[0], "remote", "get-url", "origin")
        m = re.search(r"github\.com[:/](.+?)(?:\.git)?/?$", url)
        st.git_repo = m.group(1) if m else None
    # The workspace has no usable .git: fall back to what traceroot-py reads.
    env = os.environ
    repo = st.git_repo or env.get("TRACEROOT_GIT_REPO") or env.get("GITHUB_REPOSITORY") or None
    ref = st.git_ref or env.get("TRACEROOT_GIT_REF") or env.get("GITHUB_SHA") or None
    return repo, ref


def _dest(cfg) -> str:
    """Which project a turn belongs to, without storing the key itself."""
    return hashlib.sha256(f"{cfg.host_url.rstrip('/')}\n{cfg.api_key}".encode()).hexdigest()[:16]


def _export(cfg, spans) -> bool:
    """Post spans; True only if the server accepted them.

    The exporter's own timeout does not cover DNS, so the post runs on a daemon
    thread and a post still running after _SEND_TIMEOUT_S counts as failed.
    """
    from opentelemetry.sdk.trace.export import SpanExportResult

    # The exporter logs each retry to stderr; failures go to debug.log below instead.
    logging.getLogger("opentelemetry").setLevel(logging.CRITICAL)
    result: list = []
    # Log once per send when the key and traces would cross the network unencrypted.
    try:
        url = urlsplit(cfg.host_url)
        if url.scheme.lower() == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
            debug_log("send: host_url is not https, so the API key and traces are sent unencrypted")
    except ValueError:
        pass

    def post():
        exp = _exporter(cfg)
        try:
            result.append(exp.export(spans))
        except Exception as e:
            debug_log(f"stop: export raised {type(e).__name__}: {e}")
        finally:
            exp.shutdown()

    th = threading.Thread(target=post, daemon=True)
    th.start()
    th.join(_SEND_TIMEOUT_S + 1)
    return result == [SpanExportResult.SUCCESS]


def dispatch(payload: dict) -> dict:
    event = payload.get("hook_event_name")
    if app.current.name == "grok":
        from . import grok

        grok.handle_hook(payload)
        return {}
    if event in RECORD_EVENTS:
        handle_record(payload)
    elif event == "stop":
        handle_stop(payload)
    # beforeSubmitPrompt reads {"continue": ...}; every other hook accepts {}.
    return {"continue": True} if event == "beforeSubmitPrompt" else {}


def handle_record(payload: dict) -> None:
    event = payload.get("hook_event_name")
    cid = payload.get("conversation_id")
    if event == "subagentStop":
        cid = payload.get("parent_agent_id") or cid
    cfg = load_config(payload.get("workspace_roots"))
    if not cid or not cfg.api_key or not cfg.enabled:
        return
    if event == "afterAgentThought":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return
    ev = {"event": event, "ts_ns": time.time_ns()}
    for k in _KEEP_FIELDS + _EXTRA_FIELDS.get(ev["event"], ()):
        if k in payload:
            v = payload[k]
            ev[k] = middle_truncate(v, cfg.max_chars) if k in _LONG_FIELDS else v
    # Write and ApplyPatch inputs hold whole files. Keep a hash to match the
    # transcript's call by, and a cut copy for the span.
    tool_input = ev.get("tool_input")
    if tool_input is not None and len(canonical_input(tool_input)) > cfg.max_chars:
        ev["tool_input_hash"] = input_hash(tool_input)
        ev["tool_input"] = middle_truncate(tool_input, cfg.max_chars)
    with _state.conversation_lock(cid):
        _state.append_event(cid, ev)
    if ev["event"] == "beforeSubmitPrompt":
        _warm_uv()
    # Also from inside a subagent: its parent can wait on it for hours without an event.
    _start_recovery(cfg)


class _Pace:
    """Worker only: when each chat may be looked at again.

    A long run takes seconds to read, so it gets at most a tenth of the worker's time.
    """

    def __init__(self):
        self._next: dict = {}

    def due(self, what: tuple) -> bool:
        return time.monotonic() >= self._next.get(what, 0)

    def done(self, what: tuple, began: float, at_least_s: float = 0) -> None:
        now = time.monotonic()
        self._next[what] = now + max(at_least_s, 10 * (now - began))


def _worker_lock(cfg):
    return _state.try_lock(_state.STATE_ROOT / f".recovery-{_dest(cfg)}.lock")


def _spawn_hook(command: str, *args: str, env: dict | None = None) -> None:
    import subprocess

    extra = {"env": {**os.environ, **env}} if env else {}
    subprocess.Popen(
        ["sh", "-c", command, "sh", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        **extra,
    )


def _flags() -> str:
    """The app flag every worker command carries, before --recover."""
    return f" --{app.current.name}" if app.current.name != "cursor" else ""


def _uv_env() -> dict:
    """The Grok sandbox blocks uv's usual cache, so the plugin keeps its own."""
    if app.current.name == "cursor":
        return {}
    return {"UV_CACHE_DIR": str(_state.STATE_ROOT.parent / "traceroot-uv")}


def _start_recovery(cfg) -> None:
    """Keep dependency startup and recovery outside the app's hook process."""
    try:
        with _worker_lock(cfg) as available:
            if not available:
                return
            starting = _state.STATE_ROOT / f".recovery-{_dest(cfg)}.starting"
            if (
                starting.exists()
                and time.time_ns() - starting.stat().st_mtime_ns < _WORKER_START_GRACE_S * 10**9
            ):
                return
            uv = _uv_env()  # the Grok sandbox blocks uv's usual cache
            _spawn_hook(
                f'uv run --quiet --script "$1"{_flags()} --recover'
                f' || python3 "$1"{_flags()} --recover',
                str(_HOOK),
                **({"env": uv} if uv else {}),
            )
            starting.touch()
    except OSError as e:
        debug_log(f"stop: could not start recovery: {type(e).__name__}")


_WAKE_POLL_S = 0.25


def _wake_time(wake: Path | None) -> int:
    """When an end hook last touched the wake file, 0 if never or for Cursor."""
    try:
        return wake.stat().st_mtime_ns if wake else 0
    except OSError:
        return 0


def _worker_sleep(seconds: float, wake: Path | None, seen: int) -> bool:
    """Sleep, but stop early and return True when an end hook touched the wake file.

    seen is the wake time from before the last pass, so a touch during that pass counts.
    """
    if wake is None:
        time.sleep(seconds)
        return False
    end = time.monotonic() + seconds
    while _wake_time(wake) == seen:
        left = end - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(_WAKE_POLL_S, left))
    return True


def run_recovery() -> None:
    # Whether tracing is on is up to each turn's folder, so it is checked per turn.
    cfg = load_config()
    if not cfg.api_key:
        return
    dest = _dest(cfg)
    with _worker_lock(cfg) as acquired:
        if not acquired:
            return
        deadline = time.monotonic() + _WORKER_BUDGET_S
        delay = 1.0
        pace = _Pace()
        more = False
        # The Grok CLI end hook wakes a sleeping worker, so its 4 s wait is enough.
        wake = _state.STATE_ROOT / ".wake" if app.current.name != "cursor" else None
        while deadline - time.monotonic() >= _SEND_TIMEOUT_S + 1:
            # A config file can change while the worker waits.
            current = load_config()
            if _dest(current) != dest:
                return
            seen = _wake_time(wake)
            _recover_lost(time.time_ns(), deadline - (_SEND_TIMEOUT_S + 1), pace)
            more = _send_pending(current, None, deadline, pace)
            if app.current.name != "cursor":
                _state.drop_stale_everywhere()  # only handle_stop did it for Cursor
            woken = _worker_sleep(min(delay, max(0, deadline - time.monotonic())), wake, seen)
            delay = 1.0 if woken else min(delay * 2, _WORKER_MAX_DELAY_S)
        unfinished = _recover_lost(time.time_ns(), time.monotonic() + _SEND_TIMEOUT_S)
    # A parent can stop, or a turn can lose its stop, near the end of this worker's
    # lifetime, and a long turn can need more than one worker to send. Give it a fresh
    # worker, without restarting the clock for ordinary failures.
    recent = time.time_ns() - _SUBAGENT_WAIT_NS
    if (
        unfinished
        or more
        or any(
            max(rec["stop_ns"], rec.get("subagent_wait", {}).get("until", 0)) >= recent
            for rec in _pending_for(dest)
        )
    ):
        _start_recovery(cfg)


_WARM_RETRY_S = 600  # a warm-up still running (or killed) is not started again sooner


def _warm_uv() -> None:
    """Build the stop hook's uv environment in the background.

    On first run uv downloads traceroot before the stop hook's script starts. If
    that ran inside stop it could pass Cursor's 30s limit before the turn is saved.
    The done marker is named after the hook script, so a plugin update that
    changes its dependencies warms again, and it is written only when uv
    succeeds, so a warm-up that failed (offline) is retried later.
    """
    hook = os.path.join(os.path.dirname(os.path.dirname(__file__)), "hooks", "traceroot_hook.py")
    try:
        with open(hook, "rb") as fh:
            tag = hashlib.sha256(fh.read()).hexdigest()[:12]
        done = _state.STATE_ROOT / f".uv-warmed-{tag}"
        started = _state.STATE_ROOT / f".uv-warming-{tag}"
        if done.exists() or (
            started.exists() and time.time() - started.stat().st_mtime < _WARM_RETRY_S
        ):
            return

        _state.ensure_root()
        started.touch()
        uv = _uv_env()
        _spawn_hook(
            f'uv run --quiet --script "$1"{_flags()} && touch "$2"',
            hook,
            str(done),
            **({"env": uv} if uv else {}),
        )
    except Exception as e:
        # The shell runs detached, so a missing uv or a failed download does not raise here.
        # Only errors like a missing sh or an unwritable state folder do. The stop hook
        # installs on its own or falls back to python3.
        debug_log(f"warm: could not start uv: {type(e).__name__}: {e}")


def _split_events(events: list[dict], gid: str | None, stop_ns: int) -> tuple[list, list]:
    """Split events into (this turn's, everyone else's).

    An event with this turn's id is this turn's, even if it came after stop. Any
    other event recorded after stop (the next prompt) is the next turn's.
    """

    early, late = [], []
    for event in events:
        is_late = event_ns(event) > stop_ns and not (gid and event.get("generation_id") == gid)
        (late if is_late else early).append(event)
    prompts = [e for e in early if e.get("event") == "beforeSubmitPrompt"]
    if gid:
        # Events tagged with another turn's id stay put, so a turn whose stop never
        # came cannot leak its tool results into this trace.
        start = next((event_ns(e) for e in prompts if e.get("generation_id") == gid), None)
        end = min(
            (event_ns(e) for e in prompts if start is not None and event_ns(e) > start),
            default=stop_ns + 1,
        )

        def belongs(e):
            if e.get("generation_id"):
                return e["generation_id"] == gid
            return (start <= event_ns(e) < end) if start is not None else not prompts

    else:
        start = max(map(event_ns, prompts), default=0)

        def belongs(e):
            return event_ns(e) >= start

    mine, rest = [], []
    for event in early:
        (mine if belongs(event) else rest).append(event)
    return mine, rest + late


def _prompt_and_answer(events: list[dict]) -> tuple[str | None, str]:
    """The first recorded prompt (None if there is none) and the last recorded answer."""
    prompt = next((e.get("prompt") for e in events if e.get("event") == "beforeSubmitPrompt"), None)
    answer = next(
        (e.get("text") for e in reversed(events) if e.get("event") == "afterAgentResponse"), ""
    )
    return prompt, answer or ""


def _real_head(s: str, max_chars: int) -> tuple[str, bool]:
    """handle_record middle-truncates text past max_chars; only its head is real.

    Returns (real text, whether it was cut).
    """
    cut = len(s) > max_chars
    return (s[: max_chars // 2] if cut else s).strip(), cut


def _prompt_head(s: str) -> str:
    """The part of a prompt to compare: the transcript trims and re-wraps it."""
    return " ".join(s.split())[:_PROMPT_MATCH_CHARS]


def _matches(on_disk: str, recorded: str, cut: bool) -> bool:
    """A recorded text that was cut only has to start the transcript's text."""
    return on_disk.startswith(recorded) if cut else on_disk == recorded


def _find_turn(turns: list[_t.Turn], prompt: tuple, want: tuple, st) -> _t.Turn | None:
    """The newest unsent turn on disk with this prompt (any prompt if none was recorded).

    prompt and want are (text, whether it was cut).
    """
    if not turns:
        return None

    def has_prompt(turn: _t.Turn) -> bool:
        return _matches(_prompt_head(turn.user_text), *prompt)

    last = turns[-1]
    is_new = (
        last.index > st.last_turn_index
        # Fewer user lines than at the last sent turn: Cursor rewrote the
        # transcript (an edited earlier message). A lower index alone is
        # not a rewrite: a turn built from events marks the next index
        # before its line is on disk.
        or len(turns) < st.last_turn_count
        # A different prompt at the last sent index: the user edited and resent it.
        or (
            st.last_prompt is not None
            and prompt[0]
            and last.index == st.last_turn_index
            and not _matches(_prompt_head(last.user_text), st.last_prompt, st.last_prompt_cut)
        )
    )
    if is_new and (not prompt[0] or has_prompt(last)):
        return last
    if not prompt[0]:
        return None
    # The next message can already be on disk, so this turn may not be the last.
    # A repeated prompt ("continue") also matches old turns, so the answer must
    # match too. With no answer recorded, only the first unsent turn counts.
    for turn in reversed(turns[st.last_turn_index + 1 : -1]):
        if has_prompt(turn) and (
            _matches(_last_text(turn), *want) if want[0] else turn.index == st.last_turn_index + 1
        ):
            return turn
    return None


def _last_text(turn: _t.Turn) -> str:
    return turn.steps[-1].text.strip() if turn.steps else ""


def _read_settled(tpath: str, prompt: tuple, want: tuple, st) -> tuple[_t.Turn | None, list]:
    """Read this turn from the transcript, waiting up to _SETTLE_TIMEOUT_S for it.

    Cursor can fire stop before the transcript has this turn's lines. Two waits:

    1. This turn must be on disk: its user line is this turn's prompt (skipped if
       none was recorded) and it comes after the last turn already sent. Until
       then the last turn on disk is the previous one, and sending it would trace
       the wrong prompt under this turn's key. The index check catches a repeated
       prompt such as "continue". See _find_turn.
    2. The turn must be finished: a turn_ended marker follows the user line, or
       the last assistant text equals the afterAgentResponse text (want). A
       Cursor build that writes no markers and sent no response text gives
       nothing to wait for.

    Returns (turn, turns): turns is every turn of the last read, for _mark_sent.
    The turn is None if this turn never shows up, so the caller builds it from
    hook events instead.
    """
    deadline = time.monotonic() + _SETTLE_TIMEOUT_S
    while True:
        records = _t.read_records(tpath)
        turns = _t.all_turns(records)
        turn = _find_turn(turns, prompt, want, st)
        if turn and (
            turn.ended
            or (_matches(_last_text(turn), *want) if want[0] else not _t.has_turn_markers(records))
        ):
            return turn, turns
        if time.monotonic() >= deadline:
            debug_log(
                f"stop: turn still unfinished after {_SETTLE_TIMEOUT_S:g}s, sending what is on disk"
                if turn
                else "stop: transcript has no line for this turn's prompt after "
                f"{_SETTLE_TIMEOUT_S:g}s, building the turn from hook events"
            )
            return turn, turns
        time.sleep(_SETTLE_POLL_S)


def _turn_from_events(events: list[dict]) -> _t.Turn | None:
    """Transcripts disabled: build a one-step turn from hook events alone."""
    prompt, text = _prompt_and_answer(events)
    tools = [
        {"name": e.get("tool_name") or "tool", "input": e.get("tool_input")}
        for e in sorted(events, key=event_ns)
        if e.get("event") in TOOL_EVENTS
    ]
    if (
        prompt is None
        and not tools
        and not text
        and not any(e.get("event") == "afterAgentThought" for e in events)
    ):
        return None
    return _t.Turn(index=-1, user_text=prompt or "", steps=[_t.Step(text, tools)], ended=True)


def _mark_sent(st, settled: _t.Turn | None, turns: list[_t.Turn], prompt: tuple) -> None:
    """Move the sent-turn marker. turns is what the transcript holds.

    With no settled turn, this turn was built from hook events. If the last turn
    on disk was already sent, the transcript lags and this turn should land at the
    next index, so mark that one and keep this prompt to tell that line from a new
    turn later. Otherwise this turn's line is on disk under a prompt that did not
    match, so mark the last line.
    """
    line = settled or (turns[-1] if len(turns) > st.last_turn_index + 1 else None)
    if line:
        # Set, not raised: after a rewrite the index can go down.
        st.last_turn_index = line.index
        st.last_prompt, st.last_prompt_cut = _prompt_head(line.user_text), False
    elif turns:
        st.last_turn_index = len(turns)
        st.last_prompt, st.last_prompt_cut = prompt[0] or None, prompt[1]
    st.last_turn_count = len(turns)


class _OutOfTimeError(Exception):
    """The turn is too big for the time left. The next hook or worker goes on with it."""


def _send(cfg, rec: dict, start_until: float, live: bool = False, running: bool = False) -> bool:
    """Send what the server does not have yet of a turn. Call with the send lock held.

    Each accepted request is written down, so a turn too big for one hook or worker
    goes on where the last one stopped. No request but the first starts after start_until.
    live: some of the turn is still going on, so its root stays back.
    """
    from . import send as _send_mod  # imports opentelemetry; stop hook only
    from . import spans as _s

    cid, key = rec["conversation_id"], rec["key"]
    dest = _dest(cfg)
    spans = _send_mod.collect_spans(
        f"{cid}:{key}",
        tuple(rec["git"]),
        rec.get("labels") or {},  # like usage, absent in turns stored by older versions
        lambda tracer, ids: _s.build_turn_spans(
            tracer,
            ids,
            _t.turn_from_dict(rec["turn"]),
            rec["events"],
            session_id=cid,
            model=rec["model"],
            status=rec["status"],
            stop_ns=rec["stop_ns"],
            max_chars=cfg.max_chars,
            usage=rec.get("usage"),
            live=live,
            running=running,
            exact=rec.get("exact_zeros", False),
            cost=rec.get("cost_total"),
        ),
        _state.load_sent(cid, key, dest),
    )
    batches = list(_send_mod.split_requests(spans))
    for i, batch in enumerate(batches):
        if i and time.monotonic() > start_until:
            raise _OutOfTimeError
        if running and _state.has_pending(cid, key):
            return False  # its stop came and waits for the send lock
        if not _export(cfg, batch):
            kept = "will try again" if live else "kept pending"
            debug_log(f"stop: send failed for turn {key}, {kept}, conversation={cid}")
            return False
        if live or i < len(batches) - 1 or rec.get("lost"):
            _state.add_sent(cid, key, dest, [_send_mod.sent_entry(s) for s in batch])
    if live:
        if spans:
            debug_log(f"live: sent {len(spans)} spans of turn {key}, conversation={cid}")
        return True
    if rec.get("lost"):
        # The turn can go on after its lost send. Keep its key free and its sent list,
        # so the new steps add to the same trace instead of being dropped.
        with _state.conversation_lock(cid):
            _state.drop_pending(cid, key)
        debug_log(f"stop: sent lost turn {key} so far, {len(spans)} spans, conversation={cid}")
        return True
    with _state.conversation_lock(cid):
        st = _state.load_state(cid)
        if key not in st.emitted_keys:
            st.emitted_keys = (st.emitted_keys + [key])[-500:]
            _state.save_state(cid, st)
        _state.drop_pending(cid, key)
        _state.drop_sent(cid, key, dest)
    debug_log(f"stop: sent turn {key} with {len(spans)} spans, conversation={cid}")
    return True


def _finish_subagents(cfg, rec: dict, start_until: float, pace: _Pace | None) -> bool:
    """Refresh a deferred trace before its root goes out and freeze it for retries.

    Until then the worker sends what its background subagents have finished.
    """
    if app.current.name != "cursor":
        if not rec.get("subagent_wait"):
            return True
        from . import grok  # the CLI decides the token split once all subagents are over

        return grok.finish_subagents(cfg, rec, start_until, pace)
    wait = rec.get("subagent_wait")
    if not wait:
        return True
    cid = rec["conversation_id"]
    scan, live = ("wait", cid, rec["key"]), ("live", cid, rec["key"])
    if pace and not pace.due(scan):
        return False
    began = time.monotonic()
    now = time.time_ns()
    turn = _t.turn_from_dict(rec["turn"])
    with _state.conversation_lock(cid):
        late = [
            e
            for e in _state.read_events(cid)
            if e.get("event") == "subagentStop"
            and rec["stop_ns"] < event_ns(e)
            and e.get("generation_id") in (None, wait["generation_id"])
        ]
    used, waiting = _attach_settled_subagents(turn, rec["events"] + late, wait["path"], now)
    if waiting:
        until = max(wait["until"], last_background_sign(turn) + _BACKGROUND_QUIET_NS)
        if now < until:
            # The file can be big, so not for every sign of life.
            if until - wait["until"] > _SUBAGENT_WAIT_NS:
                wait["until"] = until
                with _state.conversation_lock(cid):
                    _state.replace_pending(cid, rec["key"], rec)
            if pace and pace.due(live) and now - rec["stop_ns"] >= _LIVE_AFTER_NS:
                began_live = time.monotonic()
                try:
                    _send(cfg, {**rec, "turn": asdict(turn)}, start_until, live=True)
                except _OutOfTimeError:
                    pass
                pace.done(live, began_live, _LIVE_EVERY_S)
            if pace:
                pace.done(scan, began)
            return False
    rec["turn"] = asdict(turn)
    del rec["subagent_wait"]
    with _state.conversation_lock(cid):
        _state.replace_pending(cid, rec["key"], rec)
    forget_events(used)
    return True


def _pending_for(dest: str):
    return (rec for rec in _state.list_pending() if rec.get("dest") == dest)


def _send_pending(cfg, first: dict | None, deadline: float, pace: _Pace | None = None) -> bool:
    """Send this turn, then up to _RETRY_PER_STOP older ones. Stop at the first failure.

    Only turns stored under this API key and host are retried. A failed turn moves
    to the back of the line, so one the server always rejects cannot block the rest.
    Older turns start only while a full send still fits before the deadline.
    Returns True if only time ran out.
    """
    dest = _dest(cfg)
    start_until = deadline - (_SEND_TIMEOUT_S + 1)
    first_key = first and (first["conversation_id"], first["key"])
    older = [r for r in _pending_for(dest) if (r["conversation_id"], r["key"]) != first_key]
    retries = 0
    for rec in ([first] if first else []) + older:
        is_retry = rec is not first
        if retries >= _RETRY_PER_STOP:
            return False
        if is_retry and not load_config(rec.get("workspace_roots")).enabled:
            continue  # switched off since
        if is_retry and time.monotonic() > start_until:
            debug_log("stop: out of time, older unsent turns wait for the next stop")
            return True
        ok = False
        try:
            cid, key = rec["conversation_id"], rec["key"]
            # The worker can be in the middle of sending this turn's last finished steps.
            with _state.send_lock(cid, 0 if is_retry else _SEND_TIMEOUT_S + 1) as acquired:
                if not acquired:
                    continue
                with _state.conversation_lock(cid):
                    if key in _state.load_state(cid).emitted_keys:
                        continue
                    rec = _state.load_pending(cid, key)
                if not rec or rec.get("dest") != dest:
                    continue
                if not _finish_subagents(cfg, rec, start_until, pace):
                    continue
                retries += is_retry
                try:
                    ok = _send(cfg, rec, start_until)
                finally:
                    if not ok:
                        with _state.conversation_lock(cid):
                            _state.requeue_pending(cid, key, time.time_ns())
        except _OutOfTimeError:
            debug_log(f"stop: out of time, the rest of turn {rec['key']} goes out later")
            return True
        except ImportError as e:
            debug_log(f"stop: cannot send, {e.name} is not installed; install uv (see README)")
        except Exception as e:
            debug_log(f"stop: could not build turn {rec.get('key')}: {type(e).__name__}: {e}")
        if not ok:
            return False  # likely offline; the next stop tries again
    return False


def _line_key(turn: _t.Turn) -> str:
    text = turn.user_text.encode(errors="surrogatepass")
    return f"turn-{turn.index}-{hashlib.sha256(text).hexdigest()[:8]}"


def _turn_key(gid, turn: _t.Turn, start_ns: int) -> str:
    if gid:
        return gid
    return f"events-{start_ns}" if turn.index < 0 else _line_key(turn)


def _turn_record(cfg, cid, key, turn, events, payload, stop_ns, git) -> dict:
    # Attributes for every span, so a trace is labelled before its root arrives.
    version = payload.get("cursor_version")
    labels = {
        "traceroot.trace.user_id": cfg.user_id,
        "traceroot.environment": cfg.environment,
        f"{app.current.tag}.version": version
        if app.current.version and isinstance(version, str)
        else "",
    }
    return {
        "conversation_id": cid,
        "key": key,
        "turn": asdict(turn),
        "events": events,
        "model": payload.get("model_id") or payload.get("model") or "",
        "status": payload.get("status") or "",
        "stop_ns": stop_ns,
        "git": list(git),
        "labels": {k: v for k, v in labels.items() if v},
        "workspace_roots": payload.get("workspace_roots"),
        "dest": _dest(cfg),
    }


def _queue_turn(
    cfg, cid, st, key, turn, settled, events, payload, stop_ns, git, subagent_wait=None
) -> dict | None:
    """Store the trace before consuming its events or attempting a send.

    Returns None if the turn was already sent or is pending. Otherwise it also
    remembers the transcript turn it used, so no other turn gets its steps.
    Call with the conversation lock held. The caller saves st before it drops
    the events.
    """
    if key in st.emitted_keys or _state.has_pending(cid, key):
        return None
    rec = _turn_record(cfg, cid, key, turn, events, payload, stop_ns, git)
    if subagent_wait:
        rec["subagent_wait"] = subagent_wait
    for field in TOKEN_ATTRS:
        if field in payload:
            rec.setdefault("usage", {})[field] = payload[field]
    for old in _state.save_pending(cid, key, rec):
        debug_log(f"stop: dropped turn {old}, over {_state.PENDING_MAX} unsent")
    if settled:
        st.claimed_turns = (st.claimed_turns + [_line_key(settled)])[-500:]
    return rec


def _attach_settled_subagents(turn, events, path, stop_ns, *, recovering=False):
    if turn:
        try:
            return attach_subagents(turn, events, path, stop_ns)
        except Exception as e:
            error = type(e).__name__
            debug_log(
                f"stop: recovering without subagents: {error}"
                if recovering
                else f"stop: sending without subagents: {error}: {e}"
            )
    return {}, False


def _signs_of_work(events: list[dict], starts: list[dict]) -> list[tuple[int, int]]:
    """(prompt time, event time) of every event that shows its turn was running.

    A prompt alone is no proof: it can wait in line while the turn before it works.
    """
    by_gid = {e["generation_id"]: event_ns(e) for e in starts if e.get("generation_id")}
    out = []
    for e in events:
        if e.get("event") in ("beforeSubmitPrompt", "subagentStop"):
            continue
        at, gid = event_ns(e), e.get("generation_id")
        begun = max((event_ns(s) for s in starts if event_ns(s) <= at), default=0)
        out.append((by_gid.get(gid, 0) if gid else begun, at))
    return out


def _send_live(cfg, cid, turn, events, start: dict, path: Path, now_ns: int, until: float) -> None:
    """Send the finished steps of a turn that still runs.

    Its events stay: stop builds the whole turn again and sends what is missing or changed.
    """
    key = start["generation_id"]
    attach_subagents(turn, events, str(path), now_ns)
    git = _resolve_git(start, _state.ConversationState())
    rec = _turn_record(cfg, cid, key, turn, events, start, now_ns, git)
    with _state.send_lock(cid) as acquired:
        if not acquired:
            return
        with _state.conversation_lock(cid):
            if start not in _state.read_events(cid):
                return  # its stop came meanwhile
        _send(cfg, rec, until, live=True, running=True)


def _recover_chat(cid: str, now_ns: int, deadline: float, pace: _Pace | None = None) -> bool:
    """Queue this chat's lost turns. True if one was queued or is still in its quiet minute.

    With a pace (the worker), a long turn that still runs is sent as far as it got.
    """
    unfinished = False
    with _state.conversation_lock(cid):
        events = sorted(_state.drop_stale(_state.read_events(cid)), key=event_ns)
        st = _state.load_state(cid)
    starts = [e for e in events if e.get("event") == "beforeSubmitPrompt"]
    work = _signs_of_work(events, starts)
    for start, following in zip(starts, starts[1:] + [None]):
        if time.monotonic() >= deadline:
            return unfinished
        # The worker and a stop look at every chat, so this one can be another folder's.
        cfg = load_config(start.get("workspace_roots"))
        if not cfg.enabled or not cfg.api_key:
            continue
        start_ns = event_ns(start)
        # A stop can already have taken the newer turn's events.
        taken_ns = st.newest_start_ns if st.newest_start_ns > start_ns else None
        next_ns = event_ns(following) if following else taken_ns or now_ns
        gid = start.get("generation_id")
        mine = [
            e
            for e in events
            if (gid and e.get("generation_id") == gid)
            or (not e.get("generation_id") and start_ns <= event_ns(e) < next_ns)
        ]
        if any(
            is_subagent(e) or e.get("parent_agent_id")
            for e in mine
            if e.get("event") != "subagentStop"
        ):
            continue
        path = next((Path(e["transcript_path"]) for e in mine if e.get("transcript_path")), None)
        if path is None:
            projects = _state.STATE_ROOT.parent.parent / "projects"
            path = next(projects.glob(f"*/agent-transcripts/{cid}/{cid}.jsonl"), None)

        newer = [at for begun, at in work if begun > start_ns]
        if taken_ns:
            newer.append(taken_ns)
        superseded = bool(newer)
        modified = 0
        settled = None
        ended = False
        if path:
            try:
                modified = path.stat().st_mtime_ns
                turns = _t.all_turns(_t.read_records(path))
                if path.stat().st_mtime_ns != modified:
                    continue
            except OSError:
                turns = []
            head, cut = _real_head(start.get("prompt") or "", cfg.max_chars)
            matches = [
                t
                for t in turns
                if (superseded or t.index > st.last_turn_index)
                and _line_key(t) not in st.claimed_turns
                and _matches(_prompt_head(t.user_text), _prompt_head(head), cut)
            ]
            if modified >= start_ns and matches:
                # The same prompt sent twice: no telling which is which. A resend can also
                # replace the first one's line, so one match is not proof either.
                resent = sum(s.get("prompt") == start.get("prompt") for s in starts) > 1
                settled = matches[0] if len(matches) == 1 and not resent else None
                ended = all(t.ended for t in matches)

        # Even a turn that is over gets a quiet minute: its stop can still be on the
        # way, and only stop brings token counts. A newer turn keeps writing to the
        # transcript, so the file's age says nothing once there is one.
        last_sign = max(min(newer) if superseded else modified, *map(event_ns, mine))
        if not (superseded or ended):
            live = ("live", cid, gid)
            # Without an id from Cursor, stop can file the turn under another key.
            if pace and gid and settled and now_ns - start_ns >= _LIVE_AFTER_NS and pace.due(live):
                began = time.monotonic()
                try:
                    _send_live(cfg, cid, settled, mine, start, path, now_ns, deadline)
                except _OutOfTimeError:
                    pass
                except Exception as e:
                    debug_log(f"live: could not send turn {gid}: {type(e).__name__}: {e}")
                pace.done(live, began, _LIVE_EVERY_S)
            continue
        if now_ns - last_sign < _LOST_QUIET_NS:
            unfinished = True
            continue
        turn = settled or _turn_from_events(mine)
        if turn is None:
            continue
        key = _turn_key(gid, turn, start_ns)
        # Once a newer turn has written to the transcript, its age is not this turn's end.
        own_file = not superseded and modified < next_ns
        stop_ns = max(modified if own_file else 0, *map(event_ns, mine))
        git = _resolve_git(start, _state.ConversationState())
        used, waiting = _attach_settled_subagents(settled, mine, str(path), now_ns, recovering=True)
        with _state.conversation_lock(cid):
            st = _state.load_state(cid)
            current = _state.read_events(cid)
            if not superseded and path.stat().st_mtime_ns != modified:
                continue  # transcript changed during preparation
            if start not in current:
                continue  # another stop already took this turn
            if settled and _line_key(settled) in st.claimed_turns:
                continue  # another turn took this transcript turn during preparation
            metadata = {**start, "status": turn.status}
            wait = _subagent_wait(path, gid, now_ns) if waiting else None
            if _queue_turn(cfg, cid, st, key, turn, settled, mine, metadata, stop_ns, git, wait):
                unfinished = True
                if settled and settled.index > st.last_turn_index:
                    _mark_sent(st, settled, turns, ("", False))
            st.newest_start_ns = max(st.newest_start_ns, start_ns)
            _state.save_state(cid, st)
            _state.write_events(cid, _state.without(current, mine))
        if not waiting:
            forget_events(used)
    return unfinished


def _recover_lost(now_ns: int, deadline: float, pace: _Pace | None = None) -> bool:
    if app.current.name != "cursor":
        from . import grok  # the CLI recovers from its notes, not from Cursor events

        return grok.collect(now_ns, deadline, pace)
    unfinished = False
    for chat in _state.event_conversations():
        if time.monotonic() >= deadline:
            break
        if pace and not pace.due(("chat", chat)):
            continue
        began = time.monotonic()
        try:
            unfinished |= _recover_chat(chat, now_ns, deadline, pace)
        except Exception as e:
            debug_log(f"stop: recovery failed for conversation={chat}: {type(e).__name__}")
        if pace:
            pace.done(("chat", chat), began)
    return unfinished


def _subagent_wait(path, gid, now_ns):
    return {"path": str(path), "generation_id": gid, "until": now_ns + _SUBAGENT_WAIT_NS}


def handle_stop(payload: dict) -> None:
    deadline = time.monotonic() + _STOP_BUDGET_S
    cfg = load_config(payload.get("workspace_roots"))
    cid = payload.get("conversation_id")
    if not cid or not cfg.api_key or not cfg.enabled:
        return
    if is_subagent(payload):
        return  # its events wait for the parent's stop, which sends them in one trace
    gid = payload.get("generation_id")
    tpath = payload.get("transcript_path")
    stop_ns = time.time_ns()
    rec = None

    with _state.conversation_lock(cid):
        before = _state.load_state(cid)
        mine, _ = _split_events(_state.drop_stale(_state.read_events(cid)), gid, stop_ns)
    prompt, want = (_real_head(s or "", cfg.max_chars) for s in _prompt_and_answer(mine))
    prompt = (_prompt_head(prompt[0]), prompt[1])
    # Slow work stays outside the lock: the next prompt's beforeSubmitPrompt blocks
    # Cursor and waits on it with a 5s timeout. Polling the transcript, importing
    # traceroot for git and parsing a long transcript can each take seconds.
    settled, on_disk = _read_settled(tpath, prompt, want, before) if tpath else (None, [])
    used, waiting = _attach_settled_subagents(settled, mine, tpath, stop_ns)
    git = _resolve_git(payload, before)

    with _state.conversation_lock(cid):
        st = _state.load_state(cid)
        mine, rest = _split_events(_state.drop_stale(_state.read_events(cid)), gid, stop_ns)
        turn = settled or _turn_from_events(mine)
        if turn is not None:
            key = _turn_key(gid, turn, min(map(event_ns, mine), default=stop_ns))
            wait = _subagent_wait(tpath, gid, stop_ns) if waiting else None
            rec = _queue_turn(cfg, cid, st, key, turn, settled, mine, payload, stop_ns, git, wait)
            if rec:
                st.git_repo, st.git_ref = before.git_repo, before.git_ref
                if tpath:
                    _mark_sent(st, settled, on_disk, prompt)
        starts = [event_ns(e) for e in mine if e.get("event") == "beforeSubmitPrompt"]
        st.newest_start_ns = max(st.newest_start_ns, *starts, 0)
        _state.save_state(cid, st)
        _state.write_events(cid, rest)

    if rec and not waiting:
        forget_events(used)
    _recover_lost(stop_ns, deadline - (_SEND_TIMEOUT_S + 1))
    _send_pending(cfg, rec, deadline)
    _state.drop_stale_everywhere()
    # An older turn left behind may need its quiet minute before a worker can take it.
    left = any(e.get("event") == "beforeSubmitPrompt" for e in _state.read_events(cid))
    if left or any(_pending_for(_dest(cfg))):
        _start_recovery(cfg)
