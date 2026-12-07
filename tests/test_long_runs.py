"""Turns that run for hours or days: sent in pieces while they run, the root last.

Driven through emit.dispatch and the worker's own pass, like in real use.
"""

import json
import os
import random
import time

import pytest
from opentelemetry.sdk.trace.export import SpanExportResult

from traceroot_cursor import config, emit, send, state

CID = "chat"
GID = "gen"
SECOND = 10**9
HOUR = 3600 * SECOND
ROOT = "Cursor Turn"
ENDED = {"type": "turn_ended", "status": "success"}


def user(text):
    return {"role": "user", "message": {"content": text}}


def says(text, *calls):
    blocks = [{"type": "text", "text": text}]
    blocks += [{"type": "tool_use", "name": n, "input": i} for n, i in calls]
    return {"role": "assistant", "message": {"content": blocks}}


def read(n):
    return "Read", {"path": f"file-{n}"}


def task(prompt, **extra):
    return "Task", {"prompt": prompt, **extra}


class Run:
    """One chat that writes its transcripts line by line while its hooks fire."""

    def __init__(self, root, clock, exporter):
        self.home = root / "transcripts" / CID
        self.clock, self.exporter = clock, exporter
        self.pace = emit._Pace()

    def path(self, sub=None):
        return self.home / "subagents" / f"{sub}.jsonl" if sub else self.home / f"{CID}.jsonl"

    def write(self, *lines, sub=None):
        path = self.path(sub)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.writelines(json.dumps(line) + "\n" for line in lines)
        os.utime(path, ns=(self.clock[0], self.clock[0]))

    def hook(self, name, sub=None, **fields):
        base = {"conversation_id": sub or CID, "generation_id": f"{sub}-gen" if sub else GID}
        base["transcript_path"] = str(self.path(sub))
        emit.dispatch({"hook_event_name": name, **base, **fields})

    def begin(self, prompt="Do a lot."):
        self.hook("beforeSubmitPrompt", prompt=prompt, model="m1")
        self.write(user(prompt))

    def tool(self, call, sub=None, took_s=1, output="ok"):
        self.wait(took_s)
        fields = {"tool_name": call[0], "tool_input": call[1], "duration": took_s * 1000}
        self.hook("postToolUse", sub, tool_output=output, **fields)

    def wait(self, seconds):
        self.clock[0] += int(seconds * SECOND)

    def worker(self, pace=None):
        """One pass of the worker. A fresh pace by default, so nothing is put off."""
        cfg, until = config.load_config(), time.monotonic() + 60
        pace = pace or emit._Pace()
        emit._recover_lost(self.clock[0], until, pace)
        return emit._send_pending(cfg, None, until, pace)

    def child_stop(self, sub, prompt, **fields):
        base = {"parent_agent_id": CID, "subagent_id": sub, "task": prompt, "status": "completed"}
        self.hook("subagentStop", **base, **fields)

    def stop(self, **fields):
        self.hook("stop", **{"status": "completed", "model": "m1", **fields})

    def names(self):
        return [s.name for s in self.exporter.accepted]

    def stored(self):
        """What the server keeps: the last one sent per (start time, span id)."""
        return {(s.start_time, s.context.span_id): s for s in self.exporter.accepted}


@pytest.fixture
def run(isolated, exporter, clock):
    return Run(isolated, clock, exporter)


def content(span):
    attrs = {k: v for k, v in span.attributes.items()}
    parent = span.parent and span.parent.span_id
    return span.name, parent, span.start_time, span.end_time, span.status.status_code, attrs


def check_complete(run):
    """The pieces add up to what one request at the end holds, with no span stored twice."""
    pieces = run.stored()
    assert len({span_id for _, span_id in pieces}) == len(pieces)
    assert run.names().count(ROOT) == 1
    assert run.names()[-1] == ROOT
    assert len({s.context.trace_id for s in pieces.values()}) == 1
    parents = {s.parent.span_id for s in pieces.values() if s.parent}
    assert parents <= {span_id for _, span_id in pieces}


def test_running_turn_follows_its_folder(run, isolated):
    """The worker runs outside the folder, so it has to look the settings up."""
    folder = isolated / "repo"
    file = folder / ".cursor" / "traceroot.json"
    file.parent.mkdir(parents=True)
    file.write_text('{"environment": "repo"}')
    prompt = {"prompt": "Do a lot.", "workspace_roots": [str(folder)]}
    run.hook("beforeSubmitPrompt", **prompt)
    run.write(user("Do a lot."), says("one", read(1)))
    run.tool(read(1), took_s=61)
    run.write(says("two", read(2)))
    run.worker()
    assert {s.attributes["traceroot.environment"] for s in run.exporter.accepted} == {"repo"}

    sent = len(run.exporter.attempts)
    file.write_text('{"enabled": false}')
    run.tool(read(2), took_s=61)
    run.write(says("three", read(3)))
    run.worker()
    assert len(run.exporter.attempts) == sent


def test_finished_steps_go_out_while_the_turn_runs(run):
    run.begin()
    run.write(says("one", read(1)))
    run.tool(read(1), output="first output")
    run.write(says("two", read(2)))
    run.wait(60)
    run.worker()

    # Step two still waits for its tool, and the root for the end of the turn.
    assert run.names() == ["Read", "m1"]
    assert run.exporter.accepted[0].attributes["output.value"] == "first output"

    run.worker()
    assert len(run.exporter.attempts) == 1  # nothing new, nothing sent

    run.tool(read(2))
    run.write(says("done"), ENDED)
    run.stop(input_tokens=100, output_tokens=7)
    assert run.names() == ["Read", "m1", "Read", "m1", "m1", ROOT]
    check_complete(run)
    assert list(state.STATE_ROOT.glob("*/sent-*")) == []


def test_short_turn_still_goes_in_one_request(run):
    run.begin()
    run.write(says("one", read(1)))
    run.tool(read(1))
    run.write(says("done"))
    run.wait(50)
    run.worker()
    assert run.exporter.attempts == []
    run.write(ENDED)
    run.stop()
    assert len(run.exporter.attempts) == 1


def test_days_long_turn_keeps_its_first_events(run):
    run.clock[0] -= 10 * 24 * HOUR  # cleanup goes by the real clock
    run.begin()
    run.write(says("one", read(1)))
    run.tool(read(1), output="first output")
    began = run.clock[0]
    run.exporter.answer = SpanExportResult.FAILURE  # offline all the time
    for n in range(2, 12):
        run.wait(20 * 3600)
        run.write(says("more", read(n)))
        run.tool(read(n))
        run.worker()
        run.hook("stop", sub=None, conversation_id="other", generation_id="o", transcript_path=None)
    run.exporter.answer = SpanExportResult.SUCCESS
    run.write(says("done"), ENDED)
    run.stop()

    root = next(s for s in run.exporter.accepted if s.name == ROOT)
    assert root.start_time < began
    outputs = [s.attributes["output.value"] for s in run.exporter.accepted if s.name == "Read"]
    assert outputs == ["first output"] + ["ok"] * 10
    check_complete(run)


@pytest.mark.parametrize("counts", [{}, {"input_tokens": 100, "output_tokens": 7}])
def test_token_counts_are_right_after_stop(run, counts):
    """Before stop the counts are unknown. Without any, the server must be free to estimate."""
    run.begin()
    for n in range(3):
        run.write(says("step", read(n)))
        run.tool(read(n))
    run.wait(60)
    run.worker()
    live = [s for s in run.exporter.accepted if s.name == "m1"]
    assert [s.attributes["llm.token_count.prompt"] for s in live] == [0, 0]

    run.write(says("done"), ENDED)
    run.stop(**counts)
    stored = [s for s in run.stored().values() if s.name == "m1"]
    got = [s.attributes.get("llm.token_count.prompt") for s in stored]
    assert sorted(got, key=str) == ([0, 0, 0, 100] if counts else [None] * 4)
    check_complete(run)


def test_tool_whose_event_never_comes_does_not_hold_the_rest(run):
    run.begin()
    run.write(says("one", read(1)))  # its hook was killed
    for n in (2, 3):
        run.write(says("more", read(n)))
        run.tool(read(n))
    run.worker()
    assert run.names() == []
    run.wait(60)
    run.worker()
    assert run.names() == ["Read", "m1", "Read", "m1", "Read"]
    run.write(says("done"), ENDED)
    run.stop()
    check_complete(run)


def test_big_turn_is_split_and_goes_on_after_a_failure(run, monkeypatch):
    monkeypatch.setattr(send, "MAX_REQUEST_SPANS", 4)
    run.begin()
    for n in range(6):
        run.write(says("step", read(n)))
        run.tool(read(n))
    run.write(says("done"), ENDED)
    real = run.exporter.export

    def second_fails(spans):
        run.exporter.answer = SpanExportResult(len(run.exporter.attempts) == 1)
        return real(spans)

    run.exporter.export = second_fails
    run.stop()
    assert [len(b) for b in run.exporter.attempts] == [4, 4]
    assert [r["key"] for r in state.list_pending()] == [GID]

    run.worker()
    assert [len(b) for b in run.exporter.attempts] == [4, 4, 4, 4, 2]
    assert len(run.names()) == len(run.stored()) == 14  # no span twice
    assert state.list_pending() == []
    check_complete(run)


def test_request_size_is_limited(run, monkeypatch):
    monkeypatch.setattr(send, "MAX_REQUEST_BYTES", 50_000)
    run.begin()
    for n in range(10):
        run.write(says("step", read(n)))
        run.tool(read(n), output="x" * 15_000)
    run.write(says("done"), ENDED)
    run.stop()
    for batch in run.exporter.attempts:
        assert sum(map(send._size, batch)) <= 50_000
    assert len(run.exporter.attempts) > 5
    check_complete(run)


def test_out_of_time_turn_gets_another_worker(run, monkeypatch, worker_clock):
    """A turn too big for one worker is not left for the next hook."""
    monkeypatch.setattr(send, "MAX_REQUEST_SPANS", 1)
    run.begin()
    for n in range(20):
        run.write(says("step", read(n)))
        run.tool(read(n))
    run.write(says("done"), ENDED)
    run.exporter.answer = SpanExportResult.FAILURE
    run.stop()
    run.wait(3600)
    run.exporter.answer = SpanExportResult.SUCCESS
    real = run.exporter.export

    def slow(spans):
        emit.time.sleep(4)
        return real(spans)

    run.exporter.export = slow
    starts = []
    monkeypatch.setattr(emit, "_start_recovery", starts.append)
    emit.run_recovery()
    assert (len(starts), ROOT in run.names()) == (1, False)
    emit.run_recovery()
    assert len(starts) == 1
    check_complete(run)


def test_switch_to_another_project_starts_over(run, monkeypatch):
    run.begin()
    for n in range(2):
        run.write(says("step", read(n)))
        run.tool(read(n))
    run.wait(60)
    run.worker()
    assert run.names()
    run.exporter.accepted.clear()
    monkeypatch.setenv("TRACEROOT_API_KEY", "other-key")
    run.write(says("done"), ENDED)
    run.stop()
    assert sorted(run.names()) == sorted([ROOT, "m1", "m1", "m1", "Read", "Read"])


def test_half_written_sent_line_only_costs_a_resend(run):
    entries = [{"id": f"{n:016x}", "start": n, "hash": "h"} for n in range(3)]
    state.add_sent(CID, GID, "d", entries[:2])
    (file,) = state.STATE_ROOT.glob("*/sent-*")
    file.write_text(file.read_text()[:-5])
    state.add_sent(CID, GID, "d", entries[2:])
    assert state.load_sent(CID, GID, "d") == {e["id"]: e for e in (entries[0], entries[2])}


def test_stop_waits_for_the_worker_to_let_go(run, monkeypatch):
    """The worker is in the middle of a request when the turn stops."""
    run.begin()
    run.write(says("done"), ENDED)
    tries = []

    def worker_finishes(_):
        tries.append(1)
        if len(tries) == 3:
            held.__exit__(None, None, None)

    held = state.send_lock(CID)
    assert held.__enter__()
    monkeypatch.setattr(state.time, "sleep", worker_finishes)
    run.stop()
    assert run.names().count(ROOT) == 1


def test_worker_stops_sending_once_the_turn_is_queued(run, monkeypatch):
    monkeypatch.setattr(send, "MAX_REQUEST_SPANS", 2)
    run.begin()
    for n in range(6):
        run.write(says("step", read(n)))
        run.tool(read(n))
    run.wait(60)
    real = run.exporter.export

    def stop_comes(spans):
        rec = {"conversation_id": CID, "key": GID, "stop_ns": run.clock[0], "dest": "x"}
        state.save_pending(CID, GID, rec)
        return real(spans)

    run.exporter.export = stop_comes
    run.worker()
    assert len(run.exporter.attempts) == 1


# ---------------------------------------------------------------------------
# Subagents
# ---------------------------------------------------------------------------


def test_running_subagent_steps_go_out_while_parent_waits(run):
    """The parent has one Task that runs for hours and records nothing itself."""
    run.begin()
    run.write(says("delegate", task("look")))
    run.write(user("look"), sub="s1")
    for n in range(4):
        run.write(says("step", read(n)), sub="s1")
        run.tool(read(n), sub="s1")
    run.wait(60)
    run.worker()
    # When the subagent began is not known yet, so its first LLM step waits.
    assert run.names() == ["Read", "Read", "m1", "Read", "m1", "Read"]

    run.write(says("found"), ENDED, sub="s1")
    run.child_stop("s1", "look", input_tokens=50, output_tokens=5)
    run.tool(task("look"), took_s=66, output="found")
    run.write(says("done"), ENDED)
    run.stop(input_tokens=100, output_tokens=7)
    check_complete(run)
    prompts = [s.attributes.get("llm.token_count.prompt", 0) for s in run.stored().values()]
    assert sum(prompts) == 150


def test_finished_subagent_events_outlive_a_silent_parent(run):
    """A finished subagent's results wait for a parent that runs for more than a week."""
    run.begin()
    run.write(says("delegate", task("look"), task("build")))
    run.write(user("look"), says("step", read(1)), sub="s1")
    run.tool(read(1), sub="s1", output="early result")
    run.write(says("found"), ENDED, sub="s1")
    old = run.clock[0] - 2 * state.EVENT_TTL_NS
    for cid in (CID, "s1"):
        os.utime(state.STATE_ROOT / cid / "events.jsonl", ns=(old, old))
    run.write(user("build"), says("step", read(2)), sub="s2")
    run.tool(read(2), sub="s2")  # the only one still at work

    state.drop_stale_everywhere()
    assert [len(state.read_events(c)) for c in (CID, "s1", "s2")] == [1, 1, 1]

    os.utime(state.STATE_ROOT / "s2" / "events.jsonl", ns=(old, old))
    state.drop_stale_everywhere()
    assert [len(state.read_events(c)) for c in (CID, "s1", "s2")] == [0, 0, 0]


def test_background_subagent_goes_on_for_hours_after_parent_stop(run):
    call = task("look", run_in_background=True)
    run.begin()
    run.write(says("delegate", call))
    run.write(user("look"), sub="s1")
    run.tool(call, output="Started")
    run.write(says("done"), ENDED)
    run.stop()
    for n in range(12):
        run.wait(20 * 60)
        run.write(says("step", read(n)), sub="s1")
        run.tool(read(n), sub="s1")
        run.worker()
    assert ROOT not in run.names()
    assert run.names().count("Read") == 12

    run.write(says("found"), ENDED, sub="s1")
    run.child_stop("s1", "look")
    run.worker()
    check_complete(run)
    (sub,) = [s for s in run.stored().values() if s.name == "Cursor Subagent"]
    assert sub.attributes["output.value"] == "found"


def test_hundreds_of_subagents_all_arrive(run):
    prompts = [f"look {n}" for n in range(300)]
    run.begin()
    run.write(says("delegate", *map(task, prompts)))
    for n, text in enumerate(prompts):
        run.write(user(text), says("step", read(n)), sub=f"s{n}")
        run.tool(read(n), sub=f"s{n}", took_s=0.01)
        run.write(says("found"), ENDED, sub=f"s{n}")
        run.child_stop(f"s{n}", text)
    run.write(says("done"), ENDED)
    run.stop()
    while state.list_pending():
        run.worker()
    assert run.names().count("Cursor Subagent") == 300
    check_complete(run)


# ---------------------------------------------------------------------------
# Whatever happens on the way, the pieces add up to the whole
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_pieces_add_up_to_the_whole(run, seed, monkeypatch):
    """Random turns, lost and late hooks, equal prompts, failed sends and worker passes.

    At the end the server must hold what one request with the whole turn would give it.
    """
    rnd = random.Random(seed)
    monkeypatch.setattr(send, "MAX_REQUEST_SPANS", rnd.choice([1, 3, 1000]))
    real = run.exporter.export

    def flaky(spans):
        run.exporter.answer = SpanExportResult(int(rnd.random() < 0.3))
        return real(spans)

    def maybe_work():
        run.wait(rnd.choice([0, 1, 40, 90]))
        if rnd.random() < 0.6:
            run.worker()

    run.exporter.export = flaky
    run.begin()
    subs = 0
    for _ in range(rnd.randint(2, 8)):
        calls = [read(rnd.randint(0, 2)) for _ in range(rnd.randint(0, 3))]
        new = [(f"s{subs + i}", task(rnd.choice(["look", "look", "build"]))) for i in range(2)]
        new = new[: rnd.randint(0, 2)]
        subs += len(new)
        run.write(says("step", *calls, *(call for _, call in new)))
        maybe_work()
        for call in rnd.sample(calls, len(calls)):
            if rnd.random() < 0.85:
                run.tool(call, output=f"out {rnd.random()}")
            maybe_work()
        for sub, call in new:
            run.write(user(call[1]["prompt"]), sub=sub)
        for sub, call in rnd.sample(new, len(new)):
            for _ in range(rnd.randint(1, 3)):
                one = read(rnd.randint(0, 2))
                run.write(says("sub step", one), sub=sub)
                if rnd.random() < 0.85:
                    run.tool(one, sub=sub)
                maybe_work()
            run.write(says("found"), ENDED, sub=sub)
            if rnd.random() < 0.8:
                run.child_stop(sub, call[1]["prompt"], input_tokens=10, output_tokens=1)
            if rnd.random() < 0.8:
                run.tool(call, took_s=5, output="found")
            maybe_work()
    run.write(says("done"), ENDED)

    # The same turn again for a server that never got a piece. Only the start times that
    # were already sent may differ: the server needs them to find the old span.
    whole = []
    real_collect = send.collect_spans

    def collect(seed, git, labels, build, sent=None):
        whole[:] = real_collect(seed, git, labels, build)
        return real_collect(seed, git, labels, build, sent)

    monkeypatch.setattr(send, "collect_spans", collect)
    run.stop(**rnd.choice([{}, {"input_tokens": 100, "output_tokens": 7}]))
    while state.list_pending():
        run.worker()

    check_complete(run)
    want = {s.context.span_id: content(s) for s in whole}
    got = {s.context.span_id: content(s) for s in run.stored().values()}
    assert got.keys() == want.keys()
    for span_id, (name, parent, _, end, status, attrs) in want.items():
        sent = got[span_id]
        assert (sent[0], sent[1], sent[4], sent[5]) == (name, parent, status, attrs)
        assert sent[3] == max(end, sent[2])
