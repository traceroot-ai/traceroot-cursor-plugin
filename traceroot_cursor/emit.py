"""Hook dispatch.

Recording hooks (fast, no traceroot import):
  beforeSubmitPrompt, postToolUse, postToolUseFailure, afterAgentResponse
  -> append one event to the conversation's events.jsonl

stop hook:
  -> wait briefly for the transcript to finish the turn
  -> join transcript structure with this turn's events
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
import threading
import time
from dataclasses import asdict

from . import state as _state
from . import transcript as _t
from .config import load_config
from .debug import debug_log
from .text import TOOL_EVENTS, canonical_input, input_hash, middle_truncate

RECORD_EVENTS = {"beforeSubmitPrompt", "postToolUse", "postToolUseFailure", "afterAgentResponse"}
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


def _resolve_git(payload: dict, st) -> tuple:
    # Read on every stop: the commit moves when the agent or user commits mid-conversation.
    try:
        from traceroot import git_context

        roots = payload.get("workspace_roots") or []
        ctx = git_context.git_context_from_files(roots[0] if roots else ".")
        st.git_repo = ctx.get("git_repo") or st.git_repo
        st.git_ref = ctx.get("git_ref")
    except Exception:
        pass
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
    max_chars = cfg.max_chars
    ev = {"event": payload.get("hook_event_name"), "ts_ns": time.time_ns()}
    for k in _KEEP_FIELDS:
        if k in payload:
            v = payload[k]
            ev[k] = middle_truncate(v, max_chars) if k in ("tool_output", "text", "prompt") else v
    # Write and ApplyPatch inputs hold whole files. Keep a hash to match the
    # transcript's call by, and a cut copy for the span.
    if ev.get("tool_input") is not None and len(canonical_input(ev["tool_input"])) > max_chars:
        ev["tool_input_hash"] = input_hash(ev["tool_input"])
        ev["tool_input"] = middle_truncate(ev["tool_input"], max_chars)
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
        subprocess.Popen(
            [
                "sh",
                "-c",
                'uv run --quiet --script "$1" && touch "$2"',
                "sh",
                hook,
                str(done),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass  # no uv or no sh: the stop hook installs on its own or falls back to python3


def _turn_events(events: list[dict], gid: str | None) -> tuple[list[dict], list[dict]]:
    """Split events into (this turn's, everyone else's)."""
    if not gid:
        # No generation id to match on: this turn starts at the last prompt.
        # Older events belong to a turn whose stop never came; drop them so they
        # cannot merge into this trace.
        starts = [
            int(e.get("ts_ns") or 0) for e in events if e.get("event") == "beforeSubmitPrompt"
        ]
        if not starts:
            return events, []
        return [e for e in events if int(e.get("ts_ns") or 0) >= max(starts)], []
    # Events tagged with another turn's id stay put, so a turn whose stop never
    # came cannot leak its tool results into this trace.
    mine = [e for e in events if e.get("generation_id") in (gid, None)]
    rest = [e for e in events if e.get("generation_id") not in (gid, None)]
    return mine, rest


def _prompt_head(s: str) -> str:
    return " ".join(s.split())[:_PROMPT_MATCH_CHARS]


def _same_prompt(on_disk: str, recorded: str, cut: bool) -> bool:
    """Compare the head of two prompts, ignoring whitespace.

    The transcript trims and re-wraps the prompt, so only the first
    _PROMPT_MATCH_CHARS characters count. A recorded prompt that was cut to its
    head only has to start the transcript's prompt.
    """

    head = _prompt_head
    if cut:
        return head(on_disk).startswith(head(recorded))
    return head(on_disk) == head(recorded)


def _read_settled(
    tpath: str,
    prompt: str,
    want: str,
    after_index: int,
    after_count: int,
    max_chars: int,
    predicted: str | None = None,
) -> _t.Turn | None:
    """Read this turn from the transcript, waiting up to _SETTLE_TIMEOUT_S for it.

    Cursor can fire stop before the transcript has this turn's lines. Two waits:

    1. The last turn must be this one: its user line is this turn's prompt
       (from beforeSubmitPrompt) and it comes after the last turn already sent
       (after_index), unless the transcript got shorter than at that turn
       (after_count), which means Cursor rewrote it. Until then the last turn
       on disk is the previous one, already ended, and sending it would trace
       the wrong prompt under this turn's key. The index check catches a repeated prompt such as "continue".
       If after_index was predicted for a turn built from hook events
       (predicted = its prompt head), a different prompt at that index is a new
       turn: the predicted line never came, e.g. the user edited and resent
       their last message.
    2. The turn must be finished: a turn_ended marker follows the user line, or
       the last assistant text equals the afterAgentResponse text. A Cursor
       build that writes no markers and sent no response text gives nothing
       to wait for.

    Returns None if this turn never shows up, so the caller builds the turn
    from hook events instead. Without a recorded prompt, the prompt check is
    skipped.
    """
    prompt = prompt or ""
    # handle_record middle-truncates a prompt past max_chars; only its head is real.
    cut = len(prompt) > max_chars
    if cut:
        prompt = prompt[: max_chars // 2]
    prompt = prompt.strip()
    want = want or ""
    # Same for the final answer: a cut one only has to start the transcript's text.
    want_cut = len(want) > max_chars
    if want_cut:
        want = want[: max_chars // 2]
    want = want.strip()
    deadline = time.monotonic() + _SETTLE_TIMEOUT_S
    while True:
        records = _t.read_records(tpath)
        turn = _t.last_turn(records)
        # At or below after_index: the transcript lags, unless it has fewer user
        # lines than at the last sent turn, i.e. Cursor rewrote it (an edited
        # earlier message). A lower index alone is not a rewrite: a turn built
        # from events marks the next index before its line is on disk.
        rewritten = _user_lines(records) < after_count
        took_predicted_slot = (
            turn is not None
            and predicted is not None
            and bool(prompt)
            and turn.index == after_index
            and not _same_prompt(turn.user_text, predicted, True)
        )
        is_this_turn = (
            turn is not None
            and (turn.index > after_index or rewritten or took_predicted_slot)
            and (not prompt or _same_prompt(turn.user_text, prompt, cut))
        )
        if is_this_turn:
            if turn.ended:
                return turn
            last_text = turn.steps[-1].text.strip() if turn.steps else ""
            if want and (last_text.startswith(want) if want_cut else last_text == want):
                return turn
            if not want and not _t.has_turn_markers(records):
                return turn
        if time.monotonic() >= deadline:
            if is_this_turn:
                debug_log(
                    f"stop: turn still unfinished after {_SETTLE_TIMEOUT_S:g}s, "
                    "sending what is on disk"
                )
                return turn
            debug_log(
                f"stop: transcript has no line for this turn's prompt after "
                f"{_SETTLE_TIMEOUT_S:g}s, building the turn from hook events"
            )
            return None
        time.sleep(_SETTLE_POLL_S)


def _turn_from_events(events: list[dict]) -> _t.Turn | None:
    """Transcripts disabled: build a one-step turn from hook events alone."""
    prompt = next((e.get("prompt") for e in events if e.get("event") == "beforeSubmitPrompt"), None)
    text = next(
        (e.get("text") for e in reversed(events) if e.get("event") == "afterAgentResponse"), ""
    )
    tools = [
        {"name": e.get("tool_name") or "tool", "input": e.get("tool_input")}
        for e in sorted(events, key=lambda e: int(e.get("ts_ns") or 0))
        if e.get("event") in TOOL_EVENTS
    ]
    if prompt is None and not tools and not text:
        return None
    return _t.Turn(
        index=-1,
        user_text=prompt or "",
        steps=[_t.Step(text=text or "", tool_calls=tools)],
        ended=True,
    )


def _user_lines(records: list[dict]) -> int:
    return sum(1 for r in records if r.get("role") == "user")


def _mark_fallback_turn(st, count: int, prompt: str) -> None:
    """Move the sent-turn marker for a turn built from hook events.

    count is the transcript's user lines. If its last turn was already sent, it
    lags and this turn should land at the next index, so mark that one and keep
    this prompt to tell that line from a new turn later. Otherwise this turn's
    line is on disk under a prompt that did not match, so mark the last line.
    """
    st.predicted_prompt = None
    if not count:
        return
    last = count - 1
    if last <= st.last_turn_index:
        st.last_turn_index = count
        st.predicted_prompt = _prompt_head(prompt) if prompt else None
    else:
        st.last_turn_index = last


def _send(cfg, rec: dict) -> bool:
    from . import send as _send_mod  # imports opentelemetry; stop hook only
    from . import spans as _s

    cid, key = rec["conversation_id"], rec["key"]
    turn_d = rec["turn"]
    turn = _t.Turn(
        index=turn_d["index"],
        user_text=turn_d["user_text"],
        steps=[_t.Step(**step) for step in turn_d["steps"]],
        ended=turn_d["ended"],
    )
    git = tuple(rec["git"])
    spans = _send_mod.collect_spans(
        f"{cid}:{key}",
        git,
        lambda tracer: _s.build_turn_spans(
            tracer,
            turn,
            rec["events"],
            session_id=cid,
            git=git,
            model=rec["model"],
            status=rec["status"],
            stop_ns=rec["stop_ns"],
            max_chars=cfg.max_chars,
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
    queue = [first] if first else []
    queue += [
        r
        for r in _state.list_pending()
        if r.get("dest") == dest
        and (
            not first
            or (r["conversation_id"], r["key"]) != (first["conversation_id"], first["key"])
        )
    ][:_RETRY_PER_STOP]
    for rec in queue:
        if rec is not first and deadline - time.monotonic() < _SEND_TIMEOUT_S + 1:
            debug_log("stop: out of time, older unsent turns wait for the next stop")
            return
        try:
            ok = _send(cfg, rec)
        except ImportError as e:
            debug_log(f"stop: cannot send, {e.name} is not installed; install uv (see README)")
            ok = False
        except Exception as e:
            debug_log(f"stop: could not build turn {rec.get('key')}: {type(e).__name__}: {e}")
            ok = False
        if not ok:
            cid = rec.get("conversation_id") or ""
            with _state.conversation_lock(cid):
                _state.requeue_pending(cid, rec.get("key") or "", time.time_ns())
            return  # likely offline; the next stop tries again


def handle_stop(payload: dict) -> None:
    deadline = time.monotonic() + _STOP_BUDGET_S
    cfg = load_config()
    if not cfg.api_key or not cfg.enabled:
        return
    cid = payload.get("conversation_id")
    if not cid:
        return
    gid = payload.get("generation_id")
    tpath = payload.get("transcript_path")
    stop_ns = time.time_ns()
    rec = None

    def split(events: list[dict]) -> tuple[list[dict], list[dict]]:
        # An event with this turn's id is this turn's, even if it came after stop.
        # Any other event recorded after stop (the next prompt) is the next turn's.
        def is_late(e: dict) -> bool:
            mine = gid and e.get("generation_id") == gid
            return int(e.get("ts_ns") or 0) > stop_ns and not mine

        late = [e for e in events if is_late(e)]
        early = [e for e in events if not is_late(e)]
        mine, rest = _turn_events(early, gid)
        return mine, rest + late

    with _state.conversation_lock(cid):
        before = _state.load_state(cid)
        after_index, after_count = before.last_turn_index, before.last_turn_count
        predicted = before.predicted_prompt
        mine, _ = split(_state.drop_stale(_state.read_events(cid)))
    prompt = (
        next((e.get("prompt") for e in mine if e.get("event") == "beforeSubmitPrompt"), "") or ""
    )
    want = next(
        (e.get("text") for e in reversed(mine) if e.get("event") == "afterAgentResponse"), ""
    )
    # Poll the transcript without the lock: the next prompt's beforeSubmitPrompt
    # blocks Cursor and must not wait on this.
    settled = (
        _read_settled(tpath, prompt, want, after_index, after_count, cfg.max_chars, predicted)
        if tpath
        else None
    )
    # Slow work stays outside the lock: beforeSubmitPrompt waits on it with a 5s timeout.
    # Importing traceroot for git and parsing a long transcript can take seconds.
    git = _resolve_git(payload, before)
    lines_on_disk = _user_lines(_t.read_records(tpath)) if tpath else 0

    with _state.conversation_lock(cid):
        st = _state.load_state(cid)
        mine, rest = split(_state.drop_stale(_state.read_events(cid)))
        turn = settled
        if turn is None:
            turn = _turn_from_events(mine)
        if turn is not None:
            if gid:
                key = gid
            elif turn.index >= 0:
                # The index alone repeats after Cursor rewrites the transcript.
                digest = hashlib.sha256(turn.user_text.encode()).hexdigest()[:8]
                key = f"turn-{turn.index}-{digest}"
            else:
                key = f"events-{min((int(e.get('ts_ns') or 0) for e in mine), default=stop_ns)}"
            if key not in st.emitted_keys and not _state.has_pending(cid, key):
                rec = {
                    "conversation_id": cid,
                    "key": key,
                    "turn": asdict(turn),
                    "events": mine,
                    "model": payload.get("model_id") or payload.get("model") or "",
                    "status": payload.get("status") or "",
                    "stop_ns": stop_ns,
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
                    st.predicted_prompt = None
                elif tpath:
                    # A prompt cut by handle_record keeps only its head as real text.
                    real = prompt[: cfg.max_chars // 2] if len(prompt) > cfg.max_chars else prompt
                    _mark_fallback_turn(st, lines_on_disk, real)
                if tpath:
                    st.last_turn_count = lines_on_disk
                _state.save_state(cid, st)
        _state.write_events(cid, rest)

    _send_pending(cfg, rec, deadline)
