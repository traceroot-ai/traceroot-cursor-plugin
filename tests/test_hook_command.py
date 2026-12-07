"""The commands in hooks.json, run the way Cursor runs them: through a shell, from an
installed copy of the plugin, in another folder, with a home folder of their own."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

import pytest

from traceroot_cursor import emit

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "two-turn" / "transcript.jsonl"
PROMPT = "Run it and list the folder."
ANSWER = "It printed hello. The folder has main.py."
CID = "c1"

# A first run downloads the stop hook's packages.
pytestmark = pytest.mark.timeout(180)


class Cursor:
    """Runs a hook's command with the payload on stdin, like Cursor does."""

    def __init__(self, tmp_path: Path, url: str):
        # Spaces, because a home folder can have them.
        self.plugin = tmp_path / "my plugins" / "traceroot-observability"
        for part in (".cursor-plugin", "hooks", "traceroot_cursor"):
            shutil.copytree(
                ROOT / part, self.plugin / part, ignore=shutil.ignore_patterns("__pycache__")
            )
        self.project = tmp_path / "project"
        self.project.mkdir()
        self.config = tmp_path / "home" / ".cursor" / "traceroot.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({"api_key": "tr-test", "host_url": url}))
        self.chat = self.config.parent / "state" / "traceroot" / CID

        manifest = json.loads((self.plugin / ".cursor-plugin" / "plugin.json").read_text())
        self.hooks = json.loads((self.plugin / manifest["hooks"]).read_text())["hooks"]

        # Cursor knows nothing of the virtual env these tests run in.
        venv = os.path.dirname(sys.executable)
        path = [p for p in os.environ["PATH"].split(os.pathsep) if p != venv]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TRACEROOT_", "VIRTUAL"))}
        self.env = {
            **env,
            "PATH": os.pathsep.join(path),
            "HOME": str(tmp_path / "home"),
            "CURSOR_PLUGIN_ROOT": str(self.plugin),
            # The new home folder would hide what uv already downloaded.
            "UV_CACHE_DIR": _uv("cache", "dir"),
            "UV_PYTHON_INSTALL_DIR": _uv("python", "dir"),
        }

    def without_uv(self) -> None:
        """Leave only the python3 of this virtual env, which has traceroot installed."""
        path = os.pathsep.join([os.path.dirname(sys.executable), "/usr/bin", "/bin"])
        assert shutil.which("uv", path=path) is None
        self.env["PATH"] = path

    def fire(self, event: str, **fields) -> dict:
        (hook,) = self.hooks[event]
        payload = {
            "hook_event_name": event,
            "conversation_id": CID,
            "generation_id": "g2",
            "workspace_roots": [str(self.project)],
            **fields,
        }
        proc = subprocess.Popen(
            hook["command"],
            shell=True,
            cwd=self.project,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        try:
            out, _ = proc.communicate(json.dumps(payload), timeout=120)
        finally:
            # Whatever the hook left in its own process group ends with it.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
        assert proc.returncode == 0
        return json.loads(out)

    def run_turn(self) -> None:
        assert self.fire("beforeSubmitPrompt", prompt=PROMPT) == {"continue": True}
        self.fire(
            "postToolUse",
            tool_name="Shell",
            tool_input={"command": "python main.py"},
            tool_output="hello",
            duration=50,
        )
        self.fire("afterAgentResponse", text=ANSWER)
        self.fire(
            "stop",
            transcript_path=str(FIXTURE),
            status="completed",
            model="gpt-5",
            input_tokens=120,
            output_tokens=30,
        )

    def pending(self) -> list[Path]:
        return list((self.chat / "pending").glob("*.json"))


def _uv(*args: str) -> str:
    return subprocess.check_output(["uv", *args], text=True).strip()


@pytest.fixture
def cursor(tmp_path, traceroot_server):
    cursor = Cursor(tmp_path, traceroot_server.url)
    yield cursor
    cursor.config.unlink()  # a worker whose key is gone stops at its next pass


def spans_of(post: dict) -> list:
    return [s for rs in post["req"].resource_spans for ss in rs.scope_spans for s in ss.spans]


def span_keys(post: dict) -> set[tuple]:
    """What traceroot keeps one copy by."""
    return {(s.trace_id, s.span_id, s.start_time_unix_nano) for s in spans_of(post)}


def tree(post: dict) -> set[tuple]:
    """(parent, name, kind, output, input tokens) of each span."""
    names = {s.span_id: s.name for s in spans_of(post)}
    rows = set()
    for s in spans_of(post):
        attrs = {a.key: a.value for a in s.attributes}
        tokens = attrs.get("llm.token_count.prompt")
        rows.add(
            (
                names.get(s.parent_span_id),
                s.name,
                attrs["openinference.span.kind"].string_value,
                attrs["output.value"].string_value if "output.value" in attrs else None,
                tokens.int_value if tokens else None,
            )
        )
    return rows


@pytest.mark.parametrize("uv", [True, False], ids=["uv", "python3"])
def test_one_turn_arrives_as_one_trace(cursor, traceroot_server, uv):
    if not uv:
        cursor.without_uv()

    cursor.run_turn()

    (post,) = traceroot_server.got
    assert (post["path"], post["auth"]) == ("/api/v1/public/traces", "Bearer tr-test")
    calls = [
        {"name": "Shell", "input": {"command": "python main.py"}},
        {"name": "Glob", "input": {"glob_pattern": "*"}},
    ]
    step = json.dumps({"role": "assistant", "content": "", "tool_calls": calls})
    assert len(spans_of(post)) == 5
    assert tree(post) == {
        (None, "Cursor Turn", "AGENT", ANSWER, None),
        ("Cursor Turn", "gpt-5", "LLM", step, 0),
        ("gpt-5", "Shell", "TOOL", "hello", None),
        ("gpt-5", "Glob", "TOOL", "", None),
        ("Cursor Turn", "gpt-5", "LLM", ANSWER, 120),
    }
    assert cursor.pending() == []


@pytest.mark.parametrize("event", sorted(emit.RECORD_EVENTS))
def test_recording_command_saves_its_event(cursor, event):
    cursor.fire(event, prompt=PROMPT, tool_name="Shell", text="hi", status="completed")

    (line,) = (cursor.chat / "events.jsonl").read_text().splitlines()
    assert json.loads(line)["event"] == event


def test_tool_hooks_running_at_once_all_save_their_output(cursor):
    outputs = [f"{i} " + "x" * 20_000 for i in range(12)]

    with ThreadPoolExecutor(len(outputs)) as pool:
        list(
            pool.map(
                lambda o: cursor.fire("postToolUse", tool_name="Shell", tool_output=o), outputs
            )
        )

    lines = (cursor.chat / "events.jsonl").read_text().splitlines()
    assert sorted(json.loads(line)["tool_output"][:3] for line in lines) == sorted(
        o[:3] for o in outputs
    )


def test_worker_sends_the_turn_after_a_failed_stop(cursor, traceroot_server):
    """The worker is a process of its own: it goes on when the hook is gone."""
    traceroot_server.handler.status = 503
    cursor.run_turn()
    assert len(cursor.pending()) == 1
    failed = traceroot_server.got[0]

    traceroot_server.handler.status = 200
    give_up = time.monotonic() + 60
    while cursor.pending() and time.monotonic() < give_up:
        time.sleep(0.1)

    assert cursor.pending() == []
    (sent,) = [post for post in traceroot_server.got if post["status"] == 200]
    assert span_keys(sent) == span_keys(failed)
