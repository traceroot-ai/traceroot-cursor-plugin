"""Subagent tracing, driven through emit.dispatch like Cursor drives the hooks.

A subagent's steps come from its own transcript file and its own hook events,
and join the parent's trace at the parent's stop. All text here is invented.
"""

import json
import os
from pathlib import Path

import pytest
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.trace import StatusCode

from traceroot_cursor import emit, state, subagents

MS = 1_000_000
SECOND = 1_000_000_000
CID = "p1"
TURN_PROMPT = "Plan the cleanup."
FINAL = "Cleanup plan is ready."
PROMPT_A = "Survey the billing folder and list its modules."
PROMPT_B = "Check the invoices folder for unused helpers."
PROMPT_C = "Read the reports folder and name its owners."
CHILD_ANSWER = "The billing folder holds three modules."
ENDED = {"type": "turn_ended", "status": "success"}


@pytest.fixture(autouse=True)
def _setup(isolated, exporter):
    return None


# ---------------------------------------------------------------------------
# Transcript and hook builders
# ---------------------------------------------------------------------------


def user_line(text):
    return {
        "role": "user",
        "message": {"content": [{"type": "text", "text": f"<user_query>\n{text}\n</user_query>"}]},
    }


def assistant_line(text="", calls=()):
    content = [{"type": "text", "text": text}] if text else []
    content += [{"type": "tool_use", "name": n, "input": i} for n, i in calls]
    return {"role": "assistant", "message": {"content": content}}


def task_input(prompt, **over):
    return {
        "description": "look around",
        "prompt": prompt,
        "subagent_type": "explore",
        "model": "",
        **over,
    }


def write_lines(path, records, mtime_ns):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))


def hook(name, cid, **fields):
    return {
        "hook_event_name": name,
        "conversation_id": cid,
        "generation_id": f"{cid}-gen",
        **fields,
    }


class Scene:
    """One parent conversation with its transcripts on disk and its recorded hooks."""

    def __init__(self, root, clock, cid=CID):
        self.root = root / "transcripts"
        self.clock = clock
        self.cid = cid
        self.path = self.root / cid / f"{cid}.jsonl"

    def child_path(self, child_id, home=None):
        return self.root / (home or self.cid) / "subagents" / f"{child_id}.jsonl"

    def begin(self, prompts=(), **task_over):
        """Submit the turn's prompt and write its transcript, with one Task call per prompt."""
        emit.dispatch(hook("beforeSubmitPrompt", self.cid, prompt=TURN_PROMPT))
        # Tool times are backdated by their duration; leave room before the prompt.
        self.clock[0] += SECOND
        calls = [("Task", task_input(p, **task_over)) for p in prompts]
        records = [user_line(TURN_PROMPT), assistant_line("", calls), assistant_line(FINAL), ENDED]
        write_lines(self.path, records, self.clock[0])

    def write_child(self, child_id, prompt, *, home=None, tasks=(), records=None, mtime=None):
        calls = [("Grep", {"pattern": child_id}), *[("Task", task_input(p)) for p in tasks]]
        default = [
            user_line(prompt),
            assistant_line("", calls),
            assistant_line(CHILD_ANSWER),
            ENDED,
        ]
        self.clock[0] += MS
        path = self.child_path(child_id, home)
        write_lines(path, records or default, self.clock[0] if mtime is None else mtime)
        return path

    def post_tool(self, cid, name, tool_input, use_id, output, duration):
        result = {"tool_use_id": use_id, "tool_output": output, "duration": duration}
        emit.dispatch(hook("postToolUse", cid, tool_name=name, tool_input=tool_input, **result))
        return self.clock[0]

    def child_tool(self, child_id, output, *, use_id=None):
        use_id = use_id or f"{child_id}-tool"
        return self.post_tool(child_id, "Grep", {"pattern": child_id}, use_id, output, 30)

    def child_stop(self, child_id, prompt, call_id, *, owner=None, home=None, **over):
        fields = {
            "subagent_id": call_id,
            "child_conversation_id": child_id,
            "subagent_type": "explore",
            "model": "gpt-5-fast",
            "status": "completed",
            "task": prompt,
            "summary": f"{child_id} summary",
            "duration_ms": 400,
            "agent_transcript_path": str(self.child_path(child_id, home)),
            **over,
        }
        emit.dispatch(hook("subagentStop", owner or self.cid, **fields))
        return self.clock[0]

    def task_done(self, call_id, prompt, output):
        return self.post_tool(self.cid, "Task", task_input(prompt), call_id, output, 100)

    def spawn(self, child_id, prompt, call_id, *, stop=True, post=True, tool_out=None, **over):
        """A child that ran one Grep, then its subagentStop and the Task's postToolUse."""
        self.write_child(child_id, prompt)
        times = {"tool": self.child_tool(child_id, tool_out or f"{child_id} hits")}
        if stop:
            times["stop"] = self.child_stop(child_id, prompt, call_id, **over)
        if post:
            times["post"] = self.task_done(call_id, prompt, f"{child_id} task output")
        return times

    def stop(self, **over):
        payload = {"transcript_path": str(self.path), "status": "completed", "model": "gpt-5"}
        emit.dispatch(hook("stop", self.cid, **{**payload, **over}))


@pytest.fixture
def scene(isolated, clock):
    return Scene(isolated, clock)


# ---------------------------------------------------------------------------
# Reading the sent spans
# ---------------------------------------------------------------------------

TURN = ("Cursor Turn", "AGENT", None)
PARENT_LLM = ("gpt-5", "LLM", "Cursor Turn")
TASK = ("Task", "TOOL", "gpt-5")
SUB = ("Cursor Subagent", "AGENT", "Task")
CHILD_LLM = ("gpt-5-fast", "LLM", "Cursor Subagent")
CHILD_TOOL = ("Grep", "TOOL", "gpt-5-fast")


def expect(*rows):
    return sorted(rows, key=repr)


def parent_only(tasks):
    return expect(TURN, PARENT_LLM, PARENT_LLM, *[TASK] * tasks)


SINGLE = expect(TURN, PARENT_LLM, PARENT_LLM, TASK, SUB, CHILD_LLM, CHILD_LLM, CHILD_TOOL)


def by_id(exp):
    return {s.context.span_id: s for s in exp.get_finished_spans()}


def tree(exp):
    spans = by_id(exp)
    rows = [
        (
            s.name,
            s.attributes["openinference.span.kind"],
            spans[s.parent.span_id].name if s.parent else None,
        )
        for s in spans.values()
    ]
    return sorted(rows, key=repr)


def named(exp, name):
    return [s for s in exp.get_finished_spans() if s.name == name]


def only(exp, name):
    (span,) = named(exp, name)
    return span


def roots(exp):
    return [s.name for s in exp.get_finished_spans() if s.parent is None]


def enclosing_subagent(exp, span):
    spans = by_id(exp)
    while span.parent is not None:
        span = spans[span.parent.span_id]
        if span.name == "Cursor Subagent":
            return span
    return None


def subagent_parents(exp):
    """Subagent id -> id of the subagent it runs inside, or "turn" for the top level."""
    out = {}
    for sub in named(exp, "Cursor Subagent"):
        up = enclosing_subagent(exp, sub)
        out[sub.attributes["cursor.subagent.id"]] = (
            up.attributes["cursor.subagent.id"] if up else "turn"
        )
    return out


def task_attr(exp, key):
    """Subagent id -> attribute of the Task span it hangs on."""
    spans = by_id(exp)
    return {
        sub.attributes["cursor.subagent.id"]: spans[sub.parent.span_id].attributes[key]
        for sub in named(exp, "Cursor Subagent")
    }


@pytest.fixture
def one(scene, exporter):
    """A parent whose single Task ran a child with one Grep and a final answer."""
    scene.begin([PROMPT_A])
    times = scene.spawn("c1", PROMPT_A, "call-1", tool_out="3 hits")
    scene.stop()
    return times


# ---------------------------------------------------------------------------
# Tree and attributes
# ---------------------------------------------------------------------------


def test_tree_nests_child_under_task(exporter, one):
    """The child's steps must sit under the Task call that started it."""
    assert tree(exporter) == SINGLE


@pytest.mark.parametrize("post", [True, False], ids=["with-post", "without-post"])
def test_wrapped_task_call_nests_child(scene, exporter, post):
    """Cursor can wrap the Task call in the transcript, while its hooks still say Task."""
    scene.begin([PROMPT_A])
    wrapped = {"namespace": "cursor", "toolName": "Task", "arguments": task_input(PROMPT_A)}
    lookup = {"namespace": "cursor", "toolName": "Task"}
    records = [
        user_line(TURN_PROMPT),
        assistant_line("", [("GetDynamicTools", lookup)]),
        assistant_line("", [("CallDynamicTool", wrapped)]),
        assistant_line(FINAL),
        ENDED,
    ]
    write_lines(scene.path, records, scene.clock[0])
    scene.spawn("c1", PROMPT_A, "call-1", post=post)
    scene.stop()

    assert tree(exporter) == expect(*SINGLE, PARENT_LLM, ("GetDynamicTools", "TOOL", "gpt-5"))
    output = "c1 task output" if post else "c1 summary"
    assert only(exporter, "Task").attributes["output.value"] == output


def test_all_spans_share_one_trace(exporter, one):
    """A split trace would show the subagent as an unrelated run."""
    assert len({s.context.trace_id for s in exporter.get_finished_spans()}) == 1


def test_child_span_input_and_output(exporter, one):
    """The subagent span shows what it was asked and what it answered."""
    attrs = only(exporter, "Cursor Subagent").attributes

    assert (attrs["input.value"], attrs["output.value"]) == (PROMPT_A, CHILD_ANSWER)


def test_child_span_identity(exporter, one):
    """The id, type and status let a user filter subagent runs."""
    attrs = only(exporter, "Cursor Subagent").attributes

    assert {k: v for k, v in attrs.items() if k.startswith("cursor.")} == {
        "cursor.subagent.id": "c1",
        "cursor.subagent.type": "explore",
        "cursor.subagent.status": "completed",
    }


def test_child_session_is_parent_conversation(exporter, one):
    """The subagent has its own conversation id, but the session is the parent's."""
    assert only(exporter, "Cursor Subagent").attributes["session.id"] == CID


def test_child_span_has_no_turn_tag(exporter, one):
    """tag.cursor marks a top-level turn; a subagent must not carry it."""
    assert "tag.cursor" not in only(exporter, "Cursor Subagent").attributes


def test_child_tool_has_output_and_call_id(exporter, one):
    attrs = only(exporter, "Grep").attributes

    assert {k: attrs[k] for k in ("output.value", "gen_ai.tool.call.id")} == {
        "output.value": "3 hits",
        "gen_ai.tool.call.id": "c1-tool",
    }


def test_child_tool_times_follow_duration(exporter, one):
    """The hook fires when the tool ends, so the start is backdated by its duration."""
    grep = only(exporter, "Grep")

    assert (grep.start_time, grep.end_time) == (one["tool"] - 30 * MS, one["tool"])


def test_child_span_runs_from_task_start_to_its_stop(exporter, one):
    """The Task's hook fires after the child ended, so the child ends at its own stop."""
    sub = only(exporter, "Cursor Subagent")

    assert (sub.start_time, sub.end_time) == (one["post"] - 100 * MS, one["stop"])


# ---------------------------------------------------------------------------
# Several subagents in one turn
# ---------------------------------------------------------------------------


def test_parallel_subagents_keep_own_call(scene, exporter):
    """Finishing in reverse order must not swap which Task call owns which child."""
    scene.begin([PROMPT_A, PROMPT_B])
    scene.write_child("c-a", PROMPT_A)
    scene.write_child("c-b", PROMPT_B)
    scene.child_tool("c-a", "a hits")
    scene.child_tool("c-b", "b hits")
    scene.child_stop("c-b", PROMPT_B, "call-b")
    scene.child_stop("c-a", PROMPT_A, "call-a")
    scene.task_done("call-b", PROMPT_B, "b out")
    scene.task_done("call-a", PROMPT_A, "a out")
    scene.stop()

    assert task_attr(exporter, "gen_ai.tool.call.id") == {"c-a": "call-a", "c-b": "call-b"}


def test_same_prompt_subagents_pair_in_finish_order(scene, exporter):
    """Two calls with one prompt cannot be told apart, so the first to finish gets the first call."""
    scene.begin([PROMPT_A, PROMPT_A])
    scene.write_child("c-z", PROMPT_A)
    scene.write_child("c-a", PROMPT_A)
    scene.child_tool("c-z", "z hits")
    scene.child_stop("c-z", PROMPT_A, "call-1")
    scene.task_done("call-1", PROMPT_A, "first out")
    scene.child_tool("c-a", "a hits")
    scene.child_stop("c-a", PROMPT_A, "call-2")
    scene.task_done("call-2", PROMPT_A, "second out")
    scene.stop()

    assert task_attr(exporter, "output.value") == {"c-z": "first out", "c-a": "second out"}


def test_same_prompt_with_one_child_attaches_none(scene, exporter):
    """With two equal calls and one child, a guess would show the wrong call's steps."""
    scene.begin([PROMPT_A, PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1")
    scene.stop()

    assert tree(exporter) == expect(TURN, PARENT_LLM, PARENT_LLM, TASK, TASK)


# ---------------------------------------------------------------------------
# Task call data the child supplies
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stop", "summary", "expected"),
    [
        (True, "Billing has three modules.", "Billing has three modules."),
        (False, "", CHILD_ANSWER),
    ],
    ids=["stop-summary", "child-answer"],
)
def test_task_without_post_takes_output(scene, exporter, stop, summary, expected):
    scene.begin([PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1", post=False, stop=stop, summary=summary)
    scene.stop()

    assert only(exporter, "Task").attributes["output.value"] == expected


@pytest.mark.parametrize(
    ("timed_event", "duration_ms"),
    [("stop", 400), ("tool", 30)],
    ids=["stop-time", "child-tool-time"],
)
def test_task_without_post_takes_times(scene, exporter, timed_event, duration_ms):
    """Use stop-event timing when available, otherwise the child tool event."""
    scene.begin([PROMPT_A])
    times = scene.spawn("c1", PROMPT_A, "call-1", post=False, stop=timed_event == "stop")
    scene.stop()
    task = only(exporter, "Task")

    end = times[timed_event]
    assert (task.start_time, task.end_time) == (end - duration_ms * MS, end)


@pytest.fixture
def errored(scene, exporter):
    scene.begin([PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1", post=False, status="error", summary="Could not read it.")
    scene.stop()


def test_error_status_marks_child_span(exporter, errored):
    status = only(exporter, "Cursor Subagent").status

    assert (status.status_code, status.description) == (
        StatusCode.ERROR,
        "Cursor Subagent ended with status=error",
    )


def test_error_status_marks_task_span_without_post(exporter, errored):
    status = only(exporter, "Task").status

    assert (status.status_code, status.description) == (StatusCode.ERROR, "Could not read it.")


def test_error_without_summary_or_answer_shows_message(scene, exporter):
    """A child that died before it answered leaves only the hook's error message."""
    scene.begin([PROMPT_A])
    scene.write_child("c1", PROMPT_A, records=[user_line(PROMPT_A)])
    scene.child_stop(
        "c1", PROMPT_A, "call-1", status="error", summary="", error_message="Model unavailable."
    )
    scene.stop()

    assert only(exporter, "Task").status.description == "Model unavailable."


@pytest.mark.parametrize(
    ("stop_model", "expected"),
    [("gpt-5-fast", "gpt-5-fast"), ("unknown", "gpt-5"), ("", "gpt-5"), ("inherit", "gpt-5")],
    ids=["named", "unknown", "empty", "inherit"],
)
def test_child_model_name(scene, exporter, stop_model, expected):
    """A child that did not pick a model ran on the parent's."""
    scene.begin([PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1", model=stop_model)
    scene.stop()
    spans = by_id(exporter)
    llms = [
        s.name
        for s in exporter.get_finished_spans()
        if s.attributes["openinference.span.kind"] == "LLM"
        and spans[s.parent.span_id].name == "Cursor Subagent"
    ]

    assert llms == [expected, expected]


def test_child_model_falls_back_to_task_input(scene, exporter):
    """With no model on the stop event, the model the Task call asked for is the best guess."""
    scene.begin([PROMPT_A], model="gpt-5-mini")
    scene.write_child("c1", PROMPT_A)
    scene.child_tool("c1", "hits")
    scene.child_stop("c1", PROMPT_A, "call-1", model=None)
    scene.stop()
    llm_names = {s.name for s in exporter.get_finished_spans() if s.name.startswith("gpt-5-")}

    assert llm_names == {"gpt-5-mini"}


# ---------------------------------------------------------------------------
# A stop fired inside a subagent
# ---------------------------------------------------------------------------


@pytest.fixture(params=["folder", "parent_id"])
def inner_stop(request, scene):
    """The two ways a stop inside a subagent can show itself."""

    def make(child_id):
        if request.param == "folder":
            path = str(scene.child_path(child_id))
            return hook("stop", child_id, transcript_path=path, status="completed")
        return hook("stop", child_id, parent_agent_id=scene.cid)

    return make


@pytest.fixture
def waiting(scene, exporter):
    scene.begin([PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1")


def test_subagent_stop_sends_nothing(exporter, waiting, inner_stop):
    emit.dispatch(inner_stop("c1"))

    assert (exporter.attempts, state.list_pending()) == ([], [])


def test_subagent_stop_keeps_its_events(waiting, inner_stop):
    before = state.read_events("c1")

    emit.dispatch(inner_stop("c1"))

    assert state.read_events("c1") == before


def test_parent_stop_after_subagent_stop_includes_child(scene, exporter, waiting, inner_stop):
    emit.dispatch(inner_stop("c1"))
    scene.stop()

    assert tree(exporter) == SINGLE


def test_stop_with_parent_id_on_top_level_transcript_is_sent(scene, exporter):
    """A top-level transcript is the turn itself, whatever else the payload carries."""
    scene.begin()
    write_lines(scene.path, [user_line(TURN_PROMPT), assistant_line(FINAL), ENDED], scene.clock[0])
    scene.stop(parent_agent_id="someone")

    assert roots(exporter) == ["Cursor Turn"]


# ---------------------------------------------------------------------------
# Nesting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("home", ["c1", None], ids=["child-folder", "top-folder"])
def test_grandchild_nests_under_child(scene, exporter, home):
    """Cursor may file a grandchild's transcript under its parent or under the top one."""
    scene.begin([PROMPT_A])
    scene.write_child("c1", PROMPT_A, tasks=[PROMPT_B])
    scene.write_child("g1", PROMPT_B, home=home)
    scene.child_tool("g1", "grand hits")
    scene.child_stop("g1", PROMPT_B, "call-2", owner="c1", home=home)
    scene.child_tool("c1", "child hits")
    scene.child_stop("c1", PROMPT_A, "call-1")
    scene.stop()

    assert subagent_parents(exporter) == {"c1": "turn", "g1": "c1"}


def test_grandchild_with_same_prompt_is_not_its_own_parent(scene, exporter):
    """A child can pass its prompt on as is; its own run must not match that call."""
    scene.begin([PROMPT_A])
    scene.write_child("c1", PROMPT_A, tasks=[PROMPT_A])
    scene.write_child("g1", PROMPT_A)
    scene.child_stop("g1", PROMPT_A, "call-2", owner="c1")
    # Cursor writes the child's last line after its own subagent is done.
    scene.write_child("c1", PROMPT_A, tasks=[PROMPT_A])
    scene.child_stop("c1", PROMPT_A, "call-1")
    scene.stop()

    assert subagent_parents(exporter) == {"c1": "turn", "g1": "c1"}


def chain(scene, length):
    """c1 starts c2, which starts c3, up to length; stops are filed under each one's parent."""
    prompts = [f"Check folder {i + 1} for unused helpers." for i in range(length)]
    scene.begin([prompts[0]])
    for i in range(length):
        later = prompts[i + 1 : i + 2] if i + 1 < length else []
        scene.write_child(f"c{i + 1}", prompts[i], tasks=later)
    for i in reversed(range(length)):
        scene.child_tool(f"c{i + 1}", "hits")
        owner = f"c{i}" if i else None
        scene.child_stop(f"c{i + 1}", prompts[i], f"call-{i + 1}", owner=owner)
    scene.stop()


def test_nesting_stops_at_max_depth(scene, exporter, monkeypatch):
    """A runaway chain of subagents must not grow the trace without end."""
    monkeypatch.setattr(subagents, "MAX_DEPTH", 2)
    chain(scene, 3)

    assert subagent_parents(exporter) == {"c1": "turn", "c2": "c1"}


def test_nesting_over_max_depth_still_sends_parent(scene, exporter, monkeypatch):
    monkeypatch.setattr(subagents, "MAX_DEPTH", 2)
    chain(scene, 3)

    assert roots(exporter) == ["Cursor Turn"]


def test_each_subagent_file_is_read_once(scene, exporter, monkeypatch):
    """Every parent looks in the shared folder, so rereading it would outlast the stop hook."""
    reads = []
    read_records = subagents._t.read_records
    monkeypatch.setattr(
        subagents._t, "read_records", lambda p: reads.append(Path(p).stem) or read_records(p)
    )
    chain(scene, 6)

    assert len(subagent_parents(exporter)) == 6
    assert sorted(r for r in reads if r.startswith("c") and r[1:].isdigit()) == [
        f"c{i}" for i in range(1, 7)
    ]


def test_deepest_allowed_chain_is_sent_whole(scene, exporter):
    """Every level adds recursion to the build and to the stored JSON."""
    chain(scene, subagents.MAX_DEPTH)

    assert len(subagent_parents(exporter)) == subagents.MAX_DEPTH
    assert roots(exporter) == ["Cursor Turn"]


# ---------------------------------------------------------------------------
# Subagents that cannot be read
# ---------------------------------------------------------------------------


def test_missing_subagents_folder_sends_parent(scene, exporter):
    scene.begin([PROMPT_A])
    scene.task_done("call-1", PROMPT_A, "out")
    scene.stop()

    assert tree(exporter) == parent_only(1)


def test_half_written_child_line_is_skipped(scene, exporter):
    """Cursor can still be writing the child's last line when the parent stops."""
    scene.begin([PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1")
    with open(scene.child_path("c1"), "a", encoding="utf-8") as fh:
        fh.write('{"role": "assist')
    scene.stop()

    assert tree(exporter) == SINGLE


@pytest.fixture
def hostile(scene, exporter):
    """A child file that makes the parser raise, next to a healthy sibling."""
    scene.begin([PROMPT_A, PROMPT_B])
    scene.write_child("c-bad", PROMPT_A, records=[{"role": "user", "message": ["x"]}])
    scene.spawn("c-ok", PROMPT_B, "call-2")
    scene.stop()


def test_hostile_child_file_keeps_healthy_sibling(exporter, hostile):
    assert subagent_parents(exporter) == {"c-ok": "turn"}


def test_hostile_child_file_still_sends_parent(exporter, hostile):
    assert roots(exporter) == ["Cursor Turn"]


def test_old_turn_subagent_is_not_reused(scene, exporter):
    """A file from before this turn answered an earlier prompt that happened to be the same."""
    scene.begin([PROMPT_A])
    scene.write_child("c-old", PROMPT_A, mtime=scene.clock[0] - 3600 * SECOND)
    scene.task_done("call-1", PROMPT_A, "out")
    scene.stop()

    assert tree(exporter) == parent_only(1)


def test_other_conversation_subagent_is_not_attached(isolated, clock, exporter):
    """A child with the same prompt in another conversation's folder is not ours."""
    mine, other = Scene(isolated, clock, "p1"), Scene(isolated, clock, "p2")
    mine.begin([PROMPT_A])
    other.write_child("x1", PROMPT_A)
    other.child_tool("x1", "x hits")
    other.child_stop("x1", PROMPT_A, "call-9")
    mine.stop()

    assert tree(exporter) == parent_only(1)


# ---------------------------------------------------------------------------
# Token counts: the parent's total does not include its subagents
# ---------------------------------------------------------------------------


def llm_tokens(exp, model):
    """(input, output) of each LLM span of one model, in start order."""
    spans = sorted(named(exp, model), key=lambda s: s.start_time)
    keys = ("llm.token_count.prompt", "llm.token_count.completion")
    return [tuple(s.attributes.get(k) for k in keys) for s in spans]


@pytest.mark.parametrize(
    ("parent", "child", "expected"),
    [
        ((1000, 50), (300, 20), ([(0, 0), (1000, 50)], [(0, 0), (300, 20)])),
        ((1000, 50), None, ([(0, 0), (1000, 50)], [(None, None)] * 2)),
        (None, (300, 20), ([(None, None)] * 2, [(0, 0), (300, 20)])),
    ],
    ids=["both", "parent-only", "child-only"],
)
def test_parent_and_child_keep_own_tokens(scene, exporter, parent, child, expected):
    """Each run reports its own total. One without counts never borrows the other's."""

    def counts(pair):
        return dict(zip(("input_tokens", "output_tokens"), pair)) if pair else {}

    scene.begin([PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1", **counts(child))
    scene.stop(**counts(parent))

    assert (llm_tokens(exporter, "gpt-5"), llm_tokens(exporter, "gpt-5-fast")) == expected


# ---------------------------------------------------------------------------
# Failed sends, stored turns, leftover events
# ---------------------------------------------------------------------------


@pytest.fixture
def failed(scene, exporter):
    """A turn with a subagent whose first send failed, so it is stored pending."""
    scene.begin([PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1")
    exporter.answer = SpanExportResult.FAILURE
    scene.stop()
    exporter.answer = SpanExportResult.SUCCESS


def retry():
    emit.dispatch(hook("stop", "other"))


@pytest.fixture
def retry_after_child_file_deleted(scene, failed):
    scene.child_path("c1").unlink()
    retry()


def span_ids(spans):
    return [(s.context.trace_id, s.context.span_id) for s in spans]


def test_retry_resends_same_span_ids(exporter, retry_after_child_file_deleted):
    assert span_ids(exporter.attempts[1]) == span_ids(exporter.attempts[0])


def test_retry_keeps_child_tree_after_file_deleted(exporter, retry_after_child_file_deleted):
    assert tree(exporter) == SINGLE


def test_old_pending_turn_without_subagent_still_sends(exporter, failed):
    """Turns stored before subagents existed have no "subagent" key on their calls."""
    (rec,) = state.list_pending()
    removed = [
        call.pop("subagent", None) for step in rec["turn"]["steps"] for call in step["tool_calls"]
    ]
    assert any(removed)
    with state.conversation_lock(CID):
        state.drop_pending(CID, rec["key"])
        state.save_pending(CID, rec["key"], rec)

    retry()

    assert tree(exporter) == parent_only(1)


def test_sent_turn_clears_child_events(scene, exporter, one):
    assert state.read_events("c1") == []


def test_child_event_after_its_stop_remains(scene, exporter):
    """An event the child records after its own stop is not part of the sent run."""
    scene.begin([PROMPT_A])
    scene.spawn("c1", PROMPT_A, "call-1")
    scene.child_tool("c1", "late hits")
    scene.stop()

    assert [e["tool_output"] for e in state.read_events("c1")] == ["late hits"]


def test_resumed_subagent_runs_keep_own_tool_events(scene, exporter):
    """One child file holds both runs; the same tool input must not mix their outputs."""
    scene.begin([PROMPT_A, PROMPT_B])
    grep = [("Grep", {"pattern": "c1"})]
    records = [
        user_line(PROMPT_A),
        assistant_line("", grep),
        assistant_line("First answer."),
        ENDED,
        user_line(PROMPT_B),
        assistant_line("", grep),
        assistant_line("Second answer."),
        ENDED,
    ]
    scene.write_child("c1", PROMPT_A, records=records)
    scene.child_tool("c1", "first run hits", use_id="t-1")
    scene.child_stop("c1", PROMPT_A, "call-1")
    scene.child_tool("c1", "second run hits", use_id="t-2")
    scene.child_stop("c1", PROMPT_B, "call-2")
    scene.stop()
    out = {
        enclosing_subagent(exporter, g).attributes["input.value"]: g.attributes["output.value"]
        for g in named(exporter, "Grep")
    }

    assert out == {PROMPT_A: "first run hits", PROMPT_B: "second run hits"}


def test_subagent_resumed_from_older_turn_keeps_its_stop(scene, exporter):
    """The file starts with an older turn's run, which must not take this run's stop."""
    scene.begin([PROMPT_B])
    old_run = [user_line(PROMPT_A), assistant_line("Old answer."), ENDED]
    new_run = [user_line(PROMPT_B), assistant_line("New answer."), ENDED]
    scene.write_child("c1", PROMPT_B, records=old_run + new_run)
    scene.child_stop("c1", PROMPT_B, "call-1")
    scene.stop()
    attrs = only(exporter, "Cursor Subagent").attributes

    assert (attrs["output.value"], attrs["cursor.subagent.status"]) == ("New answer.", "completed")


# ---------------------------------------------------------------------------
# Recording the subagentStop hook
# ---------------------------------------------------------------------------


def test_subagent_stop_cuts_long_fields(monkeypatch):
    monkeypatch.setenv("TRACEROOT_PLUGIN_MAX_CHARS", "100")

    emit.dispatch(hook("subagentStop", CID, summary="s" * 500, task="t" * 500))
    (event,) = state.read_events(CID)

    assert (event["summary"], event["task"]) == (
        f"{'s' * 50}\n…[500 chars, middle elided]…\n{'s' * 50}",
        f"{'t' * 50}\n…[500 chars, middle elided]…\n{'t' * 50}",
    )


def test_subagent_stop_stores_only_known_fields(clock):
    """The payload carries the user's email and more; none of it belongs in saved events."""
    emit.dispatch(
        hook(
            "subagentStop",
            CID,
            subagent_id="call-1",
            child_conversation_id="c1",
            agent_transcript_path=None,
            subagent_type="explore",
            model="gpt-5-fast",
            status="completed",
            task="Look.",
            summary="Done.",
            duration_ms=400,
            input_tokens=300,
            output_tokens=20,
            cache_read_tokens=100,
            cache_write_tokens=0,
            reasoning_tokens=5,
            user_email="someone@example.com",
            cursor_version="9.9",
        )
    )

    assert state.read_events(CID) == [
        {
            "event": "subagentStop",
            "ts_ns": clock[0],
            "generation_id": f"{CID}-gen",
            "subagent_id": "call-1",
            "child_conversation_id": "c1",
            "agent_transcript_path": None,
            "subagent_type": "explore",
            "model": "gpt-5-fast",
            "status": "completed",
            "task": "Look.",
            "summary": "Done.",
            "duration_ms": 400,
            "input_tokens": 300,
            "output_tokens": 20,
            "cache_read_tokens": 100,
            "cache_write_tokens": 0,
            "reasoning_tokens": 5,
        }
    ]


@pytest.mark.parametrize("child_started", [True, False])
def test_background_child_finishes_after_parent(scene, exporter, worker_clock, child_started):
    scene.begin([PROMPT_A], run_in_background=True)
    if child_started:
        scene.write_child("c1", PROMPT_A, records=[user_line(PROMPT_A)])
    scene.post_tool(
        scene.cid, "Task", task_input(PROMPT_A, run_in_background=True), "call-1", "Started", 100
    )
    scene.stop()
    assert exporter.attempts == []
    assert [r["key"] for r in state.list_pending()] == ["p1-gen"]

    scene.write_child("c1", PROMPT_A)
    scene.child_tool("c1", "late search output")
    finished = scene.child_stop(
        "c1",
        PROMPT_A,
        "call-1",
        owner="c1",
        parent_agent_id=scene.cid,
        generation_id=f"{scene.cid}-gen",
    )
    emit.run_recovery()

    (child,) = named(exporter, "Cursor Subagent")
    (root,) = named(exporter, "Cursor Turn")
    (task,) = named(exporter, "Task")
    assert child.attributes["output.value"] == CHILD_ANSWER
    assert named(exporter, "Grep")[0].attributes["output.value"] == "late search output"
    assert root.end_time == task.end_time == child.end_time == finished
    assert child.parent.span_id == task.context.span_id
    scene.stop()
    assert len(exporter.attempts) == 1


@pytest.mark.parametrize("child_started", [True, False])
def test_background_wait_expires_with_available_steps(scene, exporter, clock, child_started):
    scene.begin([PROMPT_A], run_in_background=True)
    if child_started:
        scene.write_child(
            "c1", PROMPT_A, records=[user_line(PROMPT_A), assistant_line("Partial result")]
        )
    scene.stop()
    assert exporter.attempts == []

    clock[0] += emit._SUBAGENT_WAIT_NS
    emit.dispatch(hook("stop", "separate-chat"))
    if child_started:  # it was seen at work, so it gets longer
        assert exporter.attempts == []
        clock[0] += emit._BACKGROUND_QUIET_NS
        emit.dispatch(hook("stop", "separate-chat"))

    assert len(named(exporter, "Cursor Turn")) == 1
    assert [s.attributes["output.value"] for s in named(exporter, "Cursor Subagent")] == (
        ["Partial result"] if child_started else []
    )
    assert state.list_pending() == []


def test_background_retry_uses_frozen_child(scene, exporter):
    scene.begin([PROMPT_A], run_in_background=True)
    scene.stop()
    scene.write_child("c1", PROMPT_A)
    scene.child_stop("c1", PROMPT_A, "call-1")
    exporter.answer = SpanExportResult.FAILURE
    emit.dispatch(hook("stop", "separate-chat"))
    (before,) = state.list_pending()
    assert "subagent_wait" not in before

    scene.child_path("c1").unlink()
    exporter.answer = SpanExportResult.SUCCESS
    emit.dispatch(hook("stop", "separate-chat"))
    first, second = exporter.attempts
    assert [s.context for s in first] == [s.context for s in second]
    assert named(exporter, "Cursor Subagent")[0].attributes["output.value"] == CHILD_ANSWER


def test_expiring_worker_hands_off_child_wait(scene, exporter, worker_clock, monkeypatch):
    scene.begin([PROMPT_A], run_in_background=True)
    scene.stop()
    starts = []

    def start(cfg):
        with emit._worker_lock(cfg) as acquired:
            assert acquired
            starts.extend(r["key"] for r in state.list_pending())

    monkeypatch.setattr(emit, "_start_recovery", start)
    monkeypatch.setattr(emit, "_WORKER_BUDGET_S", 10)
    emit.run_recovery()

    assert starts == ["p1-gen"]
    assert exporter.attempts == []


# ---------------------------------------------------------------------------
# Child state and background detection
# ---------------------------------------------------------------------------


def test_is_over_grok_child_still_running():
    """A live Grok child has a truthy stop status dict, so "over" must win."""
    child = {"over": False, "stop": {"status": ""}, "turn": {"ended": False}}

    assert subagents.is_over(child) is False


def test_is_over_grok_child_finished():
    assert subagents.is_over({"over": True, "stop": {}, "turn": {"ended": False}}) is True


@pytest.mark.parametrize(
    "child",
    [
        {"stop": {"status": "completed"}, "turn": {"ended": False}},
        {"stop": {}, "turn": {"ended": True}},
    ],
    ids=["stop-event", "ended-turn"],
)
def test_is_over_cursor_child_keeps_old_behavior(child):
    assert subagents.is_over(child) is True


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ({"name": "Task", "input": {"run_in_background": True}}, True),
        ({"name": "Task", "input": {}}, False),
        ({"name": "spawn_subagent", "input": {}}, True),
        ({"name": "spawn_subagent", "input": {"run_in_background": False}}, False),
    ],
    ids=["task-background", "task-foreground", "spawn-default", "spawn-foreground"],
)
def test_is_background(call, expected):
    assert subagents.is_background(call) is expected
