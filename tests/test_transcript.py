from pathlib import Path

import pytest

from traceroot_cursor import transcript

FIXTURE = Path(__file__).parent / "fixtures" / "two-turn" / "transcript.jsonl"


def test_last_turn_is_the_second_user_turn():
    turn = transcript.all_turns(transcript.read_records(str(FIXTURE)))[-1]
    assert turn.index == 1
    assert turn.user_text == "Run it and list the folder."
    assert turn.ended is True


def test_last_turn_drops_redacted_text_and_keeps_tool_order():
    turn = transcript.all_turns(transcript.read_records(str(FIXTURE)))[-1]
    assert len(turn.steps) == 2
    assert turn.steps[0].text == ""
    assert [c["name"] for c in turn.steps[0].tool_calls] == ["Shell", "Glob"]


def test_half_written_last_line_is_skipped(tmp_path):
    path = tmp_path / "transcript.jsonl"
    path.write_text(FIXTURE.read_text() + '{"role": "assist')
    records = transcript.read_records(str(path))
    assert len(records) == 8
    assert len(transcript.all_turns(records)[-1].steps) == 2


def test_no_user_lines_gives_no_turn():
    records = [{"role": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}]
    assert transcript.all_turns(records) == []


def test_half_written_character_is_skipped(tmp_path):
    """Cursor can be halfway through an emoji when stop reads the file."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(FIXTURE.read_bytes() + '{"role": "assistant", "x": "👋'.encode()[:-1])
    assert len(transcript.read_records(str(path))) == 8


def test_non_string_tool_name_becomes_string():
    """A transcript with a number as tool name must not put a number in a span name."""
    records = [
        {"role": "user", "message": {"content": "<user_query>go</user_query>"}},
        {
            "role": "assistant",
            "message": {"content": [{"type": "tool_use", "name": 42, "input": {}}]},
        },
    ]

    turn = transcript.all_turns(records)[0]

    assert turn.steps[0].tool_calls == [{"name": "42", "input": {}}]


def test_message_that_is_not_an_object_is_empty():
    """One odd line must not cost the whole turn."""
    records = [
        {"role": "user", "message": {"content": "go"}},
        {"role": "assistant", "message": ["x"]},
    ]

    assert transcript.all_turns(records) == [transcript.Turn(0, "go", [transcript.Step("")])]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            {"namespace": "cursor", "toolName": "WebFetch", "arguments": {"url": "https://a.test"}},
            {"name": "WebFetch", "input": {"url": "https://a.test"}},
        ),
        ({"toolName": "Task"}, {"name": "CallDynamicTool", "input": {"toolName": "Task"}}),
        ({"arguments": {}}, {"name": "CallDynamicTool", "input": {"arguments": {}}}),
        ("cut off", {"name": "CallDynamicTool", "input": "cut off"}),
    ],
    ids=["wrapped", "no-arguments", "no-tool-name", "not-an-object"],
)
def test_wrapped_tool_call(args, expected):
    """A wrapped call shows as the real tool; one that cannot be unwrapped stays as it is."""
    block = {"type": "tool_use", "name": "CallDynamicTool", "input": args}
    records = [
        {"role": "user", "message": {"content": "go"}},
        {"role": "assistant", "message": {"content": [block]}},
    ]

    assert transcript.all_turns(records)[0].steps[0].tool_calls == [expected]
