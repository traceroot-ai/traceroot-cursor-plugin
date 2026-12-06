from traceroot_cursor import spans, transcript


def _turn(*calls):
    return transcript.Turn(
        index=0, user_text="", steps=[transcript.Step(text="", tool_calls=list(calls))]
    )


def test_match_by_input_works_when_events_arrive_out_of_order():
    shell_ev = {
        "event": "postToolUse",
        "ts_ns": 2,
        "tool_name": "Shell",
        "tool_input": {"command": "ls"},
    }
    glob_ev = {
        "event": "postToolUse",
        "ts_ns": 1,
        "tool_name": "Glob",
        "tool_input": {"glob_pattern": "*"},
    }
    turn = _turn(
        {"name": "Shell", "input": {"command": "ls"}},
        {"name": "Glob", "input": {"glob_pattern": "*"}},
    )
    out = spans.match_tool_events(turn, [glob_ev, shell_ev])
    assert out[(0, 0)] is shell_ev
    assert out[(0, 1)] is glob_ev


def test_match_falls_back_to_tool_name_when_input_differs():
    ev = {
        "event": "postToolUse",
        "ts_ns": 1,
        "tool_name": "Shell",
        "tool_input": {"command": "pwd"},
    }
    turn = _turn({"name": "Shell", "input": {"command": "ls"}})
    assert spans.match_tool_events(turn, [ev])[(0, 0)] is ev


def test_parallel_same_name_calls_with_unmatched_input_get_no_output():
    # b.py finished first, so end-time order is the reverse of call order.
    b_ev = {"event": "postToolUse", "ts_ns": 1, "tool_name": "Read", "tool_input": "b"}
    a_ev = {"event": "postToolUse", "ts_ns": 2, "tool_name": "Read", "tool_input": "a"}
    turn = _turn(
        {"name": "Read", "input": {"path": "a.py"}},
        {"name": "Read", "input": {"path": "b.py"}},
    )
    assert spans.match_tool_events(turn, [b_ev, a_ev]) == {}


def test_missing_input_does_not_count_as_a_match():
    no_input = {"event": "postToolUse", "ts_ns": 1, "tool_name": "Shell"}
    read_ev = {"event": "postToolUse", "ts_ns": 2, "tool_name": "Read"}
    turn = _turn({"name": "Read", "input": None}, {"name": "Shell", "input": None})
    out = spans.match_tool_events(turn, [no_input, read_ev])
    assert out[(0, 0)] is read_ev
    assert out[(0, 1)] is no_input


def test_match_falls_back_to_position_when_names_differ_but_counts_match():
    ev = {"event": "postToolUse", "ts_ns": 1, "tool_name": "Other", "tool_input": {"x": 1}}
    turn = _turn({"name": "Read", "input": {"path": "a"}})
    assert spans.match_tool_events(turn, [ev])[(0, 0)] is ev


def test_unmatched_shell_event_pairs_with_no_call():
    """Which of two Shell calls ran is unknown; the first must not take the output."""
    ev = {
        "event": "postToolUse",
        "ts_ns": 1,
        "tool_name": "Shell",
        "tool_input": {"command": "whoami"},
    }
    turn = _turn(
        {"name": "Shell", "input": {"command": "ls"}},
        {"name": "Shell", "input": {"command": "pwd"}},
    )

    assert spans.match_tool_events(turn, [ev]) == {}
