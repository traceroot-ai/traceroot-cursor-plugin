"""Hook dispatch.

Recording hooks (fast, no traceroot import):
  beforeSubmitPrompt, postToolUse, postToolUseFailure, afterAgentResponse,
  subagentStop
  -> append one event to the conversation's events.jsonl

stop hook:
  -> wait briefly for the transcript to finish the turn
  -> join transcript structure with this turn's events
  -> add the steps of every subagent the turn started (subagents.py)
  -> store the turn as pending, then send it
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

from . import state as _state
from . import transcript as _t
from .config import load_config
from .debug import debug_log
from .subagents import attach_subagents, forget_events, is_subagent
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
    "postToolUse",
    "postToolUseFailure",
    "afterAgentResponse",
    "subagentStop",
}
_KEEP_FIELDS = (
    "generation_id",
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
_SUBAGENT_FIELDS = (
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
)
_LONG_FIELDS = {"tool_output", "text", "prompt", "task", "summary"}

_SETTLE_TIMEOUT_S = 2.0
_SETTLE_POLL_S = 0.1
_SEND_TIMEOUT_S = 5.0
_PROMPT_MATCH_CHARS = 200
# Older unsent turns retried per stop, after this turn. The stop hook has 30s.
_RETRY_PER_STOP = 3
# Time one stop may spend from entry; an older turn starts only if a full send
# still fits. Leaves room under Cursor's 30s for uv start-up and process exit.
_STOP_BUDGET_S = 20.0


# ---------------------------------------------------------------------------
# Lazy helpers (monkeypatched by tests; opentelemetry and traceroot are imported lazily)
# ---------------------------------------------------------------------------


def _exporter(cfg):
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

        ctx = git_context.git_context_from_files(roots[0] if roots else ".")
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


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch(payload: dict) -> dict:
    event = payload.get("hook_event_name")
    if event in RECORD_EVENTS:
        handle_record(payload)
    elif event == "stop":
        handle_stop(payload)
    # beforeSubmitPrompt reads {"continue": ...}; every other hook accepts {}.
    return {"continue": True} if event == "beforeSubmitPrompt" else {}


def handle_record(payload: dict) -> None:
    cid = payload.get("conversation_id")
    cfg = load_config()
    if not cid or not cfg.api_key or not cfg.enabled:
        return
    ev = {"event": payload.get("hook_event_name"), "ts_ns": time.time_ns()}
    for k in _KEEP_FIELDS + (_SUBAGENT_FIELDS if ev["event"] == "subagentStop" else ()):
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
        if done.exists():
            return
        if started.exists() and time.time() - started.stat().st_mtime < _WARM_RETRY_S:
            return
        import subprocess

        _state.STATE_ROOT.mkdir(parents=True, exist_ok=True)
        started.touch()
        script = 'uv run --quiet --script "$1" && touch "$2"'
        subprocess.Popen(
            ["sh", "-c", script, "sh", hook, str(done)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass  # no uv or no sh: the stop hook installs on its own or falls back to python3


def _split_events(events: list[dict], gid: str | None, stop_ns: int) -> tuple[list, list]:
    """Split events into (this turn's, everyone else's).

    An event with this turn's id is this turn's, even if it came after stop. Any
    other event recorded after stop (the next prompt) is the next turn's.
    """

    def is_late(e: dict) -> bool:
        return event_ns(e) > stop_ns and not (gid and e.get("generation_id") == gid)

    late = [e for e in events if is_late(e)]
    early = [e for e in events if not is_late(e)]
    if gid:
        # Events tagged with another turn's id stay put, so a turn whose stop never
        # came cannot leak its tool results into this trace.
        mine = [e for e in early if e.get("generation_id") in (gid, None)]
        return mine, [e for e in early if e.get("generation_id") not in (gid, None)] + late
    # No generation id to match on: this turn starts at the last prompt. Older
    # events belong to a turn whose stop never came; drop them so they cannot
    # merge into this trace.
    starts = [event_ns(e) for e in early if e.get("event") == "beforeSubmitPrompt"]
    return [e for e in early if not starts or event_ns(e) >= max(starts)], late


def _prompt_and_answer(events: list[dict]) -> tuple[str | None, str]:
    """The first recorded prompt (None if there is none) and the last recorded answer."""
    prompts = [e.get("prompt") for e in events if e.get("event") == "beforeSubmitPrompt"]
    answers = [e.get("text") for e in events if e.get("event") == "afterAgentResponse"]
    return prompts[0] if prompts else None, (answers[-1] if answers else "") or ""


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


def _find_turn(
    turns: list[_t.Turn],
    prompt: str,
    cut: bool,
    want: str,
    want_cut: bool,
    st: _state.ConversationState,
) -> _t.Turn | None:
    """The newest unsent turn on disk with this prompt (any prompt if none was recorded)."""
    if not turns:
        return None

    def has_prompt(turn: _t.Turn) -> bool:
        return _matches(_prompt_head(turn.user_text), _prompt_head(prompt), cut)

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
            and bool(prompt)
            and last.index == st.last_turn_index
            and not _matches(_prompt_head(last.user_text), st.last_prompt, st.last_prompt_cut)
        )
    )
    if is_new and (not prompt or has_prompt(last)):
        return last
    if not prompt:
        return None
    # The next message can already be on disk, so this turn may not be the last.
    # A repeated prompt ("continue") also matches old turns, so the answer must
    # match too. With no answer recorded, only the first unsent turn counts.
    for turn in reversed(turns[st.last_turn_index + 1 : -1]):
        if has_prompt(turn) and (
            _matches(_last_text(turn), want, want_cut)
            if want
            else turn.index == st.last_turn_index + 1
        ):
            return turn
    return None


def _last_text(turn: _t.Turn) -> str:
    return turn.steps[-1].text.strip() if turn.steps else ""


def _read_settled(
    tpath: str, prompt: str, want: str, st: _state.ConversationState, max_chars: int
) -> _t.Turn | None:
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

    Returns None if this turn never shows up, so the caller builds the turn
    from hook events instead.
    """
    prompt, cut = _real_head(prompt, max_chars)
    want, want_cut = _real_head(want, max_chars)
    deadline = time.monotonic() + _SETTLE_TIMEOUT_S
    while True:
        records = _t.read_records(tpath)
        turn = _find_turn(_t.all_turns(records), prompt, cut, want, want_cut, st)
        if turn and (
            turn.ended
            or (
                _matches(_last_text(turn), want, want_cut)
                if want
                else not _t.has_turn_markers(records)
            )
        ):
            return turn
        if time.monotonic() >= deadline:
            debug_log(
                f"stop: turn still unfinished after {_SETTLE_TIMEOUT_S:g}s, sending what is on disk"
                if turn
                else "stop: transcript has no line for this turn's prompt after "
                f"{_SETTLE_TIMEOUT_S:g}s, building the turn from hook events"
            )
            return turn
        time.sleep(_SETTLE_POLL_S)


def _turn_from_events(events: list[dict]) -> _t.Turn | None:
    """Transcripts disabled: build a one-step turn from hook events alone."""
    prompt, text = _prompt_and_answer(events)
    tools = [
        {"name": e.get("tool_name") or "tool", "input": e.get("tool_input")}
        for e in sorted(events, key=event_ns)
        if e.get("event") in TOOL_EVENTS
    ]
    if prompt is None and not tools and not text:
        return None
    return _t.Turn(index=-1, user_text=prompt or "", steps=[_t.Step(text, tools)], ended=True)


def _mark_fallback_turn(st, turns: list[_t.Turn], prompt: str, cut: bool) -> None:
    """Move the sent-turn marker for a turn built from hook events.

    turns is what the transcript holds. If its last turn was already sent, it
    lags and this turn should land at the next index, so mark that one and keep
    this prompt to tell that line from a new turn later. Otherwise this turn's
    line is on disk under a prompt that did not match, so mark the last line.
    """
    if not turns:
        return
    if len(turns) <= st.last_turn_index + 1:
        st.last_turn_index = len(turns)
        st.last_prompt, st.last_prompt_cut = _prompt_head(prompt) or None, cut
    else:
        st.last_turn_index = turns[-1].index
        st.last_prompt, st.last_prompt_cut = _prompt_head(turns[-1].user_text), False


def _send(cfg, rec: dict) -> bool:
    from . import send as _send_mod  # imports opentelemetry; stop hook only
    from . import spans as _s

    cid, key = rec["conversation_id"], rec["key"]
    spans = _send_mod.collect_spans(
        f"{cid}:{key}",
        tuple(rec["git"]),
        lambda tracer: _s.build_turn_spans(
            tracer,
            _t.turn_from_dict(rec["turn"]),
            rec["events"],
            session_id=cid,
            model=rec["model"],
            status=rec["status"],
            stop_ns=rec["stop_ns"],
            max_chars=cfg.max_chars,
            usage=rec.get("usage"),  # absent in turns stored by older versions
        ),
    )
    if not _export(cfg, spans):
        debug_log(f"stop: send failed for turn {key}, kept pending, conversation={cid}")
        return False
    with _state.conversation_lock(cid):
        st = _state.load_state(cid)
        if key not in st.emitted_keys:
            st.emitted_keys = (st.emitted_keys + [key])[-500:]
            _state.save_state(cid, st)
        _state.drop_pending(cid, key)
    debug_log(f"stop: sent turn {key} with {len(spans)} spans, conversation={cid}")
    return True


def _send_pending(cfg, first: dict | None, deadline: float) -> None:
    """Send this turn, then up to _RETRY_PER_STOP older ones. Stop at the first failure.

    Only turns stored under this API key and host are retried. A failed turn moves
    to the back of the line, so one the server always rejects cannot block the rest.
    Older turns start only while a full send still fits before the deadline.
    """
    dest = _dest(cfg)
    sent_first = (first["conversation_id"], first["key"]) if first else None
    older = [
        r
        for r in _state.list_pending()
        if r.get("dest") == dest and (r["conversation_id"], r["key"]) != sent_first
    ]
    queue = ([first] if first else []) + older[:_RETRY_PER_STOP]
    for rec in queue:
        if rec is not first and deadline - time.monotonic() < _SEND_TIMEOUT_S + 1:
            debug_log("stop: out of time, older unsent turns wait for the next stop")
            return
        ok = False
        try:
            ok = _send(cfg, rec)
        except ImportError as e:
            debug_log(f"stop: cannot send, {e.name} is not installed; install uv (see README)")
        except Exception as e:
            debug_log(f"stop: could not build turn {rec.get('key')}: {type(e).__name__}: {e}")
        if not ok:
            cid = rec.get("conversation_id") or ""
            with _state.conversation_lock(cid):
                _state.requeue_pending(cid, rec.get("key") or "", time.time_ns())
            return  # likely offline; the next stop tries again


def handle_stop(payload: dict) -> None:
    deadline = time.monotonic() + _STOP_BUDGET_S
    cfg = load_config()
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
    prompt, want = _prompt_and_answer(mine)
    prompt = prompt or ""
    # Slow work stays outside the lock: the next prompt's beforeSubmitPrompt blocks
    # Cursor and waits on it with a 5s timeout. Polling the transcript, importing
    # traceroot for git and parsing a long transcript can each take seconds.
    settled = _read_settled(tpath, prompt, want, before, cfg.max_chars) if tpath else None
    used: dict = {}
    if settled:
        try:
            used = attach_subagents(settled, mine, tpath, stop_ns)
        except Exception as e:
            debug_log(f"stop: sending without subagents: {type(e).__name__}: {e}")
    git = _resolve_git(payload, before)
    on_disk = _t.all_turns(_t.read_records(tpath)) if tpath else []

    with _state.conversation_lock(cid):
        st = _state.load_state(cid)
        mine, rest = _split_events(_state.drop_stale(_state.read_events(cid)), gid, stop_ns)
        turn = settled or _turn_from_events(mine)
        if turn is not None:
            if gid:
                key = gid
            elif turn.index >= 0:
                # The index alone repeats after Cursor rewrites the transcript.
                digest = hashlib.sha256(turn.user_text.encode()).hexdigest()[:8]
                key = f"turn-{turn.index}-{digest}"
            else:
                key = f"events-{min(map(event_ns, mine), default=stop_ns)}"
            if key not in st.emitted_keys and not _state.has_pending(cid, key):
                rec = {
                    "conversation_id": cid,
                    "key": key,
                    "turn": asdict(turn),
                    "events": mine,
                    "model": payload.get("model_id") or payload.get("model") or "",
                    "status": payload.get("status") or "",
                    "stop_ns": stop_ns,
                    "usage": {k: payload[k] for k in TOKEN_ATTRS if k in payload},
                    "git": list(git),
                    "dest": _dest(cfg),
                }
                # Stored before the send: if the hook is killed mid-send, the
                # events are already gone from events.jsonl but the turn is not.
                for old in _state.save_pending(cid, key, rec):
                    debug_log(f"stop: dropped turn {old}, over {_state.PENDING_MAX} unsent")
                st.git_repo, st.git_ref = before.git_repo, before.git_ref
                if settled is not None:
                    # Set, not raised: after a rewrite the index can go down.
                    st.last_turn_index = turn.index
                    st.last_prompt, st.last_prompt_cut = _prompt_head(turn.user_text), False
                elif tpath:
                    _mark_fallback_turn(st, on_disk, *_real_head(prompt, cfg.max_chars))
                if tpath:
                    st.last_turn_count = len(on_disk)
                _state.save_state(cid, st)
        _state.write_events(cid, rest)

    if rec:
        forget_events(used)
    _send_pending(cfg, rec, deadline)
    _state.drop_stale_everywhere()
