from pathlib import Path

from traceroot_cursor import transcript

FIXTURE = Path(__file__).parent / "fixtures" / "two-turn" / "transcript.jsonl"


def test_last_turn_is_the_second_user_turn():
    turn = transcript.last_turn(transcript.read_records(str(FIXTURE)))
    assert turn.index == 1
    assert turn.user_text == "Run it and list the folder."
    assert turn.ended is True


def test_last_turn_drops_redacted_text_and_keeps_tool_order():
    turn = transcript.last_turn(transcript.read_records(str(FIXTURE)))
    assert len(turn.steps) == 2
    assert turn.steps[0].text == ""
    assert [c["name"] for c in turn.steps[0].tool_calls] == ["Shell", "Glob"]


def test_half_written_last_line_is_skipped(tmp_path):
    path = tmp_path / "transcript.jsonl"
    path.write_text(FIXTURE.read_text() + '{"role": "assist')
    records = transcript.read_records(str(path))
    assert len(records) == 8
    assert len(transcript.last_turn(records).steps) == 2


def test_no_user_lines_gives_no_turn():
    records = [{"role": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}]
    assert transcript.last_turn(records) is None
