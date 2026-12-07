import io
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from traceroot_cursor import app, emit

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


# ---------------------------------------------------------------------------
# Flags: --grok selects the CLI app, in any order with --recover
# ---------------------------------------------------------------------------


@pytest.fixture
def hook_main(monkeypatch, capsys):
    """Run the real hook script's main() in this process, with its own argv and stdin."""
    ns = runpy.run_path(str(HOOK))

    def run(argv=(), stdin="{}"):
        monkeypatch.setattr(sys, "argv", ["traceroot_hook.py", *argv])
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        assert ns["main"]() == 0
        return capsys.readouterr().out

    return run


@pytest.mark.parametrize("argv", [("--grok", "--recover"), ("--recover", "--grok")])
def test_recover_flags_in_any_order_reach_grok(hook_main, monkeypatch, argv):
    seen = []
    monkeypatch.setattr(emit, "run_recovery", lambda: seen.append(app.current.name))

    assert hook_main(argv) == ""
    assert seen == ["grok"]


def test_recover_alone_is_still_cursor(hook_main, monkeypatch):
    seen = []
    monkeypatch.setattr(emit, "run_recovery", lambda: seen.append(app.current.name))

    assert hook_main(("--recover",)) == ""  # the worker prints nothing, for Cursor too
    assert seen == ["cursor"]


def test_grok_hook_prints_nothing(hook_main, isolated):
    out = hook_main(("--grok",), '{"hook_event_name": "PostToolUse", "sessionId": "s1"}')

    assert (out, app.current.name) == ("", "grok")


def test_grok_broken_payload_prints_nothing(hook_main):
    assert hook_main(("--grok",), "not json") == ""


def test_cursor_hook_still_prints_json(hook_main, isolated):
    out = hook_main((), '{"hook_event_name": "beforeSubmitPrompt", "conversation_id": "c1"}')

    assert json.loads(out) == {"continue": True}


# ---------------------------------------------------------------------------
# The real folders, read in a fresh process like the hook does
# ---------------------------------------------------------------------------


def _folders(tmp_path, *extra: str, home="") -> list[str]:
    code = (
        "from traceroot_cursor import app; app.use('grok');"
        "from traceroot_cursor import config, state;"
        "print(config.CONFIG_FILE); print(state.STATE_ROOT)"
    )
    env = {**os.environ, "HOME": str(tmp_path / home) if home else str(tmp_path)}
    for name in [n for n in env if n.startswith("TRACEROOT_") or n == "GROK_HOME"]:
        del env[name]
    env.update(dict(pair.split("=", 1) for pair in extra))
    return subprocess.check_output([sys.executable, "-c", code], env=env, text=True).splitlines()


def test_grok_modules_read_the_grok_folders(tmp_path):
    assert _folders(tmp_path) == [
        str(tmp_path / ".grok" / "traceroot.json"),
        str(tmp_path / ".grok" / "state" / "traceroot"),
    ]


def test_grok_home_replaces_the_home_folder(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    assert _folders(tmp_path, f"GROK_HOME={elsewhere}") == [
        str(elsewhere / "traceroot.json"),
        str(elsewhere / "state" / "traceroot"),
    ]


def test_grok_hooks_file_uses_only_cli_events():
    """afterAgentThought and afterAgentResponse map to PostToolUse in the CLI,
    so listing them would run one tool call three times."""
    hooks = json.loads((HOOK.parent / "grok-hooks.json").read_text())["hooks"]

    assert set(hooks) == {
        "UserPromptSubmit",
        "PostToolUse",
        "PostToolUseFailure",
        "SubagentStop",
        "Stop",
        "StopFailure",
        "StopCancelled",
    }
    # The CLI wants the command inside a group. One flat entry makes it drop the whole file.
    command = {
        "type": "command",
        "command": 'python3 "${GROK_PLUGIN_ROOT}/hooks/traceroot_hook.py" --grok',
        "timeout": 5,
    }
    assert all(groups == [{"hooks": [command]}] for groups in hooks.values())
