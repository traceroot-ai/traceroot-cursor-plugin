import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from traceroot_cursor import emit

HOOK = Path(__file__).resolve().parents[1] / "hooks" / "traceroot_hook.py"


def _run(stdin: str, home: Path, *flags: str, **extra_env: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRACEROOT_")}
    return subprocess.run(
        [sys.executable, *flags, str(HOOK)],
        input=stdin,
        capture_output=True,
        text=True,
        env={**env, "HOME": str(home), **extra_env},
        timeout=30,
    )


def test_bad_stdin_exits_zero_and_prints_json(tmp_path):
    proc = _run("not json", tmp_path)
    assert proc.returncode == 0
    assert isinstance(json.loads(proc.stdout), dict)


def test_before_submit_prompt_without_api_key_continues(tmp_path):
    payload = {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "c1", "prompt": "hi"}
    proc = _run(json.dumps(payload), tmp_path)
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {"continue": True}


def test_hooks_json_matches_handled_events():
    """A hook registered but not handled (or the reverse) would silently drop data."""
    hooks = json.loads((HOOK.parent / "hooks.json").read_text())["hooks"]

    assert set(hooks) == emit.RECORD_EVENTS | {"stop"}


@pytest.mark.parametrize(
    ("payload", "field", "value"),
    [
        (
            {
                "hook_event_name": "postToolUse",
                "conversation_id": "c1",
                "generation_id": "g1",
                "tool_name": "Shell",
                "tool_input": {"command": "ls"},
                "tool_output": "a.py",
                "duration": 5,
            },
            "tool_output",
            "a.py",
        ),
        (
            {
                "hook_event_name": "subagentStop",
                "conversation_id": "c1",
                "generation_id": "g1",
                "subagent_id": "call-1",
                "child_conversation_id": "c2",
                "subagent_type": "explore",
                "model": "gpt-5",
                "status": "completed",
                "task": "Look at the folder.",
                "summary": "Found 3 files.",
                "duration_ms": 12,
                "agent_transcript_path": None,
            },
            "summary",
            "Found 3 files.",
        ),
    ],
    ids=["postToolUse", "subagentStop"],
)
def test_recording_hook_works_without_third_party_packages(tmp_path, payload, field, value):
    # Recording hooks run under plain python3, where opentelemetry is absent.
    # -S drops site-packages, so this fails if the record path imports it.
    proc = _run(json.dumps(payload), tmp_path, "-S", TRACEROOT_API_KEY="test-key")
    assert proc.returncode == 0
    events = tmp_path / ".cursor" / "state" / "traceroot" / "c1" / "events.jsonl"
    assert json.loads(events.read_text())[field] == value
