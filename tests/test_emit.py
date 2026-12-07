import fcntl
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import pytest
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.trace import StatusCode

from traceroot_cursor import config, emit, spans, state
from traceroot_cursor.transcript import all_turns

FIXTURE = Path(__file__).parent / "fixtures" / "two-turn" / "transcript.jsonl"
CID = "c1"
FINAL_TEXT = "It printed hello. The folder has main.py."
REAL_START_RECOVERY = emit._start_recovery
REAL_WARM = emit._warm_uv  # the `isolated` fixture stubs emit._warm_uv; keep the real one
HOOK_SCRIPT = str(Path(emit.__file__).parents[1] / "hooks" / "traceroot_hook.py")


@pytest.fixture(autouse=True)
def _setup(isolated, exporter):
    return None


def hook(name, gid, **fields):
    return {"hook_event_name": name, "conversation_id": CID, "generation_id": gid, **fields}


def prompt(gid, text="Run it and list the folder."):
    return hook("beforeSubmitPrompt", gid, prompt=text)


def tool(gid, name, tool_input, use_id, duration, event="postToolUse", **result):
    fields = {"tool_name": name, "tool_input": tool_input, "tool_use_id": use_id}
    return hook(event, gid, **fields, duration=duration, **result)


def shell(gid, event="postToolUse", output="hello"):
    result = "error_message" if event == "postToolUseFailure" else "tool_output"
    command = {"command": "python main.py"}
    return tool(gid, "Shell", command, "t1", 50, event=event, **{result: output})


def glob(gid):
    return tool(gid, "Glob", {"glob_pattern": "*"}, "t2", 20, tool_output="main.py")


def final(gid, text=FINAL_TEXT):
    return hook("afterAgentResponse", gid, text=text)


def ask(gid, text, answer):
    emit.dispatch(prompt(gid, text))
    emit.dispatch(final(gid, answer))


def later(clock, seconds=61):
    clock[0] += seconds * 10**9


def stop(gid, **extra):
    return hook("stop", gid, **extra)


def record_turn(gid="g2", shell_event="postToolUse"):
    emit.dispatch(prompt(gid))
    emit.dispatch(shell(gid, event=shell_event))
    emit.dispatch(glob(gid))
    emit.dispatch(final(gid))


def kind(s):
    return s.attributes.get(spans.OI["KIND"])


def by_kind(exp, k):
    return [s for s in exp.get_finished_spans() if kind(s) == k]


@pytest.fixture
def sent(exporter, clock):
    """A full recorded turn, then its stop with the two-turn transcript."""
    record_turn()
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))
    return exporter.get_finished_spans()


def test_full_turn_sends_one_agent_two_llm_and_two_tool_spans(sent):
    kinds = [kind(s) for s in sent]
    assert kinds.count("AGENT") == 1
    assert kinds.count("LLM") == 2
    assert kinds.count("TOOL") == 2


def test_full_turn_agent_span_has_prompt_in_and_final_answer_out(exporter, sent):
    agent = by_kind(exporter, "AGENT")[0]
    assert agent.attributes["input.value"] == "Run it and list the folder."
    assert agent.attributes["output.value"] == FINAL_TEXT


def test_full_turn_shell_tool_span_has_output_and_call_id(exporter, sent):
    shell_span = next(s for s in by_kind(exporter, "TOOL") if s.name == "Shell")
    assert shell_span.attributes["output.value"] == "hello"
    assert shell_span.attributes["gen_ai.tool.call.id"] == "t1"


def test_full_turn_tool_spans_nest_under_first_llm_span(exporter, sent):
    llms = sorted(by_kind(exporter, "LLM"), key=lambda s: s.start_time)
    for tool in by_kind(exporter, "TOOL"):
        assert tool.parent.span_id == llms[0].context.span_id


def test_full_turn_llm_spans_use_model_name(exporter, sent):
    assert {s.name for s in by_kind(exporter, "LLM")} == {"gpt-5"}


def test_no_span_ends_before_it_starts_and_children_fit_in_root(exporter, sent):
    for s in sent:
        assert s.end_time >= s.start_time
    root = by_kind(exporter, "AGENT")[0]
    for s in sent:
        if s is not root:
            assert s.start_time >= root.start_time
            assert s.end_time <= root.end_time


def test_second_stop_with_same_generation_id_sends_nothing_new(exporter, sent):
    before = len(exporter.get_finished_spans())
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))
    assert len(exporter.get_finished_spans()) == before


def test_stop_recovers_older_generation(exporter, clock):
    emit.dispatch(prompt("g1", "older question"))
    emit.dispatch(shell("g1"))
    record_turn("g2")
    later(clock)
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))
    assert state.read_events(CID) == []
    assert [s.attributes["input.value"] for s in by_kind(exporter, "AGENT")] == [
        "Run it and list the folder.",
        "older question",
    ]


def test_tool_failure_marks_tool_span_error(exporter, clock):
    record_turn("g2", shell_event="postToolUseFailure")
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))
    shell_span = next(s for s in by_kind(exporter, "TOOL") if s.name == "Shell")
    assert shell_span.status.status_code == StatusCode.ERROR


def test_stop_with_error_status_marks_root_span_error(exporter, clock):
    record_turn("g2")
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="error", model="gpt-5"))
    assert by_kind(exporter, "AGENT")[0].status.status_code == StatusCode.ERROR


def test_without_api_key_record_writes_nothing_and_stop_sends_nothing(exporter, clock, monkeypatch):
    monkeypatch.delenv("TRACEROOT_API_KEY")
    record_turn("g2")
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))
    assert not (state.STATE_ROOT / CID / "events.jsonl").exists()
    assert exporter.get_finished_spans() == ()


def test_without_transcript_path_builds_trace_from_events_alone(exporter, clock):
    record_turn("g2")
    emit.dispatch(stop("g2", status="completed", model="gpt-5"))
    assert len(by_kind(exporter, "AGENT")) == 1
    assert len(by_kind(exporter, "LLM")) == 1
    assert len(by_kind(exporter, "TOOL")) == 2


@pytest.mark.parametrize("prefix", [6, 4], ids=["missing-final-answer", "missing-current-prompt"])
def test_stop_waits_for_transcript(exporter, clock, isolated, prefix):
    lines = FIXTURE.read_text().splitlines()
    partial = write_lines(isolated / "partial.jsonl", lines[:prefix])

    def finish():
        with partial.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines[prefix:]) + "\n")

    record_turn("g2")
    timer = threading.Timer(0.1, finish)
    timer.start()
    try:
        emit.dispatch(stop("g2", transcript_path=str(partial), status="completed", model="gpt-5"))
    finally:
        timer.join()
    agent = by_kind(exporter, "AGENT")[0]
    assert agent.attributes["output.value"] == FINAL_TEXT
    # Only the settled transcript has the second assistant step, so this proves the wait.
    assert len(by_kind(exporter, "LLM")) == 2


def test_dispatch_returns_cursor_reply_for_each_event_kind(exporter, clock):
    assert emit.dispatch(prompt("g2")) == {"continue": True}
    assert emit.dispatch(stop("g2")) == {}


def test_events_of_a_turn_without_stop_do_not_leak_into_next_turn(exporter, clock):
    emit.dispatch(shell("g1"))  # turn g1 ran a tool, but its stop never came
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed"))
    outputs = [
        s.attributes.get("output.value")
        for s in exporter.get_finished_spans()
        if s.attributes.get("openinference.span.kind") == "TOOL"
    ]
    assert "hello" not in outputs
    assert [e["generation_id"] for e in state.read_events(CID)] == ["g1"]


def test_without_generation_id_older_turn_does_not_merge_in(exporter, clock):
    emit.dispatch(prompt(None, "old question"))
    emit.dispatch(shell(None))  # this turn's stop never came
    emit.dispatch(prompt(None))
    emit.dispatch(glob(None))
    emit.dispatch(final(None))
    later(clock)
    emit.dispatch(stop(None, status="completed"))
    assert [s.name for s in by_kind(exporter, "TOOL")] == ["Glob", "Shell"]
    agent = by_kind(exporter, "AGENT")[0]
    assert agent.attributes["input.value"] == "Run it and list the folder."


def test_next_prompt_does_not_wait_for_stop_transcript_poll(exporter, clock, isolated):
    # Transcript lacks this turn's prompt, so stop polls for the full settle time.
    stale = write_lines(isolated / "stale.jsonl", FIXTURE.read_text().splitlines()[:4])
    record_turn("g2")
    th = threading.Thread(
        target=emit.dispatch, args=(stop("g2", transcript_path=str(stale), status="completed"),)
    )
    th.start()
    try:
        time.sleep(0.2)
        t0 = time.monotonic()
        emit.dispatch(prompt("g3", "next question"))
        waited = time.monotonic() - t0
    finally:
        th.join()
    assert waited < 0.5
    assert [e["generation_id"] for e in state.read_events(CID)] == ["g3"]


# Stop can fire before Cursor writes this turn's user line. The transcript then
# ends with the previous, finished turn, which must never be sent as this one.


def write_lines(path, lines):
    path.write_text("\n".join(lines) + "\n")
    return path


@pytest.fixture
def stale(isolated):
    """A transcript that holds only turn 1, already ended."""
    return write_lines(isolated / "stale.jsonl", FIXTURE.read_text().splitlines()[:4])


@pytest.fixture
def sent_stale(exporter, clock, stale):
    record_turn()
    emit.dispatch(stop("g2", transcript_path=str(stale), status="completed", model="gpt-5"))


@pytest.mark.usefixtures("sent_stale")
def test_stale_transcript_traces_this_prompt(exporter):
    """Sending turn 1 here would show the wrong question under turn 2's id."""
    agent = by_kind(exporter, "AGENT")[0]
    assert (agent.attributes["input.value"], agent.attributes["output.value"]) == (
        "Run it and list the folder.",
        FINAL_TEXT,
    )


@pytest.mark.usefixtures("sent_stale")
def test_stale_transcript_keeps_tool_outputs(exporter):
    """Turn 2's key is marked sent, so its tool results get no second chance."""
    tools = {s.name: s.attributes.get("output.value") for s in by_kind(exporter, "TOOL")}
    assert tools == {"Shell": "hello", "Glob": "main.py"}


def test_repeated_prompt_not_resent(exporter, clock, stale):
    """A second "continue" matches the old turn's text, so the index has to tell them apart."""
    first = "What does main.py print?"
    ask("g1", first, "It prints hello.")
    emit.dispatch(stop("g1", transcript_path=str(stale), status="completed", model="gpt-5"))
    emit.dispatch(prompt("g2", first))
    emit.dispatch(shell("g2"))
    emit.dispatch(final("g2", "It printed hello."))

    emit.dispatch(stop("g2", transcript_path=str(stale), status="completed", model="gpt-5"))

    assert sorted(s.name for s in by_kind(exporter, "TOOL")) == ["Read", "Shell"]


def test_prompt_match_ignores_whitespace(exporter, clock):
    """The transcript re-wraps the prompt; a strict compare would drop to events only."""
    emit.dispatch(prompt("g2", "  Run it and\nlist   the folder.\n"))
    emit.dispatch(shell("g2"))
    emit.dispatch(glob("g2"))
    emit.dispatch(final("g2"))

    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))

    assert len(by_kind(exporter, "LLM")) == 2


def test_truncated_prompt_still_matches(exporter, clock, isolated, monkeypatch):
    """A prompt past max_chars is cut in the middle before it is recorded."""
    monkeypatch.setenv("TRACEROOT_PLUGIN_MAX_CHARS", "300")
    long_prompt = "Explain this. " + "x" * 1000
    lines = FIXTURE.read_text().splitlines()
    user = json.loads(lines[4])
    user["message"]["content"][0]["text"] = f"<user_query>\n{long_prompt}\n</user_query>"
    path = write_lines(isolated / "long.jsonl", [*lines[:4], json.dumps(user), *lines[5:]])
    emit.dispatch(prompt("g2", long_prompt))
    emit.dispatch(final("g2"))

    emit.dispatch(stop("g2", transcript_path=str(path), status="completed", model="gpt-5"))

    assert len(by_kind(exporter, "LLM")) == 2


def test_shorter_prompt_does_not_match(exporter, clock):
    """A prompt that only starts the transcript's prompt is a different question."""
    emit.dispatch(prompt("g2", "Run it"))
    emit.dispatch(final("g2"))

    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))

    assert by_kind(exporter, "AGENT")[0].attributes["input.value"] == "Run it"


# Payload shapes from Cursor's hooks docs (cursor.com/docs/hooks) and from real
# transcripts: tool_output is a JSON string, failures carry failure_type, stop
# status can be "aborted", model_id is the current model name, and older Cursor
# builds write no turn_ended lines.


@pytest.fixture
def no_markers(isolated):
    """The two-turn transcript as an older Cursor build writes it."""
    lines = [ln for ln in FIXTURE.read_text().splitlines() if "turn_ended" not in ln]
    return write_lines(isolated / "no-markers.jsonl", lines)


def test_json_string_tool_output_sent_as_is(exporter, clock):
    """Cursor already sends tool_output as a JSON string; encoding it again adds escapes."""
    raw = '{"output":"hello\\n","exitCode":0}'
    emit.dispatch(prompt("g2"))
    emit.dispatch(shell("g2", output=raw))
    emit.dispatch(glob("g2"))
    emit.dispatch(final("g2"))

    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed"))

    shell_span = next(s for s in by_kind(exporter, "TOOL") if s.name == "Shell")
    assert shell_span.attributes["output.value"] == raw


def test_failure_type_in_error_status(exporter, clock):
    """A timed-out tool and a denied tool need different fixes, so the reason must show."""
    emit.dispatch(prompt("g2"))
    failure = shell("g2", event="postToolUseFailure", output="Command timed out after 30s")
    emit.dispatch({**failure, "failure_type": "timeout", "is_interrupt": False})
    emit.dispatch(glob("g2"))
    emit.dispatch(final("g2"))

    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed"))

    shell_span = next(s for s in by_kind(exporter, "TOOL") if s.name == "Shell")
    assert (shell_span.status.status_code, shell_span.status.description) == (
        StatusCode.ERROR,
        "timeout: Command timed out after 30s",
    )


def test_aborted_stop_not_error(exporter, clock):
    """The user pressing stop is not a failure of the agent."""
    record_turn("g2")

    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="aborted"))

    root = by_kind(exporter, "AGENT")[0]
    assert (root.status.status_code, root.attributes["cursor.turn.status"]) == (
        StatusCode.UNSET,
        "aborted",
    )


def test_model_id_wins_over_legacy_model(exporter, clock):
    """`model` is a legacy slug; `model_id` names the model that actually ran."""
    record_turn("g2")

    emit.dispatch(
        stop(
            "g2",
            transcript_path=str(FIXTURE),
            status="completed",
            model="gpt-5",
            model_id="gpt-5.1-codex",
        )
    )

    assert {s.name for s in by_kind(exporter, "LLM")} == {"gpt-5.1-codex"}


def test_no_markers_final_text_ends_wait(exporter, clock, monkeypatch, no_markers):
    """Without turn_ended lines, the final answer is the only sign the turn is done.

    Missing that sign makes every stop on older Cursor builds wait the full timeout.
    """
    monkeypatch.setattr(emit, "_SETTLE_TIMEOUT_S", 5.0)
    record_turn("g2")
    started = time.monotonic()

    emit.dispatch(stop("g2", transcript_path=str(no_markers), status="completed"))

    # The fast path takes milliseconds; the gap to the 5 s timeout leaves room for slow CI.
    assert time.monotonic() - started < 1.0


def test_no_markers_no_text_sends_transcript(exporter, clock, no_markers):
    """With no markers and no response text, the transcript is still used."""
    emit.dispatch(prompt("g2"))
    emit.dispatch(shell("g2"))

    emit.dispatch(stop("g2", transcript_path=str(no_markers), status="completed"))

    assert len(by_kind(exporter, "LLM")) == 2


def test_patch_text_input_sent_as_is(exporter, clock, isolated):
    """ApplyPatch input is patch text in real transcripts, not an object."""
    patch = (
        "*** Begin Patch\n*** Update File: main.py\n-print('hi')\n+print('hello')\n*** End Patch"
    )
    user = json.loads(FIXTURE.read_text().splitlines()[4])
    step = {
        "role": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "name": "ApplyPatch", "input": patch},
            ]
        },
    }
    done = {"role": "assistant", "message": {"content": [{"type": "text", "text": "Patched."}]}}
    path = write_lines(isolated / "patch.jsonl", [json.dumps(r) for r in (user, step, done)])
    emit.dispatch(prompt("g2"))
    emit.dispatch(tool("g2", "ApplyPatch", patch, "t9", 10, tool_output="Applied."))
    emit.dispatch(final("g2", "Patched."))

    emit.dispatch(stop("g2", transcript_path=str(path), status="completed"))

    span = by_kind(exporter, "TOOL")[0]
    assert (span.attributes["input.value"], span.attributes["output.value"]) == (patch, "Applied.")


def test_unknown_hook_records_nothing(exporter, clock):
    """A Cursor hook the plugin does not handle must not touch saved events."""
    reply = emit.dispatch(hook("sessionStart", "g2"))

    assert (reply, state.read_events(CID)) == ({}, [])


# ---------------------------------------------------------------------------
# Failed sends: a turn the server did not accept is kept and sent again
# ---------------------------------------------------------------------------


def events_turn(gid, text):
    """One turn with no transcript: prompt, final answer, stop."""
    ask(gid, text, f"answer to {text}")
    emit.dispatch(stop(gid, status="completed"))


def root_inputs(batch):
    return [s.attributes[spans.OI["INPUT"]] for s in batch if kind(s) == "AGENT"]


@pytest.mark.parametrize(
    ("attribute", "failure"),
    [
        pytest.param("answer", SpanExportResult.FAILURE, id="failed-export"),
        pytest.param("raises", ConnectionError("network is unreachable"), id="connection-error"),
    ],
)
def test_failed_send_resent_next_stop(exporter, clock, monkeypatch, attribute, failure):
    with monkeypatch.context() as patch:
        patch.setattr(exporter, attribute, failure)
        events_turn("g1", "first")

    events_turn("g2", "second")

    assert root_inputs(exporter.get_finished_spans()) == ["second", "first"]


def test_hung_send_resent_next_stop(exporter, clock, monkeypatch):
    """A post that never answers (DNS stall) must give up and keep the turn."""
    monkeypatch.setattr(emit, "_SEND_TIMEOUT_S", 0.05)
    release = threading.Event()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(exporter, "export", lambda s: release.wait())
            events_turn("g1", "first")
        events_turn("g2", "second")
    finally:
        release.set()

    assert root_inputs(exporter.get_finished_spans()) == ["second", "first"]


def test_resend_keeps_span_ids(exporter, clock):
    """Same ids on resend: the server upserts by id, so a resend never duplicates."""
    exporter.answer = SpanExportResult.FAILURE
    events_turn("g1", "first")
    failed = {(s.context.trace_id, s.context.span_id) for s in exporter.attempts[0]}
    exporter.answer = SpanExportResult.SUCCESS

    events_turn("g2", "second")

    resent = {
        (s.context.trace_id, s.context.span_id)
        for s in exporter.get_finished_spans()
        if s.context.trace_id == next(iter(failed))[0]
    }
    assert resent == failed


def test_turns_get_distinct_trace_ids(exporter, clock):
    """Seeded ids must still differ per turn, or two turns would overwrite each other."""
    events_turn("g1", "first")
    events_turn("g2", "second")

    roots = by_kind(exporter, "AGENT")
    assert len({s.context.trace_id for s in roots}) == 2


def test_accepted_turn_not_resent(exporter, clock):
    events_turn("g1", "first")

    events_turn("g2", "second")

    assert [root_inputs(batch) for batch in exporter.attempts] == [["first"], ["second"]]


def test_offline_stop_tries_once(exporter, clock):
    """Offline: one failed post per stop, not one per stored turn."""
    exporter.answer = SpanExportResult.FAILURE
    events_turn("g1", "first")
    events_turn("g2", "second")

    events_turn("g3", "third")

    assert [root_inputs(batch) for batch in exporter.attempts] == [
        ["first"],
        ["second"],
        ["third"],
    ]


def test_retry_cap_per_stop(exporter, clock, monkeypatch):
    """A long offline spell must not make one stop outlast the hook's 30s timeout."""
    monkeypatch.setattr(emit, "_RETRY_PER_STOP", 2)
    exporter.answer = SpanExportResult.FAILURE
    for n in range(3):
        events_turn(f"g{n}", f"old {n}")
    exporter.answer = SpanExportResult.SUCCESS

    events_turn("g9", "now")
    first_stop = root_inputs(exporter.get_finished_spans())
    emit.dispatch(stop("g9"))

    assert first_stop == ["now", "old 0", "old 1"]
    assert root_inputs(exporter.get_finished_spans())[3:] == ["old 2"]


def test_other_conversation_turn_resent(exporter, clock):
    """The last turn of a closed conversation still goes out on a stop elsewhere."""
    exporter.answer = SpanExportResult.FAILURE
    events_turn("g1", "first")
    exporter.answer = SpanExportResult.SUCCESS

    emit.dispatch({**prompt("h1", "elsewhere"), "conversation_id": "c2"})
    emit.dispatch({**stop("h1"), "conversation_id": "c2"})

    assert root_inputs(exporter.get_finished_spans()) == ["elsewhere", "first"]


def test_exporter_closed_after_each_send(exporter, clock):
    exporter.raises = ConnectionError("network is unreachable")
    events_turn("g1", "first")
    exporter.raises = None
    events_turn("g2", "second")

    assert exporter.open == 0


def test_spans_carry_tree_paths(exporter, sent):
    """The backend places each span in the tree from these paths."""
    root = by_kind(exporter, "AGENT")[0]
    llm = by_kind(exporter, "LLM")[0]
    tool = next(s for s in by_kind(exporter, "TOOL") if s.name == "Shell")
    hexid = lambda s: format(s.context.span_id, "016x")  # noqa: E731

    assert (
        tuple(tool.attributes["traceroot.span.path"]),
        tuple(tool.attributes["traceroot.span.ids_path"]),
    ) == (("Cursor Turn", "gpt-5", "Shell"), (hexid(root), hexid(llm)))


def test_git_on_every_span(sent):
    assert {
        (s.attributes["traceroot.git.repo"], s.attributes["traceroot.git.ref"]) for s in sent
    } == {("o/r", "abc")}


def test_repeat_stop_keeps_pending_turn(exporter, clock):
    """A second stop for an unsent turn has no events left; it must not replace the full copy."""
    exporter.answer = SpanExportResult.FAILURE
    record_turn()
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed"))
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed"))
    exporter.answer = SpanExportResult.SUCCESS

    events_turn("g3", "next")

    shell_outputs = [
        s.attributes[spans.OI["OUTPUT"]] for s in exporter.get_finished_spans() if s.name == "Shell"
    ]
    assert shell_outputs == ["hello"]


def test_rejected_turn_does_not_block_others(exporter, clock, monkeypatch):
    """A turn the server always refuses (too large) must not hold back the turns behind it."""
    real_export = exporter.export

    def export(batch):
        if "huge" in root_inputs(batch):
            exporter.attempts.append(list(batch))
            return SpanExportResult.FAILURE
        return real_export(batch)

    monkeypatch.setattr(exporter, "export", export)
    events_turn("g1", "huge")
    exporter.answer = SpanExportResult.FAILURE
    events_turn("g2", "lost")
    exporter.answer = SpanExportResult.SUCCESS

    events_turn("g3", "now")
    events_turn("g4", "next")

    assert root_inputs(exporter.get_finished_spans()) == ["now", "next", "lost"]


def test_broken_record_does_not_block_others(exporter, clock):
    """A pending file that cannot be rebuilt must not stop the hook or block other turns."""
    cfg = config.load_config()
    with state.conversation_lock("c9"):
        state.save_pending(
            "c9",
            "bad",
            {"conversation_id": "c9", "key": "bad", "stop_ns": clock[0], "dest": emit._dest(cfg)},
        )
    exporter.answer = SpanExportResult.FAILURE
    events_turn("g1", "lost")
    exporter.answer = SpanExportResult.SUCCESS

    events_turn("g2", "now")
    events_turn("g3", "next")

    assert root_inputs(exporter.get_finished_spans()) == ["now", "next", "lost"]


def test_other_api_key_turn_not_resent(exporter, clock, monkeypatch):
    """A turn stored under one project's key must never be sent with another project's key."""
    exporter.answer = SpanExportResult.FAILURE
    events_turn("g1", "project x")
    exporter.answer = SpanExportResult.SUCCESS
    monkeypatch.setenv("TRACEROOT_API_KEY", "other-key")

    events_turn("g2", "project y")

    assert root_inputs(exporter.get_finished_spans()) == ["project y"]


def test_out_of_time_skips_retries(exporter, clock, monkeypatch):
    """Near the hook timeout, this turn still goes out and older ones wait."""
    exporter.answer = SpanExportResult.FAILURE
    events_turn("g1", "old")
    exporter.answer = SpanExportResult.SUCCESS
    monkeypatch.setattr(emit, "_STOP_BUDGET_S", 0.0)

    events_turn("g2", "now")

    assert (
        root_inputs(exporter.get_finished_spans()),
        [r["key"] for r in state.list_pending()],
    ) == (
        ["now"],
        ["g1"],
    )


@pytest.mark.parametrize("where", ["env", "file"])
def test_disabled_sends_nothing(exporter, clock, monkeypatch, where):
    """The switch for every folder. test_config.py covers the one for a single folder."""
    if where == "env":
        monkeypatch.setenv("TRACEROOT_ENABLED", "false")
    else:
        config.CONFIG_FILE.write_text('{"enabled": false}')

    events_turn("g1", "secret")

    assert (exporter.attempts, state.read_events(CID), state.list_pending()) == ([], [], [])


# ---------------------------------------------------------------------------
# Regressions: sent-turn marker, late events, long answers, uv warm-up
# ---------------------------------------------------------------------------


def transcript(path, *turns):
    """Write turns of (prompt, answer, ended) as Cursor lines. An answer of None has no reply yet."""
    lines = []
    for text, answer, ended in turns:
        query = f"<user_query>\n{text}\n</user_query>"
        lines.append({"role": "user", "message": {"content": [{"type": "text", "text": query}]}})
        if answer is not None:
            reply = {"content": [{"type": "text", "text": answer}]}
            lines.append({"role": "assistant", "message": reply})
        if ended:
            lines.append({"type": "turn_ended", "status": "success"})
    return write_lines(path, [json.dumps(ln) for ln in lines])


def llm_outputs(exp):
    return [s.attributes.get("output.value") for s in by_kind(exp, "LLM")]


@pytest.mark.parametrize(
    "catch_up", [True, False], ids=["catches-up-one-turn", "stays-on-first-turn"]
)
def test_lagging_transcript_keeps_turns_apart(exporter, clock, isolated, catch_up):
    """Three identical prompts must each produce the answer from their own turn."""
    path = isolated / "t.jsonl"
    done = {"transcript_path": str(path), "status": "completed", "model": "gpt-5"}
    ask("gA", "continue", "answer A")
    transcript(path, ("continue", "answer A", True))
    emit.dispatch(stop("gA", **done))
    ask("gB", "continue", "answer B")
    emit.dispatch(stop("gB", **done))  # transcript still ends with turn A
    if catch_up:
        transcript(path, ("continue", "answer A", True), ("continue", "answer B", True))
    ask("gC", "continue", "answer C")

    emit.dispatch(stop("gC", **done))  # transcript has not reached C

    answers = ["answer A", "answer B", "answer C"]
    assert [s.attributes[spans.OI["OUTPUT"]] for s in by_kind(exporter, "AGENT")] == answers
    assert sorted(llm_outputs(exporter)) == answers


def test_fallback_marker_moves_to_user_line_count(exporter, clock, isolated):
    """A turn built from events past a sent turn marks the next index, so a rerun cannot reuse it."""
    path = transcript(isolated / "t.jsonl", ("continue", "answer A", True))
    emit.dispatch(prompt("gA", "continue"))
    emit.dispatch(stop("gA", transcript_path=str(path)))
    ask("gB", "continue", "answer B")

    emit.dispatch(stop("gB", transcript_path=str(path)))

    assert state.load_state(CID).last_turn_index == 1


def test_rewritten_transcript_turn_sent_from_transcript(exporter, clock, isolated):
    """Cursor rewrote the transcript shorter: the turn still comes from it and the marker follows.

    If the marker did not go down, every later turn would look sent.
    """
    state.save_state(CID, state.ConversationState(last_turn_index=9, last_turn_count=10))
    path = transcript(
        isolated / "t.jsonl",
        ("one", "a1", True),
        ("two", "a2", True),
        ("three", "a3", True),
        ("Run it and list the folder.", "from transcript", True),
    )
    record_turn("g2")

    emit.dispatch(stop("g2", transcript_path=str(path), status="completed", model="gpt-5"))

    # Built from events alone the LLM step would hold the response event's text instead.
    assert llm_outputs(exporter) == ["from transcript"]
    assert state.load_state(CID).last_turn_index == 3


def late_final(gid):
    """The final answer lands after the stop hook started: its ts_ns is later than stop's."""
    event = {"event": "afterAgentResponse", "ts_ns": time.time_ns() + 10**13, "generation_id": gid}
    state.append_event(CID, {**event, "text": "late answer"})


def test_late_event_with_generation_id_joins_turn(exporter, clock):
    """Cursor can record the answer a moment after stop starts; the id says it is this turn's."""
    emit.dispatch(prompt("g2"))
    emit.dispatch(shell("g2"))
    late_final("g2")

    emit.dispatch(stop("g2", status="completed", model="gpt-5"))

    assert by_kind(exporter, "AGENT")[0].attributes[spans.OI["OUTPUT"]] == "late answer"


def test_late_event_with_generation_id_not_left_behind(exporter, clock):
    """A late event of a sent turn left in events.jsonl would leak into the next stop."""
    emit.dispatch(prompt("g2"))
    late_final("g2")

    emit.dispatch(stop("g2", status="completed", model="gpt-5"))

    assert state.read_events(CID) == []


def test_late_prompt_without_id_left_for_next_turn(exporter, clock):
    """A next prompt with no generation_id, sent during this stop's wait, is the next turn's."""
    emit.dispatch(prompt("g2"))
    nxt = {"event": "beforeSubmitPrompt", "ts_ns": time.time_ns() + 10**13, "prompt": "next"}
    state.append_event(CID, nxt)

    emit.dispatch(stop("g2", status="completed", model="gpt-5"))

    assert state.read_events(CID) == [nxt]


def test_long_final_answer_ends_wait_early(exporter, clock, isolated, monkeypatch):
    """The recorded answer is cut in the middle; without a head match every stop waits it out."""
    monkeypatch.setenv("TRACEROOT_PLUGIN_MAX_CHARS", "40")
    monkeypatch.setattr(emit, "_SETTLE_TIMEOUT_S", 1.5)
    answer = "The answer is " + "x" * 200
    path = transcript(isolated / "t.jsonl", ("q", answer, False))
    ask("g2", "q", answer)
    started = time.monotonic()

    emit.dispatch(stop("g2", transcript_path=str(path), status="completed", model="gpt-5"))

    assert time.monotonic() - started < 0.5
    assert len(by_kind(exporter, "AGENT")) == 1


@pytest.fixture
def popen(monkeypatch):
    """Records every Popen call. A test that reaches the real uv would fail here."""
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(subprocess, "Popen", fake)
    monkeypatch.setattr(emit, "_warm_uv", REAL_WARM)
    return calls


def test_first_prompt_spawns_uv_warmup_once(popen):
    """The first run of uv downloads traceroot; doing that inside stop could pass Cursor's 30s."""
    tag = hashlib.sha256(Path(HOOK_SCRIPT).read_bytes()).hexdigest()[:12]
    done = str(state.STATE_ROOT / f".uv-warmed-{tag}")
    script = 'uv run --quiet --script "$1" && touch "$2"'

    emit.dispatch(prompt("g1"))
    emit.dispatch(prompt("g2"))

    assert popen == [
        (
            (["sh", "-c", script, "sh", HOOK_SCRIPT, done],),
            {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "start_new_session": True,
            },
        )
    ]


def test_warmup_error_is_logged_and_event_still_recorded(popen, monkeypatch):
    monkeypatch.setenv("TRACEROOT_PLUGIN_DEBUG", "1")

    def no_sh(*args):
        raise FileNotFoundError("sh")

    monkeypatch.setattr(emit, "_spawn_hook", no_sh)

    emit.dispatch(prompt("g1"))

    assert state.read_events(CID)
    assert "warm: could not start uv: FileNotFoundError" in debug_text()


def test_warmup_done_marker_waits_for_uv(popen):
    """Only the shell writes the done marker, after uv succeeds; a failed warm-up must retry."""
    emit.dispatch(prompt("g1"))

    assert list(state.STATE_ROOT.glob(".uv-warmed-*")) == []


def test_missing_uv_does_not_break_prompt_hook(popen, monkeypatch):
    """A machine without uv still records the prompt and lets Cursor continue."""

    def no_uv(*args, **kwargs):
        raise FileNotFoundError("uv")

    monkeypatch.setattr(subprocess, "Popen", no_uv)

    reply = emit.dispatch(prompt("g1"))

    assert (reply, [e["event"] for e in state.read_events(CID)]) == (
        {"continue": True},
        ["beforeSubmitPrompt"],
    )


# ---------------------------------------------------------------------------
# Regressions: stuck fallback, large tool input, keys without an id, lock scope
# ---------------------------------------------------------------------------


def trace_llms(exp, root):
    return [s for s in by_kind(exp, "LLM") if s.context.trace_id == root.context.trace_id]


def test_predicted_line_that_never_lands_frees_the_slot(exporter, clock, stale):
    """The user edited and resent turn 2, so its predicted line never came.

    The old marker kept pointing at index 1, so every later turn was built from events too.
    """
    done = {"status": "completed", "model": "gpt-5"}
    ask("g1", "What does main.py print?", "It prints hello.")
    emit.dispatch(stop("g1", transcript_path=str(stale), **done))
    ask("g2", "second question", "answer two")
    emit.dispatch(stop("g2", transcript_path=str(stale), **done))  # line 2 is not on disk
    write_lines(stale, FIXTURE.read_text().splitlines())  # index 1 holds a different prompt
    emit.dispatch(prompt("g3", "Run it and list the folder."))
    emit.dispatch(final("g3"))

    emit.dispatch(stop("g3", transcript_path=str(stale), **done))

    # Built from events there would be one LLM step; the transcript turn has two.
    assert len(trace_llms(exporter, by_kind(exporter, "AGENT")[-1])) == 2


def test_predicted_line_arriving_late_is_not_resent(exporter, clock, isolated):
    """A repeated prompt at the predicted index is the old line catching up, not a new turn."""
    path = transcript(isolated / "t.jsonl", ("first", "answer A", True))
    done = {"transcript_path": str(path), "status": "completed", "model": "gpt-5"}
    ask("gA", "first", "answer A")
    emit.dispatch(stop("gA", **done))
    ask("gB", "again", "answer B")
    emit.dispatch(stop("gB", **done))  # the line for "again" is not on disk yet
    transcript(path, ("first", "answer A", True), ("again", "answer B", True))
    ask("gC", "again", "answer C")

    emit.dispatch(stop("gC", **done))  # the disk still ends at B's line

    assert llm_outputs(exporter)[-1] == "answer C"


@pytest.fixture
def big_shell_calls(clock, isolated, monkeypatch):
    """Two Shell calls whose inputs exceed max_chars, finished in reverse order."""
    monkeypatch.setenv("TRACEROOT_PLUGIN_MAX_CHARS", "60")
    calls = {c: f"echo {c * 300}" for c in "ab"}
    blocks = [
        {"type": "tool_use", "name": "Shell", "input": {"command": cmd}} for cmd in calls.values()
    ]
    user = json.loads(FIXTURE.read_text().splitlines()[4])
    lines = [
        user,
        {"role": "assistant", "message": {"content": blocks}},
        {"role": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
        {"type": "turn_ended", "status": "success"},
    ]
    path = write_lines(isolated / "big.jsonl", [json.dumps(ln) for ln in lines])
    emit.dispatch(prompt("g2"))
    for c in "ba":
        event = {**shell("g2", output=f"out {c}"), "tool_input": {"command": calls[c]}}
        emit.dispatch({**event, "tool_use_id": f"t-{c}"})
    emit.dispatch(final("g2", "done"))
    return path, calls


def test_large_tool_input_stored_cut_with_hash(big_shell_calls):
    """Write and ApplyPatch inputs hold whole files; the event keeps a cut copy and a hash."""
    _, calls = big_shell_calls
    stored = [e for e in state.read_events(CID) if e["event"] == "postToolUse"]

    digest = hashlib.sha256(json.dumps({"command": calls["b"]}, sort_keys=True).encode())
    assert stored[0]["tool_input_hash"] == digest.hexdigest()
    assert len(stored[0]["tool_input"]) < 120
    assert "middle elided" in stored[0]["tool_input"]


@pytest.mark.parametrize("use_transcript", [True, False], ids=["from-transcript", "from-events"])
def test_large_tool_input_pairs_its_output(exporter, big_shell_calls, use_transcript):
    """Same-name calls still need the right output after their inputs are cut."""
    path, _ = big_shell_calls
    transcript_fields = {"transcript_path": str(path), "model": "gpt-5"} if use_transcript else {}

    emit.dispatch(stop("g2", status="completed", **transcript_fields))

    outputs = [
        ("a" if "aaa" in s.attributes["input.value"] else "b", s.attributes["output.value"])
        for s in by_kind(exporter, "TOOL")
    ]
    assert sorted(outputs) == [("a", "out a"), ("b", "out b")]


def test_no_generation_id_rewritten_index_sent_again(exporter, clock, isolated):
    """After Cursor rewrites the transcript, index 1 can hold a new prompt; it is a new turn."""
    path = isolated / "t.jsonl"
    done = {"transcript_path": str(path), "status": "completed", "model": "gpt-5"}
    turns = [("q0", "a0", True), ("old q1", "a1", True), ("q2", "a2", True)]
    for n in (2, 3):
        transcript(path, *turns[:n])
        text, answer, _ = turns[n - 1]
        ask(None, text, answer)
        emit.dispatch(stop(None, **done))
    transcript(path, ("q0", "a0", True), ("new q1", "a1 new", True))  # fewer lines than before
    ask(None, "new q1", "a1 new")

    emit.dispatch(stop(None, **done))

    assert root_inputs(exporter.get_finished_spans()) == ["old q1", "q2", "new q1"]


def test_no_generation_id_key_hashes_prompt(exporter, clock, isolated):
    path = transcript(isolated / "t.jsonl", ("q0", "a0", True))
    ask(None, "q0", "a0")

    emit.dispatch(stop(None, transcript_path=str(path), status="completed"))

    digest = hashlib.sha256(b"q0").hexdigest()[:8]
    assert state.load_state(CID).emitted_keys == [f"turn-0-{digest}"]


def test_git_lookup_runs_outside_conversation_lock(exporter, clock, monkeypatch):
    """Importing traceroot is slow; the next prompt's hook waits on this lock for 5s."""
    acquired = []

    def resolve(payload, st):
        with open(state.STATE_ROOT / CID / ".lock", "a+") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                acquired.append(False)
            else:
                acquired.append(True)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return ("o/r", "abc")

    monkeypatch.setattr(emit, "_resolve_git", resolve)
    record_turn("g2")

    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))

    assert acquired == [True]


# ---------------------------------------------------------------------------
# Regressions: queued and edited messages, cut inputs, early answer, closed chats
# ---------------------------------------------------------------------------


def two_step_transcript(path, *turns):
    """Write turns of (prompt, answer) with two model steps; an answer of None has no reply yet."""
    lines = []
    for text, answer in turns:
        lines.append({"role": "user", "message": {"content": text}})
        if answer is not None:
            replies = [{"role": "assistant", "message": {"content": t}} for t in ("hm", answer)]
            lines += [*replies, {"type": "turn_ended", "status": "success"}]
    return str(write_lines(path, [json.dumps(ln) for ln in lines]))


def steps_per_turn(exp):
    return [(r.attributes["input.value"], len(trace_llms(exp, r))) for r in by_kind(exp, "AGENT")]


@pytest.mark.parametrize("answered", [True, False])
def test_queued_next_message_keeps_both_turns_whole(exporter, clock, isolated, answered):
    """The next message is on disk before this stop ends; an aborted turn has no answer event."""
    path = two_step_transcript(isolated / "t.jsonl", ("one", "a1"), ("two", None))
    emit.dispatch(prompt("g1", "one"))
    if answered:
        emit.dispatch(final("g1", "a1"))
    emit.dispatch(prompt("g2", "two"))
    emit.dispatch(stop("g1", transcript_path=path))
    two_step_transcript(isolated / "t.jsonl", ("one", "a1"), ("two", "a2"))
    emit.dispatch(final("g2", "a2"))

    emit.dispatch(stop("g2", transcript_path=path))

    assert steps_per_turn(exporter) == [("one", 2), ("two", 2)]


def test_old_turn_with_same_prompt_not_taken_for_this_one(exporter, clock, isolated):
    """Plugin installed mid-chat, slow transcript: an old "continue" is not this "continue"."""
    path = two_step_transcript(isolated / "t.jsonl", ("continue", "old"), ("other", "a2"))
    ask("g3", "continue", "new")

    emit.dispatch(stop("g3", transcript_path=path))

    assert llm_outputs(exporter) == ["new"]


def test_edited_last_message_sent_from_transcript(exporter, clock, isolated):
    """Resending an edited message keeps the same index and line count."""
    for gid, text in (("g1", "one"), ("g2", "one edited")):
        path = two_step_transcript(isolated / "t.jsonl", (text, "done"))
        ask(gid, text, "done")
        emit.dispatch(stop(gid, transcript_path=path))

    assert steps_per_turn(exporter) == [("one", 2), ("one edited", 2)]


def test_answer_recorded_before_tools_gives_no_negative_span(exporter, clock):
    emit.dispatch(prompt("g2"))
    emit.dispatch(final("g2", "working on it"))
    emit.dispatch(shell("g2"))
    emit.dispatch(glob("g2"))

    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="aborted"))

    sent = exporter.get_finished_spans()
    assert len(sent) == 5
    assert all(s.end_time >= s.start_time for s in sent)


def test_closed_chat_events_dropped_by_stop_elsewhere(exporter, clock):
    """A chat closed mid-turn gets no stop of its own, so another chat's stop cleans up."""
    event = {"event": "beforeSubmitPrompt", "ts_ns": clock[0] - state.EVENT_TTL_NS, "prompt": "x"}
    for cid, age_ns in (("closed", state.EVENT_TTL_NS), ("open", 0)):
        state.append_event(cid, event)
        at = clock[0] - age_ns
        os.utime(state.STATE_ROOT / cid / "events.jsonl", ns=(at, at))

    events_turn("g1", "elsewhere")

    assert (state.read_events("closed"), state.read_events("open")) == ([], [event])


# ---------------------------------------------------------------------------
# Token counts: Cursor gives one total per turn, on the stop hook
# ---------------------------------------------------------------------------

COUNTS = {
    "input_tokens": 1200,
    "output_tokens": 80,
    "cache_read_tokens": 900,
    "cache_write_tokens": 40,
    "reasoning_tokens": 25,
}
ZEROS = {"llm.token_count.prompt": 0, "llm.token_count.completion": 0}
TOTALS = {
    "llm.token_count.prompt": 1200,
    "llm.token_count.completion": 80,
    "llm.token_count.prompt_details.cache_read": 900,
    "llm.token_count.prompt_details.cache_write": 40,
    "llm.token_count.completion_details.reasoning": 25,
    "cursor.usage.scope": "turn",
}


def usage(batch):
    """(span kind, its token attributes) for every span, in start order."""
    return [
        (
            kind(s),
            {k: v for k, v in s.attributes.items() if "token_count" in k or "usage" in k},
        )
        for s in sorted(batch, key=lambda s: (s.start_time, kind(s)))
    ]


def llm_usage(batch):
    return [attrs for k, attrs in usage(batch) if k == "LLM"]


def stop_with(**counts):
    record_turn()
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), model="gpt-5", **counts))


def test_turn_totals_sit_on_last_llm_span(exporter, clock):
    """The other LLM span needs real zeros, or traceroot guesses tokens for it on top."""
    stop_with(**COUNTS)

    assert llm_usage(exporter.get_finished_spans()) == [ZEROS, TOTALS]


def test_only_llm_spans_carry_tokens(exporter, clock):
    """traceroot sums every span, so a total on the turn span too would count twice."""
    stop_with(**COUNTS)

    others = [u for u in usage(exporter.get_finished_spans()) if u[0] != "LLM"]
    assert sorted(others, key=repr) == [("AGENT", {}), ("TOOL", {}), ("TOOL", {})]


@pytest.mark.parametrize(
    "counts",
    [
        {},
        {"input_tokens": 0, "output_tokens": 0},
        {"input_tokens": None, "output_tokens": None},
        {"input_tokens": "1200", "output_tokens": "80"},
        {"input_tokens": True, "output_tokens": True},
        {"input_tokens": -5, "output_tokens": -1},
        {"cache_read_tokens": 900},
    ],
    ids=["missing", "zero", "null", "text", "bool", "negative", "cache-only"],
)
def test_no_usable_counts_sends_no_tokens(exporter, clock, counts):
    """Cursor leaves counts out of a cancelled turn. Zeros there would look like a free call."""
    stop_with(**counts)

    assert llm_usage(exporter.get_finished_spans()) == [{}, {}]


def test_bad_count_is_left_out(exporter, clock):
    """One odd field must not cost the turn its good counts."""
    stop_with(input_tokens=1200, output_tokens=80, cache_read_tokens="900", cache_write_tokens=0)

    assert llm_usage(exporter.get_finished_spans())[-1] == {
        "llm.token_count.prompt": 1200,
        "llm.token_count.completion": 80,
        "cursor.usage.scope": "turn",
    }


@pytest.mark.parametrize(
    ("field", "expected"),
    [("input_tokens", (1200, 0)), ("output_tokens", (0, 80))],
    ids=["input-only", "output-only"],
)
def test_one_sided_count_is_sent(exporter, clock, field, expected):
    """A turn stopped before the first output token still used its input."""
    stop_with(**{field: COUNTS[field]})

    last = llm_usage(exporter.get_finished_spans())[-1]
    assert (last["llm.token_count.prompt"], last["llm.token_count.completion"]) == expected


def test_turn_from_events_carries_totals(exporter, clock):
    """With transcripts off the turn has one LLM span, which is also the last."""
    record_turn("g1")
    emit.dispatch(stop("g1", **COUNTS))

    assert llm_usage(exporter.get_finished_spans()) == [TOTALS]


def test_resend_keeps_token_counts(exporter, clock):
    """The counts come only once, on stop, so a failed send must store them."""
    exporter.answer = SpanExportResult.FAILURE
    stop_with(**COUNTS)
    exporter.answer = SpanExportResult.SUCCESS

    emit.dispatch({"hook_event_name": "stop", "conversation_id": "other"})

    assert llm_usage(exporter.get_finished_spans()) == [ZEROS, TOTALS]


def test_old_pending_turn_without_usage_still_sends(exporter, clock):
    """Turns stored before token counts existed have no usage in their record."""
    exporter.answer = SpanExportResult.FAILURE
    stop_with(**COUNTS)
    exporter.answer = SpanExportResult.SUCCESS
    (rec,) = state.list_pending()
    del rec["usage"]
    with state.conversation_lock(CID):
        state.drop_pending(CID, rec["key"])
        state.save_pending(CID, rec["key"], rec)

    emit.dispatch({"hook_event_name": "stop", "conversation_id": "other"})

    assert llm_usage(exporter.get_finished_spans()) == [{}, {}]


def test_turn_without_steps_carries_totals(exporter, clock, isolated):
    """The transcript can end a turn with no assistant line. Its tokens still count."""
    path = isolated / "t.jsonl"
    write_lines(path, ['{"role": "user", "message": {"content": "hi"}}', '{"type": "turn_ended"}'])
    ask("g1", "hi", "yo")

    emit.dispatch(stop("g1", transcript_path=str(path), **COUNTS))

    assert llm_usage(exporter.get_finished_spans()) == [TOTALS]
    assert llm_outputs(exporter) == ["yo"]


# ---------------------------------------------------------------------------
# Saved for a turn whose stop never comes
# ---------------------------------------------------------------------------


def test_prompt_event_keeps_what_stop_would_bring(clock):
    extra = {"transcript_path": "/t.jsonl", "model_id": "gpt-5", "workspace_roots": ["/repo"]}
    emit.dispatch({**prompt("g1"), **extra})
    saved = state.read_events(CID)[0]
    assert {k: saved[k] for k in extra} == extra


def test_tool_event_keeps_transcript_path(clock):
    emit.dispatch({**shell("g1"), "transcript_path": "/t.jsonl"})
    assert state.read_events(CID)[0]["transcript_path"] == "/t.jsonl"


@pytest.mark.parametrize(
    ("end", "want"),
    [
        ({"status": "success"}, "completed"),
        ({"status": "aborted"}, "aborted"),
        ({"status": "error", "error": "You've hit your usage limit"}, "error"),
        ({"status": "error", "error": "user_stopped_generation"}, "aborted"),
        ({"status": "error", "error": "Cancelled while awaiting host turn events."}, "aborted"),
        ({"status": "error"}, "error"),
        ({}, ""),
    ],
)
def test_turn_status_comes_from_its_end_marker(end, want):
    records = [{"role": "user", "message": {"content": "hi"}}, {"type": "turn_ended", **end}]
    assert all_turns(records)[0].status == want


@pytest.mark.parametrize(
    ("marker", "age", "child", "expected"),
    [
        ({"status": "error", "error": "usage limit"}, 61, False, StatusCode.ERROR),
        ({"status": "error", "error": "user_stopped_generation"}, 61, False, StatusCode.UNSET),
        ({"status": "success"}, 30, False, None),
        (None, 61, False, None),
        ({"status": "success"}, 61, True, None),
        ({"status": "error"}, 2 * 86400, False, StatusCode.ERROR),
        ({"status": "error"}, 7 * 86400 + 1, False, None),
    ],
)
def test_other_stop_recovers_quiet_turn(exporter, clock, isolated, marker, age, child, expected):
    path = isolated / "turn.jsonl"
    clock[0] -= age * 10**9
    emit.dispatch(
        {
            **prompt("lost", "Question"),
            "transcript_path": str(path),
            "model_id": "saved-model",
            **({"parent_agent_id": "parent"} if child else {}),
        }
    )
    emit.dispatch(shell("lost", output="saved output"))
    records = [
        {"role": "user", "message": {"content": "Question"}},
        {"role": "assistant", "message": {"content": "Partial answer"}},
    ]
    if marker:
        records.append({"type": "turn_ended", **marker})
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    os.utime(path, ns=(clock[0], clock[0]))
    clock[0] += age * 10**9

    emit.dispatch(stop("unrelated", conversation_id="other"))

    roots = by_kind(exporter, "AGENT")
    if expected is None:
        assert roots == []
        return
    assert [
        (s.attributes["input.value"], s.attributes["output.value"], s.status.status_code)
        for s in roots
    ] == [("Question", "Partial answer", expected)]
    (llm,) = by_kind(exporter, "LLM")
    assert llm.name == "saved-model"
    assert not any(k.startswith("llm.token_count.") for k in llm.attributes)
    emit.dispatch(stop("lost", transcript_path=str(path)))
    assert len(exporter.attempts) == 1


def other_stop():
    """A stop in another chat, which also looks for lost turns in this one."""
    emit.dispatch(stop("unrelated", conversation_id="other"))


def test_stop_just_after_next_prompt_keeps_token_counts(exporter, clock):
    ask("g1", "one", "answer one")
    ask("g2", "two", "answer two")
    later(clock, 30)
    other_stop()
    assert exporter.attempts == []
    emit.dispatch(stop("g1", status="completed", input_tokens=1200, output_tokens=80))
    (llm,) = by_kind(exporter, "LLM")
    assert llm.attributes["llm.token_count.prompt"] == 1200


def test_queued_prompts_do_not_end_a_running_turn(exporter, clock):
    """Two messages wait in line while the first turn runs one long silent command."""
    emit.dispatch(prompt("g1", "one"))
    emit.dispatch(prompt("g2", "two"))
    emit.dispatch(prompt("g3", "three"))
    later(clock, 600)
    other_stop()
    emit.dispatch(shell("g1"))
    later(clock, 600)
    other_stop()
    assert exporter.attempts == []
    emit.dispatch(final("g1", "answer one"))
    emit.dispatch(stop("g1", status="completed"))
    assert root_inputs(exporter.get_finished_spans()) == ["one"]
    assert [s.name for s in by_kind(exporter, "TOOL")] == ["Shell"]


def test_lost_turn_found_after_newer_turn_is_gone(exporter, clock, monkeypatch):
    """The newer turn's stop takes its own events but has no time left to recover."""
    starts = []
    monkeypatch.setattr(emit, "_start_recovery", starts.append)
    emit.dispatch(prompt("g1", "one"))
    ask("g2", "two", "answer two")
    starts.clear()
    with monkeypatch.context() as m:
        m.setattr(emit, "_recover_lost", lambda *args: None)
        emit.dispatch(stop("g2", status="completed"))
    assert len(starts) == 1  # a worker waits out the quiet minute
    later(clock)
    other_stop()
    assert root_inputs(exporter.get_finished_spans()) == ["two", "one"]
    assert state.read_events(CID) == []


@pytest.mark.parametrize("second", ["Question", "Another question"])
def test_two_lost_turns_in_a_row_both_recovered(exporter, clock, isolated, second):
    """Out of usage, the user sends again and hits the limit again. No stop for either."""
    path = transcript(
        isolated / "t.jsonl", ("Question", "Partial one", True), (second, "Partial two", True)
    )
    for gid, text in (("g1", "Question"), ("g2", second)):
        emit.dispatch({**prompt(gid, text), "transcript_path": str(path)})
    os.utime(path, ns=(clock[0], clock[0]))
    later(clock)
    other_stop()
    assert root_inputs(exporter.get_finished_spans()) == ["Question", second]


@pytest.mark.parametrize("newer_stopped", [True, False])
def test_resent_prompt_keeps_lost_turn_apart(exporter, clock, isolated, newer_stopped):
    """The resend replaced the lost run's line, so the only match is the newer run's."""
    path = transcript(isolated / "t.jsonl", ("fix bug", "new answer", newer_stopped))
    emit.dispatch({**prompt("g1", "fix bug"), "transcript_path": str(path)})
    emit.dispatch(shell("g1"))
    emit.dispatch({**prompt("g2", "fix bug"), "transcript_path": str(path)})
    emit.dispatch(glob("g2"))
    os.utime(path, ns=(clock[0], clock[0]))
    if newer_stopped:
        emit.dispatch(final("g2", "new answer"))
        emit.dispatch(stop("g2", transcript_path=str(path), status="completed"))
    exporter.accepted.clear()
    later(clock, 50)
    if not newer_stopped:
        emit.dispatch(glob("g2"))  # still running
    later(clock, 50)
    other_stop()
    assert [s.name for s in by_kind(exporter, "TOOL")] == ["Shell"]
    assert "output.value" not in by_kind(exporter, "AGENT")[0].attributes


def test_recovered_turn_does_not_last_until_next_prompt(exporter, clock, isolated):
    path = transcript(isolated / "t.jsonl", ("one", "partial", True), ("two", "answer", True))
    emit.dispatch({**prompt("g1", "one"), "transcript_path": str(path)})
    emit.dispatch(shell("g1"))
    later(clock, 4 * 3600)
    emit.dispatch({**prompt("g2", "two"), "transcript_path": str(path)})
    emit.dispatch(final("g2", "answer"))
    os.utime(path, ns=(clock[0], clock[0]))
    emit.dispatch(stop("g2", transcript_path=str(path), status="completed"))
    later(clock)
    other_stop()
    lost = by_kind(exporter, "AGENT")[-1]
    assert lost.attributes["output.value"] == "partial"
    assert lost.end_time - lost.start_time < 10**9


def test_recovered_turn_retries_with_same_ids(exporter, clock):
    emit.dispatch(prompt("lost", "First question"))
    ask("next", "Second question", "Second answer")
    later(clock)
    exporter.answer = SpanExportResult.FAILURE
    emit.dispatch(stop("unrelated", conversation_id="other"))
    assert [r["key"] for r in state.list_pending()] == ["lost"]

    exporter.answer = SpanExportResult.SUCCESS
    emit.dispatch(stop("lost"))
    assert state.list_pending() == []
    first, second = exporter.attempts
    assert [s.context for s in first] == [s.context for s in second]


@pytest.mark.parametrize("ended", [True, False])
def test_worker_checks_lost_turn_without_stop(exporter, clock, worker_clock, isolated, ended):
    path = transcript(isolated / "lost.jsonl", ("Question", "Partial answer", ended))
    emit.dispatch({**prompt("lost", "Question"), "transcript_path": str(path)})
    os.utime(path, ns=(clock[0], clock[0]))

    emit.run_recovery()

    roots = by_kind(exporter, "AGENT")
    assert [s.attributes["input.value"] for s in roots] == (["Question"] if ended else [])
    assert worker_clock[:5] == [1, 2, 4, 8, 15]
    assert sum(worker_clock) <= 120


@pytest.mark.parametrize("ended", [True, False])
def test_worker_hands_over_turn_in_its_quiet_minute(
    exporter, clock, worker_clock, isolated, monkeypatch, ended
):
    """The turn ends 90s into the worker's two minutes, so its quiet minute outlasts it."""
    path = isolated / "t.jsonl"
    emit.dispatch({**prompt("lost", "Question"), "transcript_path": str(path)})
    starts = []
    monkeypatch.setattr(emit, "_start_recovery", starts.append)
    real_sleep = emit.time.sleep

    def turn_ends(delay):
        real_sleep(delay)
        if sum(worker_clock) >= 90 and not path.exists():
            transcript(path, ("Question", "Partial answer", ended))
            os.utime(path, ns=(clock[0], clock[0]))

    monkeypatch.setattr(emit.time, "sleep", turn_ends)
    emit.run_recovery()
    assert (exporter.attempts, len(starts)) == ([], int(ended))

    worker_clock.clear()
    emit.run_recovery()
    assert root_inputs(exporter.get_finished_spans()) == (["Question"] if ended else [])
    assert len(starts) == int(ended)  # nothing left, so no third worker


def test_failed_subagent_refresh_does_not_block_retries(exporter, clock, monkeypatch):
    exporter.answer = SpanExportResult.FAILURE
    for gid in ("bad", "ok"):
        emit.dispatch(prompt(gid, gid))
        emit.dispatch(stop(gid))
    rec = state.load_pending(CID, "bad")
    rec["subagent_wait"] = emit._subagent_wait("/t.jsonl", "bad", clock[0])
    state.replace_pending(CID, "bad", rec)

    def broken(*args):
        raise TypeError("malformed event")

    monkeypatch.setattr(emit, "attach_subagents", broken)
    exporter.answer = SpanExportResult.SUCCESS
    other_stop()
    assert sorted(root_inputs(exporter.get_finished_spans())) == ["bad", "ok"]


def test_worker_retries_pending_without_stop(exporter, clock, worker_clock, monkeypatch):
    emit.dispatch(prompt("retry", "Question"))
    exporter.answer = SpanExportResult.FAILURE
    emit.dispatch(stop("retry"))
    assert [r["key"] for r in state.list_pending()] == ["retry"]

    real_sleep = emit.time.sleep

    def collector_recovers(delay):
        exporter.answer = SpanExportResult.SUCCESS
        real_sleep(delay)

    monkeypatch.setattr(emit.time, "sleep", collector_recovers)
    emit.run_recovery()

    assert state.list_pending() == []
    assert len(exporter.attempts) == 3
    assert [[s.context for s in batch] for batch in exporter.attempts] == [
        [s.context for s in exporter.accepted]
    ] * 3


def test_worker_respects_active_worker(exporter, clock, worker_clock):
    emit.dispatch(prompt("lost", "First question"))
    ask("next", "Second question", "Second answer")
    later(clock)
    with emit._worker_lock(config.load_config()):
        emit.run_recovery()

    assert exporter.attempts == []
    assert worker_clock == []


def test_recording_starts_detached_worker(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(emit, "_start_recovery", REAL_START_RECOVERY)

    # A parent can wait for hours on a subagent, which is then the only one with events.
    emit.dispatch({**shell("child"), "parent_agent_id": "main"})
    emit.dispatch(prompt("main"))
    emit.dispatch(shell("main"))

    assert calls == [
        (
            (
                [
                    "sh",
                    "-c",
                    'uv run --quiet --script "$1" --recover || python3 "$1" --recover',
                    "sh",
                    HOOK_SCRIPT,
                ],
            ),
            {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "start_new_session": True,
            },
        )
    ]


def test_failed_stop_starts_worker(exporter, clock, monkeypatch):
    emit.dispatch(prompt("g1"))
    starts = []
    monkeypatch.setattr(
        emit,
        "_start_recovery",
        lambda cfg: starts.extend(
            r["key"] for r in state.list_pending() if r["dest"] == emit._dest(cfg)
        ),
    )
    exporter.answer = SpanExportResult.FAILURE
    emit.dispatch(stop("g1"))
    assert starts == ["g1"]


def test_thinking_follows_model_step(exporter, clock):
    emit.dispatch(prompt("g2"))
    emit.dispatch(hook("afterAgentThought", "g2", text="Inspect files", duration_ms=120))
    clock[0] += 100_000_000
    emit.dispatch(shell("g2"))
    emit.dispatch(glob("g2"))
    emit.dispatch(hook("afterAgentThought", "g2", text="Summarize results", duration_ms=40))
    emit.dispatch(hook("afterAgentThought", "other-turn", text="Unrelated thought"))
    emit.dispatch(final("g2"))
    emit.dispatch(stop("g2", transcript_path=str(FIXTURE)))

    assert [
        (s.attributes["cursor.thinking"], s.attributes["cursor.thinking.duration_ms"])
        for s in by_kind(exporter, "LLM")
    ] == [("Inspect files", 120), ("Summarize results", 40)]
    assert by_kind(exporter, "AGENT")[0].attributes["output.value"] == FINAL_TEXT


def test_thinking_is_bounded_in_fallback(exporter, clock, monkeypatch):
    monkeypatch.setenv("TRACEROOT_PLUGIN_MAX_CHARS", "60")
    emit.dispatch(prompt("g1", "Question"))
    text = "abcdefghij" * 100
    emit.dispatch(hook("afterAgentThought", "g1", text=text, duration_ms="invalid"))
    emit.dispatch(hook("afterAgentThought", "g1", text=["bad input"]))
    emit.dispatch(hook("afterAgentThought", "g1", text="A second thought"))
    emit.dispatch(stop("g1"))

    (llm,) = by_kind(exporter, "LLM")
    thinking = llm.attributes["cursor.thinking"]
    assert len(re.sub(r"\n…\[\d+ chars, middle elided\]…\n", "", thinking)) <= 60
    assert thinking.startswith("abcdefghij")
    assert thinking.endswith("A second thought")
    assert "cursor.thinking.duration_ms" not in llm.attributes


def test_fallback_turn_keeps_thinking_after_first_tool(exporter, clock):
    emit.dispatch(prompt("g1"))
    for text, tool_event in (("one", shell("g1")), ("two", glob("g1")), ("three", final("g1"))):
        emit.dispatch(hook("afterAgentThought", "g1", text=text))
        later(clock, 1)
        emit.dispatch(tool_event)
    emit.dispatch(stop("g1"))
    (llm,) = by_kind(exporter, "LLM")
    assert llm.attributes["cursor.thinking"] == "one\ntwo\nthree"


def export_with_host(monkeypatch, host):
    monkeypatch.setenv("TRACEROOT_PLUGIN_DEBUG", "1")
    monkeypatch.setenv("TRACEROOT_HOST_URL", host)
    return emit._export(config.load_config(), ["span"])


def debug_text():
    log = state.STATE_ROOT / "debug.log"
    return log.read_text() if log.exists() else ""


@pytest.mark.parametrize("host", ["http://traceroot.example.com", "HTTP://Traceroot.Example.COM"])
def test_plain_http_remote_host_warns_and_still_sends(host, exporter, monkeypatch):
    assert export_with_host(monkeypatch, host) is True

    assert len(exporter.attempts) == 1
    text = debug_text()
    assert "not https" in text
    assert "test-key" not in text
    assert "example.com" not in text


@pytest.mark.parametrize(
    "host",
    [
        "https://app.traceroot.ai",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
        "http://[bad",
    ],
)
def test_no_cleartext_warning_for_https_local_or_malformed_host(host, exporter, monkeypatch):
    assert export_with_host(monkeypatch, host) is True

    assert len(exporter.attempts) == 1
    assert "not https" not in debug_text()


def test_finished_turn_reads_parent_transcript_once_before_recovery(exporter, clock, monkeypatch):
    """Recovery may read it again later, so count the reads up to where recovery starts."""
    reads = []
    read_records = emit._t.read_records
    monkeypatch.setattr(emit._t, "read_records", lambda p: reads.append(p) or read_records(p))
    seen = []
    monkeypatch.setattr(emit, "_recover_lost", lambda *a, **k: seen.append(len(reads)))
    record_turn("g2")

    emit.dispatch(stop("g2", transcript_path=str(FIXTURE), status="completed", model="gpt-5"))

    assert seen == [1]
