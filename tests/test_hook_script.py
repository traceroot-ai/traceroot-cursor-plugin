import json
import os
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "hooks" / "traceroot_hook.py"


def _run(stdin: str, home: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "TRACEROOT_API_KEY"}
    env["HOME"] = str(home)
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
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


def test_recording_hook_works_without_third_party_packages(tmp_path):
    # Recording hooks run under plain python3, where opentelemetry is absent.
    # -S drops site-packages, so this fails if the record path imports it.
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRACEROOT_")}
    env.update(HOME=str(tmp_path), TRACEROOT_API_KEY="test-key")
    payload = {
        "hook_event_name": "postToolUse",
        "conversation_id": "c1",
        "generation_id": "g1",
        "tool_name": "Shell",
        "tool_input": {"command": "ls"},
        "tool_output": "a.py",
        "duration": 5,
    }
    proc = subprocess.run(
        [sys.executable, "-S", str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0
    events = tmp_path / ".cursor" / "state" / "traceroot" / "c1" / "events.jsonl"
    assert json.loads(events.read_text())["tool_output"] == "a.py"
