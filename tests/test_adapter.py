import json
from pathlib import Path

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from desktop_tracing import adapter


def config(home: Path, **changes):
    home.mkdir(mode=0o700, exist_ok=True)
    values = {
        "enabled": True,
        "endpoint": "https://example.invalid",
        "key": "test-only",
        "content": True,
        **changes,
    }
    path = home / "config.json"
    path.write_text(json.dumps(values))
    path.chmod(0o600)


def event(kind, generation="a", **fields):
    return {
        "hook_event_name": kind,
        "conversation_id": "conversation",
        "generation_id": generation,
        **fields,
    }


def test_terminal_turns_and_replay(tmp_path):
    config(tmp_path)
    for generation, outcome in [("a", "completed"), ("b", "aborted")]:
        for payload in [
            event("beforeSubmitPrompt", generation, prompt="hello"),
            event(
                "preToolUse",
                generation,
                tool_use_id="t",
                tool_name="Shell",
                tool_input={"command": "printf hello"},
            ),
            event(
                "postToolUse",
                generation,
                tool_use_id="t",
                tool_name="Shell",
                tool_output="hello",
                duration=1,
            ),
            event("afterAgentResponse", generation, text="done", model="test-model"),
            event("stop", generation, status=outcome),
            event("stop", generation, status=outcome),
        ]:
            adapter.record(tmp_path, payload)
    with adapter.state(tmp_path) as db:
        batches = db.execute("select payload from batches").fetchall()
    assert len(batches) == 2
    roots = []
    for (raw,) in batches:
        req = ExportTraceServiceRequest.FromString(raw)
        spans = req.resource_spans[0].scope_spans[0].spans
        roots.append(spans[0])
        assert len(spans) == 2
        assert spans[1].parent_span_id == spans[0].span_id
    assert roots[0].trace_id != roots[1].trace_id
    assert all(
        any(
            a.key == "traceroot.trace.session_id" and a.value.string_value == "conversation"
            for a in root.attributes
        )
        for root in roots
    )


def test_policy_change_invalidates_pending(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="hello"))
    adapter.record(tmp_path, event("stop", status="completed"))
    config(tmp_path, content=False)
    adapter.record(tmp_path, event("beforeSubmitPrompt", "b", prompt="private"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone()[0] == 0
        assert "private" not in db.execute("select events from turns").fetchone()[0]


def test_install_roundtrip(tmp_path):
    from desktop_tracing.cli import install

    home = tmp_path / "private"
    hooks = tmp_path / "hooks.json"
    existing = {"version": 1, "other": {"a": 1}, "hooks": {"stop": [{"command": "unrelated"}]}}
    hooks.write_text(json.dumps(existing))
    install(home, hooks)
    once = json.loads(hooks.read_text())
    install(home, hooks)
    assert json.loads(hooks.read_text()) == once
    install(home, hooks, remove=True)
    assert json.loads(hooks.read_text()) == existing


def test_recover_and_disable(tmp_path):
    import time

    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="hello"))
    with adapter.state(tmp_path) as db:
        db.execute("update turns set updated=?", (time.time() - adapter.DAY - 1,))
    with adapter.state(tmp_path) as db:
        adapter.recover(db, adapter.read_config(tmp_path), time.time())
        raw = db.execute("select payload from batches").fetchone()[0]
    root = ExportTraceServiceRequest.FromString(raw).resource_spans[0].scope_spans[0].spans[0]
    assert any(
        a.key == "traceroot.desktop.outcome" and a.value.string_value == "interrupted"
        for a in root.attributes
    )
    config(tmp_path, enabled=False)
    adapter.record(tmp_path, event("beforeSubmitPrompt", "b", prompt="hello"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone()[0] == 0
        assert db.execute("select count(*) from turns").fetchone()[0] == 0


def test_sender_retry_same_bytes(tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from desktop_tracing.cli import send_once

    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(503 if len(received) == 1 else 200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        config(tmp_path, endpoint=f"http://127.0.0.1:{server.server_port}", loopback_test=True)
        adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="hello"))
        adapter.record(tmp_path, event("stop", status="error"))
        send_once(tmp_path)
        with adapter.state(tmp_path) as db:
            assert db.execute("select attempts from batches").fetchone()[0] == 1
            db.execute("update batches set next_attempt=0")
        send_once(tmp_path)
        assert len(received) == 2 and received[0] == received[1]
        with adapter.state(tmp_path) as db:
            assert db.execute("select count(*) from batches").fetchone()[0] == 0
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_destination_rotation_and_reenable(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="hello"))
    adapter.record(tmp_path, event("stop", status="completed"))
    config(tmp_path, key="new-test-only")
    adapter.record(tmp_path, event("beforeSubmitPrompt", "b", prompt="hello"))
    config(tmp_path, enabled=False)
    adapter.record(tmp_path, event("stop", "b", status="completed"))
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", "b", prompt="hello"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone()[0] == 0
        assert db.execute("select count(*) from turns").fetchone()[0] == 0


def test_malformed_hooks_preserved(tmp_path):
    import pytest

    from desktop_tracing.cli import install

    hooks = tmp_path / "hooks.json"
    hooks.write_text("{invalid")
    with pytest.raises(ValueError):
        install(tmp_path / "private", hooks)
    assert hooks.read_text() == "{invalid"


def test_content_redaction(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="test-only and Bearer synthetic"))
    with adapter.state(tmp_path) as db:
        raw = db.execute("select events from turns").fetchone()[0]
        assert "test-only" not in raw
        assert "synthetic" not in raw
        assert "[redacted]" in raw


def test_interleaved_and_session_end(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", "a", prompt="first"))
    adapter.record(tmp_path, event("beforeSubmitPrompt", "b", prompt="second"))
    adapter.record(tmp_path, event("sessionEnd", "a"))
    adapter.record(tmp_path, event("stop", "b", status="completed"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone()[0] == 2
        assert db.execute("select count(*) from turns").fetchone()[0] == 0


def test_truncation_is_valid_and_bounded():
    result = adapter.clean("\\" * 20000, "test-only")
    assert len(result.encode()) <= 16384
    assert json.loads(result).endswith("[truncated]")


def test_structured_secret_values_and_valid_json():
    value = {
        "nested": [{"password": "synthetic-password", "api_key": "synthetic-api-value"}],
        "authorization": "synthetic-authorization",
        "message": 'password=synthetic-assignment and {"token":"synthetic-token"}',
        "safe": "hello",
    }
    raw = adapter.clean(value, "dedicated-project-key")
    decoded = json.loads(raw)
    assert decoded["nested"][0] == {"password": "[redacted]", "api_key": "[redacted]"}
    assert decoded["authorization"] == "[redacted]"
    assert decoded["safe"] == "hello"
    assert "synthetic-" not in raw
    assert (
        json.loads(adapter.clean("password=synthetic-password", "dedicated-project-key")) == "[redacted]"
    )
    for text in ["€" * 20000, "\\" * 20000, "\x00" * 20000, "\ud800" * 20000]:
        bounded = adapter.clean(text, "dedicated-project-key")
        assert len(bounded.encode()) <= 16384
        assert json.loads(bounded).endswith("[truncated]")


def test_unfinished_tool_survives_terminal_turn(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="wait"))
    adapter.record(
        tmp_path, event("preToolUse", tool_use_id="unfinished", tool_name="Shell", tool_input="sleep 30")
    )
    adapter.record(tmp_path, event("stop", status="aborted"))
    with adapter.state(tmp_path) as db:
        raw = db.execute("select payload from batches").fetchone()[0]
    spans = ExportTraceServiceRequest.FromString(raw).resource_spans[0].scope_spans[0].spans
    assert len(spans) == 2
    child = spans[1]
    attrs = {a.key: a.value.string_value for a in child.attributes}
    assert child.parent_span_id == spans[0].span_id
    assert attrs["traceroot.desktop.outcome"] == "unfinished"
    assert attrs["traceroot.desktop.end_inferred"] == "true"
    assert "traceroot.span.output" not in attrs
    assert child.end_time_unix_nano == spans[0].end_time_unix_nano


def test_unreadable_hook_payload_uses_nonblocking_failure_exit(tmp_path):
    import subprocess
    import sys

    command = [sys.executable, "-m", "desktop_tracing.cli", "--home", str(tmp_path), "hook"]
    for payload in [
        "{invalid",
        "[]",
        json.dumps(event("preToolUse", tool_input="x" * (2 * 1024 * 1024))),
    ]:
        result = subprocess.run(command, input=payload, text=True, capture_output=True, check=False)
        assert result.returncode == 1
        assert not result.stderr
    # A known permission event must still allow the tool when local state fails.
    (tmp_path / "state.sqlite").write_bytes(b"not a database")
    result = subprocess.run(
        command, input=json.dumps(event("preToolUse")), text=True, capture_output=True, check=False
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"permission": "allow"}


def test_sender_honors_retry_after_date(tmp_path, monkeypatch):
    import io
    import time
    import urllib.error
    from email.message import Message
    from email.utils import formatdate

    from desktop_tracing.cli import send_once

    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="retry"))
    adapter.record(tmp_path, event("stop", status="completed"))
    due = int(time.time()) + 120
    headers = Message()
    headers["Retry-After"] = formatdate(due, usegmt=True)

    def unavailable(*args, **kwargs):
        raise urllib.error.HTTPError("https://example.invalid", 429, "retry", headers, io.BytesIO())

    monkeypatch.setattr("urllib.request.OpenerDirector.open", unavailable)
    send_once(tmp_path)
    with adapter.state(tmp_path) as db:
        attempts, scheduled = db.execute("select attempts,next_attempt from batches").fetchone()
    assert attempts == 1
    assert scheduled >= due
