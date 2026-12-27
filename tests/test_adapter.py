import json
import time
from pathlib import Path

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from traceroot_cursor import adapter


def config(home: Path, **changes):
    home.mkdir(mode=0o700, exist_ok=True)
    values = {
        "enabled": True,
        "host_url": "https://example.invalid",
        "api_key": "test-only",
        "capture_content": True,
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
    config(tmp_path, capture_content=False)
    adapter.record(tmp_path, event("beforeSubmitPrompt", "b", prompt="private"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone()[0] == 0
        assert "private" not in db.execute("select events from turns").fetchone()[0]


def test_install_roundtrip(tmp_path):
    from traceroot_cursor.cli import install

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
        a.key == "traceroot.cursor.outcome" and a.value.string_value == "interrupted"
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

    from traceroot_cursor.cli import send_once

    received, sdk = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            from email.utils import formatdate
            import time

            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            sdk.append((self.headers["x-traceroot-sdk-name"], self.headers["x-traceroot-sdk-version"]))
            self.send_response(503 if len(received) == 1 else 200)
            if len(received) == 1:
                self.send_header("Retry-After", formatdate(time.time() + 120, usegmt=True))
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        config(tmp_path, host_url=f"http://127.0.0.1:{server.server_port}", loopback_test=True)
        adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="hello"))
        adapter.record(tmp_path, event("stop", status="error"))
        send_once(tmp_path)
        with adapter.state(tmp_path) as db:
            assert db.execute("select attempts from batches").fetchone()[0] == 1
            import time

            assert db.execute("select next_attempt from batches").fetchone()[0] > time.time() + 100
            db.execute("update batches set next_attempt=0")
        send_once(tmp_path)
        assert len(received) == 2 and received[0] == received[1]
        assert sdk == [("traceroot-cursor", adapter.package_version())] * 2
        with adapter.state(tmp_path) as db:
            assert db.execute("select count(*) from batches").fetchone()[0] == 0
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


@pytest.mark.parametrize("attempt,age", [(20, 0), (1, adapter.DAY - 1)])
@pytest.mark.parametrize(
    "status,reason", [(200, "accepted"), (400, "permanent_error"), (503, "retry_expired")]
)
def test_final_delivery_has_one_outcome(tmp_path, monkeypatch, status, reason, attempt, age):
    from traceroot_cursor import cli

    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="retry"))
    adapter.record(tmp_path, event("stop", status="completed"))
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start)
    with adapter.state(tmp_path) as db:
        db.execute("update batches set attempts=?,created=?", (attempt - 1, start - age))

    def deliver(*args):
        # A hook can run recovery while the sender is waiting for the response.
        monkeypatch.setattr(time, "time", lambda: start + 2)
        adapter.record(tmp_path, event("beforeSubmitPrompt", "b", prompt="next turn"))
        with adapter.state(tmp_path) as db:
            assert db.execute("select attempts from batches").fetchall() == [(attempt,)]
            assert dict(db.execute("select reason,count from diagnostics")) == {}
        return status, ""

    monkeypatch.setattr(cli, "deliver", deliver)
    cli.send_once(tmp_path)
    with adapter.state(tmp_path) as db:
        assert dict(db.execute("select reason,count from diagnostics")) == {reason: 1}
        assert db.execute("select count(*) from batches").fetchone() == (0,)


def test_interrupted_final_delivery_is_not_replayed(tmp_path, monkeypatch):
    from traceroot_cursor import cli

    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="retry"))
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        db.execute("update batches set attempts=19")

    def interrupt(*args):
        raise InterruptedError

    monkeypatch.setattr(cli, "deliver", interrupt)
    with pytest.raises(InterruptedError):
        cli.send_once(tmp_path)
    assert cli.send_once(tmp_path) is None
    with adapter.state(tmp_path) as db:
        assert dict(db.execute("select reason,count from diagnostics")) == {"retry_expired": 1}
        assert db.execute("select count(*) from batches").fetchone() == (0,)


def test_destination_rotation_and_reenable(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="hello"))
    adapter.record(tmp_path, event("stop", status="completed"))
    config(tmp_path, api_key="new-test-only")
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

    from traceroot_cursor.cli import install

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


@pytest.mark.parametrize("encodings", range(5))
def test_json_encoded_tool_credentials_are_redacted_before_persistence(tmp_path, encodings):
    config(tmp_path)
    text = json.dumps(
        {"password": "synthetic password with spaces", "api_key": "synthetic-json-key", "safe": "hello"}
    )
    output = json.dumps({"output": text, "exitCode": 0})
    for _ in range(encodings):
        output = json.dumps(output)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="read the test fixture"))
    adapter.record(tmp_path, event("preToolUse", tool_use_id="tool", tool_name="Shell"))
    adapter.record(
        tmp_path,
        event("postToolUse", tool_use_id="tool", tool_name="Shell", tool_output=output, duration=1),
    )
    with adapter.state(tmp_path) as db:
        opened = db.execute("select events from turns").fetchone()[0]
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        payload = db.execute("select payload from batches").fetchone()[0]
    for content in (opened.encode(), payload):
        assert b"synthetic password with spaces" not in content
        assert b"synthetic-json-key" not in content
        assert b"hello" in content
        assert b"[redacted]" in content


def test_escaped_json_metadata_assignment_is_redacted():
    text = r"prefix {\"password\":\"synthetic-metadata-value\"} suffix"
    result = adapter.redact_text(text, "dedicated-project-key")
    assert "synthetic-metadata-value" not in result
    assert "prefix" in result and "suffix" in result


@pytest.mark.parametrize(
    "value",
    [
        'password="synthetic value with spaces"',
        "token='synthetic value with spaces'",
        r'api_key="synthetic \"quoted\" value"',
    ],
)
def test_quoted_plain_text_credentials_are_fully_redacted(value):
    assert adapter.redact_text("prefix " + value + " suffix", "test-only") == (
        "prefix [redacted] suffix"
    )


@pytest.mark.parametrize("field", ["access_token", "x-api-key", "DB_PASSWORD", "client_secret"])
@pytest.mark.parametrize("encoded", [False, True])
def test_json_compound_credential_fields_preserve_text_redaction_coverage(field, encoded):
    value = {field: "synthetic-compound-credential", "token_count": 12, "safe": "hello"}
    cleaned = json.loads(adapter.clean(json.dumps(value) if encoded else value, "test-only"))
    if encoded:
        cleaned = json.loads(cleaned)
    assert cleaned[field] == "[redacted]"
    assert cleaned["token_count"] == 12
    assert cleaned["safe"] == "hello"


@pytest.mark.parametrize(
    "text",
    [
        r'body="{\"password\": \"synthetic two words88\"}"',
        r"{\"password\": \"synthetic two words88",
        '{"password": "synthetic two words88',
    ],
)
def test_malformed_escaped_credential_values_do_not_leak_partial_words(text):
    result = adapter.clean(json.dumps({"output": text, "safe": "visible"}), "test-only")
    assert "synthetic" not in result
    assert "two" not in result
    assert "words88" not in result
    assert "visible" in result
    assert "[redacted]" in result


@pytest.mark.parametrize("field", ["secret", "client_secret", "authorization", "password"])
@pytest.mark.parametrize("shape", ["prefix", "suffix", "jsonl", "truncated"])
def test_surrounded_json_credentials_are_redacted_before_persistence(tmp_path, field, shape):
    config(tmp_path)
    text = json.dumps({field: "synthetic-surrounded-value"})
    text = {
        "prefix": "hello\n" + text,
        "suffix": text + "\nhello",
        "jsonl": text + '\n{"safe": "hello"}',
        "truncated": '{"safe": "hello", "' + field + '": "synthetic-surrounded-value"',
    }[shape]
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="read the test fixture"))
    adapter.record(tmp_path, event("preToolUse", tool_use_id="tool", tool_name="Shell"))
    adapter.record(
        tmp_path,
        event("postToolUse", tool_use_id="tool", tool_output=json.dumps({"output": text}), duration=1),
    )
    with adapter.state(tmp_path) as db:
        opened = db.execute("select events from turns").fetchone()[0].encode()
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        payload = db.execute("select payload from batches").fetchone()[0]
    for content in (opened, payload):
        assert b"synthetic-surrounded-value" not in content
        assert b"hello" in content
        assert b"[redacted]" in content


@pytest.mark.parametrize("field", ["password", "token"])
@pytest.mark.parametrize(
    "container", [["synthetic-container-value"], {"v": "synthetic-container-value"}]
)
@pytest.mark.parametrize("pretty", [False, True])
def test_surrounded_credential_containers_preserve_safe_neighbours(field, container, pretty):
    text = "prefix\n" + json.dumps({field: container, "token_count": 12}, indent=2 if pretty else None)
    result = adapter.clean(json.dumps({"output": text + "\nhello"}), "test-only")
    assert "synthetic-container-value" not in result
    assert "prefix" in result and "hello" in result and "token_count" in result
    assert "[redacted]" in result


@pytest.mark.parametrize(
    "text", ['password=["synthetic-container-value"', 'token={\n"v": "synthetic-container-value"']
)
def test_truncated_credential_container_masks_remaining_text(text):
    result = adapter.clean("hello " + text, "test-only")
    assert "synthetic-container-value" not in result
    assert "hello" in result and "[redacted]" in result


@pytest.mark.parametrize("scheme", ["Basic", "Bearer"])
def test_authorization_assignment_redacts_scheme_and_value(scheme):
    result = adapter.redact_text("Authorization: " + scheme + " synthetic-credential hello", "test-only")
    assert result == "[redacted] hello"


@pytest.mark.parametrize(
    "field,value",
    [
        ("tool_output", "TRACEROOT_API_KEY=test-only\nSAFE_KEEP_AFTER\nPORT=3000"),
        ("tool_input", {"command": "TRACEROOT_API_KEY=test-only python app.py SAFE_KEEP_AFTER"}),
        ("tool_output", "api_key: test-only\nSAFE_KEEP_AFTER"),
        ("tool_output", "password: [redacted]\nSAFE_KEEP_AFTER"),
        ("tool_output", "password: [REDACTED]\nSAFE_KEEP_AFTER"),
        ("tool_output", "password: [FILTERED]\nSAFE_KEEP_AFTER"),
        ("tool_output", "password: [hidden]\nSAFE_KEEP_AFTER"),
        ("tool_output", "password: [opaque-marker-42]\nSAFE_KEEP_AFTER"),
    ],
)
def test_redacted_scalar_preserves_safe_content_before_persistence(tmp_path, field, value):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="work"))
    adapter.record(
        tmp_path,
        event(
            "preToolUse",
            tool_use_id="tool",
            tool_name="Shell",
            tool_input=value if field == "tool_input" else {},
        ),
    )
    output = json.dumps({"output": value}) if field == "tool_output" else "done"
    adapter.record(tmp_path, event("postToolUse", tool_use_id="tool", tool_output=output, duration=1))
    with adapter.state(tmp_path) as db:
        opened = db.execute("select events from turns").fetchone()[0].encode()
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        payload = db.execute("select payload from batches").fetchone()[0]
    for content in (opened, payload):
        assert b"test-only" not in content
        assert b"SAFE_KEEP_AFTER" in content
        assert b"[redacted]" in content


def test_actual_array_containing_redaction_marker_still_redacts_all_values():
    text = 'password=["[redacted]", "synthetic-marker-neighbour"]\nhello'
    result = adapter.clean(text, "test-only")
    assert "synthetic-marker-neighbour" not in result
    assert "hello" in result and "[redacted]" in result


@pytest.mark.parametrize(
    "text",
    [
        '{"password"=>"synthetic-quoted-value"}\nhello',
        "'password' => 'synthetic-quoted-value'\nhello",
        'password := "synthetic-quoted-value"\nhello',
        "{'password': b'synthetic-quoted-value'}\nhello",
        "{'password': u'synthetic-quoted-value'}\nhello",
        "Authorization: token synthetic-quoted-value\nhello",
    ],
)
def test_quoted_language_credentials_are_redacted_before_persistence(tmp_path, text):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="work"))
    adapter.record(tmp_path, event("preToolUse", tool_use_id="tool", tool_name="Shell"))
    adapter.record(
        tmp_path,
        event("postToolUse", tool_use_id="tool", tool_output=json.dumps({"output": text}), duration=1),
    )
    with adapter.state(tmp_path) as db:
        opened = db.execute("select events from turns").fetchone()[0].encode()
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        payload = db.execute("select payload from batches").fetchone()[0]
    for content in (opened, payload):
        assert b"synthetic-quoted-value" not in content
        assert b"hello" in content and b"[redacted]" in content


def captured_tool_content(home, text):
    config(home)
    adapter.record(home, event("beforeSubmitPrompt", prompt="work"))
    adapter.record(home, event("preToolUse", tool_use_id="tool", tool_name="Shell"))
    adapter.record(
        home,
        event("postToolUse", tool_use_id="tool", tool_output=json.dumps({"output": text}), duration=1),
    )
    with adapter.state(home) as db:
        opened = db.execute("select events from turns").fetchone()[0].encode()
    adapter.record(home, event("stop", status="completed"))
    with adapter.state(home) as db:
        payload = db.execute("select payload from batches").fetchone()[0]
    return opened, payload


@pytest.mark.parametrize(
    "text",
    [
        'Authorization: Token token="synthetic-boundary-secret"',
        'Authorization: Token token="synthetic-boundary-secret", nonce="synthetic-second"',
        'Authorization: Token api_key="synthetic-boundary-secret"',
        'token = token\npassword = "synthetic-boundary-secret"',
        'self.token = token\n    self.password = "synthetic-boundary-secret"',
        'authorization: token\npassword: "synthetic-boundary-secret"',
        "secret: token\napi_key: 'synthetic-boundary-secret'",
        'AUTH_TOKEN=token\nDB_PASSWORD="synthetic-boundary-secret"',
        'token: token\nclient_secret: "synthetic-boundary-secret two synthetic-second"',
        "token = Token",
    ],
)
def test_auth_parameters_and_next_line_credentials_do_not_escape_redaction(tmp_path, text):
    for content in captured_tool_content(tmp_path, text + "\nSAFE_KEEP_AFTER"):
        assert b"synthetic-" not in content
        assert b"SAFE_KEEP_AFTER" in content


@pytest.mark.parametrize("scheme", ["Basic", "Bearer", "Token"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("shape", ["section", "quoted", "empty", "nested"])
def test_authorization_does_not_consume_later_credential_labels(tmp_path, scheme, newline, shape):
    text = {
        "section": f'authorization: {scheme}\ncredentials:\n  password: "synthetic-auth-secret"',
        "quoted": f'"authorization": {scheme}\n"password": "synthetic-auth-secret"',
        "empty": f'AUTHORIZATION={scheme}\nEMPTY=\nDB_PASSWORD="synthetic-auth-secret"',
        "nested": f'Authorization: {scheme} note=password="synthetic-auth-secret"',
    }[shape].replace("\n", newline)
    for content in captured_tool_content(tmp_path, text + newline + "SAFE_KEEP_AFTER"):
        assert b"synthetic-auth-secret" not in content
        assert b"SAFE_KEEP_AFTER" in content


@pytest.mark.parametrize(
    "text",
    [
        'authorization:\n"password": "synthetic-auth-secret"',
        'token=\nDB_PASSWORD="synthetic-auth-secret"',
        'Authorization: Bearer note:password="synthetic-auth-secret"',
        'Bearer token="synthetic-auth-secret"',
    ],
)
def test_credential_labels_are_not_consumed_as_bare_values(tmp_path, text):
    for content in captured_tool_content(tmp_path, text + "\nSAFE_KEEP_AFTER"):
        assert b"synthetic-auth-secret" not in content
        assert b"SAFE_KEEP_AFTER" in content


@pytest.mark.parametrize("scheme", ["Basic", "Bearer", "Token"])
def test_wrapped_opaque_authorization_values_keep_redaction_coverage(tmp_path, scheme):
    text = f"Authorization: {scheme}\nsynthetic-auth-secret\nSAFE_KEEP_AFTER"
    for content in captured_tool_content(tmp_path, text):
        assert b"synthetic-auth-secret" not in content
        assert b"SAFE_KEEP_AFTER" in content


@pytest.mark.parametrize("scheme", ["Basic", "Bearer", "Token"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("parameter", ["nonce", "custom"])
@pytest.mark.parametrize("quoted", [False, True])
def test_wrapped_authorization_parameter_values_remain_redacted(
    tmp_path, scheme, newline, parameter, quoted
):
    value = '"synthetic-wrapped-secret"' if quoted else "synthetic-wrapped-secret"
    text = (
        f'Authorization: {scheme} token="synthetic-primary", {parameter}='
        + newline
        + value
        + newline
        + "SAFE_KEEP_AFTER"
    )
    for content in captured_tool_content(tmp_path, text):
        assert b"synthetic-wrapped-secret" not in content
        assert b"synthetic-primary" not in content
        assert b"SAFE_KEEP_AFTER" in content


@pytest.mark.parametrize("scheme", ["Basic", "Bearer", "Token"])
def test_nested_auth_parameter_credential_label_is_not_a_value(tmp_path, scheme):
    text = f'Authorization: {scheme} note:password="synthetic-auth-secret"\nSAFE_KEEP_AFTER'
    for content in captured_tool_content(tmp_path, text):
        assert b"synthetic-auth-secret" not in content
        assert b"SAFE_KEEP_AFTER" in content


@pytest.mark.parametrize(
    "text",
    [
        'password: [main] "synthetic-boundary-secret"',
        'password=[main]["synthetic-boundary-secret"]',
        'password = [prefix] + ["synthetic-boundary-secret"]',
        'password: [str] = "synthetic-boundary-secret"',
        'password=[prefix] or "synthetic-boundary-secret"',
    ],
)
def test_marker_expression_continuations_remain_conservatively_redacted(tmp_path, text):
    for content in captured_tool_content(tmp_path, "SAFE_KEEP_BEFORE " + text):
        assert b"synthetic-boundary-secret" not in content
        assert b"SAFE_KEEP_BEFORE" in content


@pytest.mark.parametrize(
    "prefix", ["API_KEY=", "api_key: ", "api_key => ", "api_key := ", '"api_key": ', "'api_key' => "]
)
@pytest.mark.parametrize("depth", [1, 2])
def test_bracket_wrapped_configured_key_keeps_following_safe_content(tmp_path, prefix, depth):
    text = prefix + "[" * depth + "test-only" + "]" * depth + "\nSAFE_KEEP_AFTER"
    for content in captured_tool_content(tmp_path, text):
        assert b"test-only" not in content
        assert b"SAFE_KEEP_AFTER" in content


@pytest.mark.parametrize("status", ["completed", "aborted", "error"])
def test_closing_generating_chat_retains_later_terminal_observations(tmp_path, status):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="work after tab closure"))
    adapter.record(tmp_path, event("preToolUse", tool_use_id="tool", tool_name="Shell"))
    adapter.record(tmp_path, event("sessionEnd", reason="user_close", final_status="generating"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone()[0] == 0
        assert db.execute("select count(*) from turns").fetchone()[0] == 1
    adapter.record(
        tmp_path,
        event("postToolUse", tool_use_id="tool", tool_name="Shell", tool_output="done", duration=1),
    )
    adapter.record(tmp_path, event("afterAgentResponse", text="late response"))
    adapter.record(tmp_path, event("stop", status=status))
    with adapter.state(tmp_path) as db:
        payload = db.execute("select payload from batches").fetchone()[0]
        assert db.execute("select count(*) from turns").fetchone()[0] == 0
    spans = ExportTraceServiceRequest.FromString(payload).resource_spans[0].scope_spans[0].spans
    attrs = [{a.key: a.value.string_value for a in span.attributes} for span in spans]
    assert len(spans) == 2
    assert attrs[0]["traceroot.cursor.outcome"] == status
    assert "late response" in attrs[0]["traceroot.span.output"]
    assert "done" in attrs[1]["traceroot.span.output"]
    assert "traceroot.cursor.end_inferred" not in attrs[1]


def test_generating_chat_without_stop_uses_existing_inactivity_recovery(tmp_path, monkeypatch):
    config(tmp_path)
    now = adapter.time.time()
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="unfinished work"))
    adapter.record(tmp_path, event("sessionEnd", final_status="generating"))
    monkeypatch.setattr(adapter.time, "time", lambda: now + adapter.DAY + 1)
    adapter.record(tmp_path, {"hook_event_name": "unrecognized"})
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from turns").fetchone()[0] == 0
        payload = db.execute("select payload from batches").fetchone()[0]
    root = ExportTraceServiceRequest.FromString(payload).resource_spans[0].scope_spans[0].spans[0]
    attrs = {a.key: a.value.string_value for a in root.attributes}
    assert attrs["traceroot.cursor.outcome"] == "interrupted"
    assert attrs["traceroot.cursor.inferred"] == "true"


@pytest.mark.parametrize(
    "old_policy",
    [
        "4:content-16KiB:metadata-secret-redaction:24h",
        "5:content-16KiB:metadata-secret-redaction:24h",
        "6:content-16KiB:metadata-secret-redaction:24h",
        "7:content-16KiB:metadata-secret-redaction:24h",
        "8:content-16KiB:metadata-secret-redaction:24h",
        "9:content-16KiB:metadata-secret-redaction:24h",
        "10:content-16KiB:metadata-secret-redaction:24h",
        "11:content-16KiB:metadata-secret-redaction:24h",
        "12:content-16KiB:metadata-secret-redaction:24h",
    ],
)
def test_old_redaction_policy_batches_are_discarded_without_rewriting(tmp_path, monkeypatch, old_policy):
    config(tmp_path)
    current = adapter.POLICY
    monkeypatch.setattr(adapter, "POLICY", old_policy)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="old policy"))
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone()[0] == 1
    monkeypatch.setattr(adapter, "POLICY", current)
    adapter.record(tmp_path, event("beforeSubmitPrompt", "new", prompt="new policy"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone()[0] == 0
        assert db.execute("select count(*) from turns").fetchone()[0] == 1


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
    assert attrs["traceroot.cursor.outcome"] == "unfinished"
    assert attrs["traceroot.cursor.end_inferred"] == "true"
    assert "traceroot.span.output" not in attrs
    assert child.end_time_unix_nano == spans[0].end_time_unix_nano


def test_unreadable_hook_payload_uses_nonblocking_failure_exit(tmp_path):
    import subprocess
    import sys

    command = [sys.executable, "-m", "traceroot_cursor.cli", "--home", str(tmp_path), "hook"]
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
    import time
    from email.utils import formatdate

    from traceroot_cursor.cli import send_once

    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="retry"))
    adapter.record(tmp_path, event("stop", status="completed"))
    due = int(time.time()) + 120
    monkeypatch.setattr(
        "traceroot_cursor.cli.deliver", lambda *args: (429, formatdate(due, usegmt=True))
    )
    send_once(tmp_path)
    with adapter.state(tmp_path) as db:
        attempts, scheduled = db.execute("select attempts,next_attempt from batches").fetchone()
    assert attempts == 1
    assert scheduled >= due


def test_corrupt_database_and_schema_recover_without_exporting_old_state(tmp_path):
    import sqlite3

    for name in ["not-database", "wrong-schema"]:
        home = tmp_path / name
        config(home)
        if name == "not-database":
            (home / "state.sqlite").write_bytes(b"not a sqlite database")
        else:
            with sqlite3.connect(home / "state.sqlite") as db:
                db.execute("create table turns (id text primary key)")
        adapter.record(home, event("beforeSubmitPrompt", prompt="fresh"))
        adapter.record(home, event("stop", status="completed"))
        with adapter.state(home) as db:
            assert db.execute(
                "select count from diagnostics where reason='database_reset'"
            ).fetchone() == (1,)
            assert db.execute("select count(*) from turns").fetchone() == (0,)
            assert db.execute("select count(*) from batches").fetchone() == (1,)
        assert not list(home.glob("*.corrupt*"))


def test_state_lock_contention_does_not_reset_valid_database(tmp_path):
    import fcntl
    import pytest

    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="retain"))
    with (tmp_path / "state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            adapter.record(tmp_path, event("stop", status="completed"))
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone() == (1,)
        assert db.execute(
            "select count(*) from diagnostics where reason='database_reset'"
        ).fetchone() == (0,)


@pytest.mark.parametrize(
    "text",
    [
        "AWS_SECRET_ACCESS_KEY=synthetic-value\nSAFE_KEEP_AFTER",
        "aws_secret_access_key = synthetic-value\nSAFE_KEEP_AFTER",
        "DATABASE_URL=postgres://app:synthetic-value@db/x\nSAFE_KEEP_AFTER",
        "DB_PASSWD=synthetic-value\nSAFE_KEEP_AFTER",
        "PRIVATE_KEY=synthetic-value\nSAFE_KEEP_AFTER",
        '{"private_key":"synthetic-value","note":"SAFE_KEEP_AFTER"}',
        '{"Cookie":"session=synthetic-value","note":"SAFE_KEEP_AFTER"}',
        "-----BEGIN {0}-----\nsynthetic-value\n-----END {0}-----\nSAFE_KEEP_AFTER".format("PRIVATE KEY"),
        "remote: ghp_syntheticvalue\nSAFE_KEEP_AFTER",
        "Cookie: theme=dark; session=synthetic-value\nSAFE_KEEP_AFTER",
        "Authorization: ApiKey synthetic-value\nSAFE_KEEP_AFTER",
        'Authorization: Digest username="u", response="synthetic-value"\nSAFE_KEEP_AFTER',
        'password="token: abc synthetic-value"\nSAFE_KEEP_AFTER',
        'api_key = "my_secret=abc synthetic-value"\nSAFE_KEEP_AFTER',
    ],
)
def test_common_credential_forms_are_redacted_before_persistence(tmp_path, text):
    for content in captured_tool_content(tmp_path, text):
        assert b"synthetic-value" not in content
        assert b"syntheticvalue" not in content
        assert b"SAFE_KEEP_AFTER" in content


@pytest.mark.parametrize(
    "text",
    [
        "see https://example.com:8080/path?q=a@b for details",
        "git clone git@github.com:traceroot-ai/traceroot.git",
        "const cookie: string = name; keyboard access is a key feature",
        "-----BEGIN PUBLIC KEY-----\nabc\n-----END PUBLIC KEY-----",
    ],
)
def test_ordinary_text_is_not_redacted(text):
    assert adapter.redact_text(text, "dedicated-project-key") == text


def test_long_label_chain_is_bounded():
    started = time.perf_counter()
    adapter.redact_text("token=" * 17000, "dedicated-project-key")
    assert time.perf_counter() - started < 2


def test_secret_object_keys_are_redacted_before_persistence(tmp_path):
    config(tmp_path)
    adapter.record(
        tmp_path,
        event(
            "beforeSubmitPrompt",
            prompt={"test-only": "a", "sk-1234567890": "b", "Bearer fake-CREDENTIAL": "c"},
        ),
    )
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        raw = db.execute("select payload from batches").fetchone()[0]
    for secret in [b"test-only", b"sk-1234567890", b"fake-CREDENTIAL"]:
        assert secret not in raw
    assert b"[redacted]" in raw


def test_long_tool_ids_keep_distinct_children(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="tools"))
    for index in range(3):
        tool = "x" * 256 + str(index)
        adapter.record(
            tmp_path, event("preToolUse", tool_use_id=tool, tool_name="Shell", tool_input=str(index))
        )
        adapter.record(
            tmp_path, event("postToolUse", tool_use_id=tool, tool_name="Shell", tool_output=str(index))
        )
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        raw = db.execute("select payload from batches").fetchone()[0]
    spans = ExportTraceServiceRequest.FromString(raw).resource_spans[0].scope_spans[0].spans
    assert len(spans) == 4
    assert len({s.span_id for s in spans}) == 4
    assert {
        json.loads(next(a.value.string_value for a in s.attributes if a.key == "traceroot.span.output"))
        for s in spans[1:]
    } == {"0", "1", "2"}


def test_invalid_persisted_rows_are_discarded_without_send(tmp_path, monkeypatch):
    import time
    from traceroot_cursor.cli import send_once

    def no_send(*args, **kwargs):
        raise AssertionError("invalid state must never reach the network")

    monkeypatch.setattr("urllib.request.OpenerDirector.open", no_send)
    config(tmp_path)
    for change in ["payload=null", "payload='text'", "next_attempt=null", "binding=null"]:
        adapter.record(tmp_path, event("beforeSubmitPrompt", change, prompt="synthetic"))
        adapter.record(tmp_path, event("stop", change, status="completed"))
        with adapter.state(tmp_path) as db:
            db.execute("update batches set " + change)
        send_once(tmp_path)
        with adapter.state(tmp_path) as db:
            assert db.execute("select count(*) from batches").fetchone() == (0,)
    adapter.record(tmp_path, event("beforeSubmitPrompt", "open", prompt="synthetic"))
    with adapter.state(tmp_path) as db:
        db.execute(
            "update turns set events=?", (json.dumps([{"event": "beforeSubmitPrompt", "time": 2**70}]),)
        )
        db.execute("update turns set updated=?", (time.time() - adapter.DAY - 1,))
    send_once(tmp_path)
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone() == (0,)
        assert db.execute("select count(*) from turns").fetchone() == (0,)


def test_installer_preserves_similar_unrelated_commands(tmp_path):
    import shlex
    from traceroot_cursor.cli import install

    home = tmp_path / "private"
    marker = f"-m traceroot_cursor.cli --home {shlex.quote(str(home))} hook"
    hooks = tmp_path / "hooks.json"
    sentinels = [
        {"command": "echo " + marker},
        {"command": "notpython " + marker},
        {"command": "python -c 'print(1)' " + marker},
    ]
    original = {"version": 1, "hooks": {"stop": sentinels}}
    hooks.write_text(json.dumps(original))
    install(home, hooks)
    install(home, hooks)
    assert json.loads(hooks.read_text())["hooks"]["stop"][:3] == sentinels
    install(home, hooks, remove=True)
    assert json.loads(hooks.read_text()) == original


def test_installer_detects_edits_during_backup(tmp_path, monkeypatch):
    import pytest
    from traceroot_cursor import cli

    home = tmp_path / "private"
    hooks = tmp_path / "hooks.json"
    hooks.write_text(json.dumps({"version": 1, "hooks": {}}))
    external = json.dumps({"version": 1, "hooks": {"stop": [{"command": "external"}]}})
    original_atomic = cli.atomic_json

    def edit_during_backup(path, data, **kwargs):
        original_atomic(path, data, **kwargs)
        if path.name.endswith(".traceroot-backup"):
            hooks.write_text(external)

    monkeypatch.setattr(cli, "atomic_json", edit_during_backup)
    with pytest.raises(ValueError, match="Hooks changed"):
        cli.install(home, hooks)
    assert hooks.read_text() == external


def test_delivery_deadline_terminates_and_reaps_owned_child(monkeypatch):
    import subprocess
    import sys
    import time
    from traceroot_cursor import transport

    original_popen = subprocess.Popen
    children = []

    def stalled_request(*args, **kwargs):
        child = original_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", stalled_request)
    monkeypatch.setattr(transport, "REQUEST_TIMEOUT", 0.1)
    started = time.monotonic()
    assert transport.deliver("https://example.invalid", "synthetic-key", b"synthetic") == (0, "")
    assert time.monotonic() - started < 1
    assert children[0].poll() is not None


def test_invalid_header_credentials_fail_closed(tmp_path):
    for key in ["has a space", "newline\n", "non-ascii-€", "x" * 8193]:
        config(tmp_path, api_key=key)
        assert adapter.read_config(tmp_path) is None


def test_nonfinite_json_numbers_are_not_persisted(tmp_path):
    import pytest

    for value in [float("nan"), float("inf"), float("-inf")]:
        with pytest.raises(ValueError):
            adapter.clean({"number": value}, "synthetic-key")


def test_null_batch_identity_is_removed_and_next_batch_can_progress(tmp_path, monkeypatch):
    import time
    from traceroot_cursor.cli import send_once

    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="valid"))
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        db.execute(
            "insert into batches values (?,?,?,?,?,?,?)",
            (None, adapter.read_config(tmp_path)["binding"], None, "bad", time.time(), 0, 0),
        )
    sends = []
    monkeypatch.setattr("traceroot_cursor.cli.deliver", lambda *args: sends.append(args[2]) or (200, ""))
    send_once(tmp_path)
    send_once(tmp_path)
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from batches").fetchone() == (0,)
        assert db.execute("select count from diagnostics where reason='invalid_batch'").fetchone() == (
            1,
        )
    assert len(sends) == 1


def test_same_column_schema_without_primary_key_is_rebuilt(tmp_path):
    import sqlite3

    config(tmp_path)
    with sqlite3.connect(tmp_path / "state.sqlite") as db:
        db.execute("create table diagnostics (reason text, count integer)")
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="fresh"))
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count from diagnostics where reason='database_reset'").fetchone() == (
            1,
        )
        assert db.execute("select count(*) from batches").fetchone() == (1,)


def test_metadata_cannot_persist_dedicated_credential(tmp_path):
    config(tmp_path)
    for payload in [
        event("beforeSubmitPrompt", prompt="safe", model_id="test-only"),
        event("preToolUse", tool_use_id="tool", tool_name="Bearer credential-shaped", model="test-only"),
        event("stop", status="completed"),
    ]:
        payload["conversation_id"] = "test-only"
        adapter.record(tmp_path, payload)
    with adapter.state(tmp_path) as db:
        raw = db.execute("select payload from batches").fetchone()[0]
    spans = ExportTraceServiceRequest.FromString(raw).resource_spans[0].scope_spans[0].spans
    assert len(spans) == 2
    assert b"test-only" not in raw
    assert b"credential-shaped" not in raw
    assert b"[redacted]" in raw
    assert next(
        a.value.string_value for a in spans[0].attributes if a.key == "traceroot.trace.session_id"
    ).startswith("redacted-")


def test_schema_token_boundaries_indexes_and_triggers_are_validated(tmp_path):
    import sqlite3

    variants = [
        ["create view diagnostics as select '' as reason, 0 as count"],
        ["create table diagnostics (reason textprimarykey, count integer)"],
        [
            "create table diagnostics (reason text primary key, count integer)",
            "create unique index unexpected_count on diagnostics(count)",
        ],
        [
            "create table diagnostics (reason text primary key, count integer)",
            "create trigger unexpected_trigger before insert on diagnostics begin select raise(abort,'unexpected'); end",
        ],
    ]
    for index, statements in enumerate(variants):
        home = tmp_path / str(index)
        config(home)
        with sqlite3.connect(home / "state.sqlite") as db:
            for statement in statements:
                db.execute(statement)
        adapter.record(home, event("beforeSubmitPrompt", prompt="fresh"))
        adapter.record(home, event("stop", status="completed"))
        with adapter.state(home) as db:
            assert db.execute(
                "select count from diagnostics where reason='database_reset'"
            ).fetchone() == (1,)
            assert db.execute("select count(*) from batches").fetchone() == (1,)


def test_null_expired_turn_identity_and_invalid_clock_progress(tmp_path):
    import time
    from traceroot_cursor.cli import send_once

    config(tmp_path)
    for malformed_events in [False, True]:
        adapter.record(tmp_path, event("beforeSubmitPrompt", str(malformed_events), prompt="discard"))
        with adapter.state(tmp_path) as db:
            db.execute("update turns set id=null,updated=?", (time.time() - adapter.DAY - 1,))
            if malformed_events:
                db.execute("update turns set events='[null]'")
        assert send_once(tmp_path) is None
        with adapter.state(tmp_path) as db:
            assert db.execute("select count(*) from turns").fetchone() == (0,)
            assert db.execute("select count(*) from batches").fetchone() == (0,)
    adapter.record(tmp_path, event("beforeSubmitPrompt", "clock", prompt="discard"))
    with adapter.state(tmp_path) as db:
        db.execute("update turns set updated=?", (float("inf"),))
    assert send_once(tmp_path) is None


def test_missing_or_invalid_namespace_discards_unbound_state(tmp_path):
    for index, value in enumerate([None, "invalid-namespace"]):
        home = tmp_path / str(index)
        config(home)
        adapter.record(home, event("beforeSubmitPrompt", prompt="old"))
        adapter.record(home, event("stop", status="completed"))
        with adapter.state(home) as db:
            if value is None:
                db.execute("delete from metadata where name='namespace'")
            else:
                db.execute("update metadata set value=? where name='namespace'", (value,))
        adapter.record(home, event("beforeSubmitPrompt", "new", prompt="fresh"))
        with adapter.state(home) as db:
            assert db.execute("select count(*) from batches").fetchone() == (0,)
            assert db.execute(
                "select count from diagnostics where reason='database_reset'"
            ).fetchone() == (1,)
            assert db.execute("select count(*) from turns").fetchone() == (1,)


def test_case_insensitive_state_objects_preserve_or_reject_correctly(tmp_path):
    import sqlite3
    from traceroot_cursor.cli import send_once

    for name, definition in [
        ("valid", "create table DIAGNOSTICS (REASON TEXT PRIMARY KEY, COUNT INTEGER)"),
        ("wrong-type", "create table DIAGNOSTICS (reason textprimarykey, count integer)"),
        ("view", "create view DIAGNOSTICS as select '' as reason, 0 as count"),
    ]:
        home = tmp_path / name
        config(home)
        adapter.record(home, event("beforeSubmitPrompt", prompt="preserve"))
        adapter.record(home, event("stop", status="completed"))
        with adapter.state(home) as db:
            before = db.execute("select payload from batches").fetchone()[0]
            namespace = db.execute("select value from metadata where name='namespace'").fetchone()[0]
        with sqlite3.connect(home / "state.sqlite") as db:
            db.execute("drop table diagnostics")
            db.execute(definition)
        if name == "valid":
            with adapter.state(home) as db:
                assert db.execute("select payload from batches").fetchone()[0] == before
                assert (
                    db.execute("select value from metadata where name='namespace'").fetchone()[0]
                    == namespace
                )
                assert db.execute("select count(*) from diagnostics").fetchone() == (0,)
        else:
            assert send_once(home) is None
            with adapter.state(home) as db:
                assert db.execute("select count(*) from batches").fetchone() == (0,)
                assert db.execute(
                    "select count from diagnostics where reason='database_reset'"
                ).fetchone() == (1,)


def scoped_event(kind, generation="a", **fields):
    return event(kind, generation, workspace_roots=["/synthetic/workspace"], **fields)


def stored_spans(home):
    with adapter.state(home) as db:
        batches = db.execute("select payload from batches order by created").fetchall()
    return [
        ExportTraceServiceRequest.FromString(raw).resource_spans[0].scope_spans[0].spans
        for (raw,) in batches
    ]


def span_attributes(span):
    return {item.key: item.value.string_value for item in span.attributes}


def test_conversation_generation_tools_keep_two_turns_and_root_model(tmp_path):
    config(tmp_path)
    for generation in ["a", "b"]:
        adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", generation, model_id="root-model"))
        for suffix in ["read", "shell"]:
            adapter.record(
                tmp_path,
                scoped_event(
                    "preToolUse",
                    "conversation",
                    tool_use_id=generation + suffix,
                    tool_name=suffix,
                    model_id="untrusted-tool-model",
                ),
            )
        adapter.record(tmp_path, scoped_event("stop", "conversation", status="completed"))
        with adapter.state(tmp_path) as db:
            assert db.execute("select count(*) from turns").fetchone() == (1,)
        for suffix, terminal in [("read", "postToolUse"), ("shell", "postToolUseFailure")]:
            adapter.record(
                tmp_path,
                scoped_event(
                    terminal,
                    "conversation",
                    tool_use_id=generation + suffix,
                    tool_name=suffix,
                    tool_output="result",
                    error_message="failure",
                ),
            )
        adapter.record(tmp_path, scoped_event("stop", generation, status="completed"))
    turns = stored_spans(tmp_path)
    assert len(turns) == 2 and turns[0][0].trace_id != turns[1][0].trace_id
    for spans in turns:
        assert len(spans) == 3
        assert span_attributes(spans[0])["gen_ai.request.model"] == "root-model"
        assert spans[1].status.code != 2 and spans[2].status.code == 2
        for child in spans[1:]:
            assert child.parent_span_id == spans[0].span_id
            assert span_attributes(child)["traceroot.cursor.correlation"] == "prompt_window"
            assert span_attributes(child)["traceroot.cursor.correlation_inferred"] == "true"


def test_late_owned_tool_never_moves_to_new_turn_or_changes_frozen_batch(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="old"))
    adapter.record(tmp_path, scoped_event("stop", status="aborted"))
    with adapter.state(tmp_path) as db:
        original = db.execute("select payload from batches").fetchone()[0]
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "b"))
    for generation in ["conversation", "b"]:
        adapter.record(
            tmp_path,
            scoped_event(
                "postToolUse",
                generation,
                tool_use_id="old",
                tool_output="late private output",
                duration=1,
            ),
        )
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="new"))
    adapter.record(tmp_path, scoped_event("postToolUse", "conversation", tool_use_id="new"))
    adapter.record(tmp_path, scoped_event("stop", "b", status="completed"))
    turns = stored_spans(tmp_path)
    assert len(turns[0]) == len(turns[1]) == 2
    assert span_attributes(turns[0][1])["traceroot.cursor.outcome"] == "unfinished"
    assert all("late private output" not in str(span) for turn in turns for span in turn)
    with adapter.state(tmp_path) as db:
        assert db.execute("select payload from batches order by created").fetchone()[0] == original


def test_fallback_requires_observed_start_and_unambiguous_workspace(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt"))
    adapter.record(
        tmp_path,
        scoped_event(
            "postToolUse", "conversation", tool_use_id="orphan", duration=5, tool_output="unattributed"
        ),
    )
    adapter.record(tmp_path, event("preToolUse", "conversation", tool_use_id="no-workspace"))
    adapter.record(tmp_path, scoped_event("preToolUse", "unknown", tool_use_id="unknown"))
    adapter.record(
        tmp_path,
        event(
            "preToolUse",
            "conversation",
            tool_use_id="wrong-workspace",
            workspace_roots=["/synthetic/other"],
        ),
    )
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "b"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="ambiguous"))
    adapter.record(tmp_path, scoped_event("preToolUse", "a", tool_use_id="direct"))
    adapter.record(tmp_path, scoped_event("postToolUse", "a", tool_use_id="direct"))
    for generation in ["a", "b"]:
        adapter.record(tmp_path, scoped_event("stop", generation, status="completed"))
    assert [len(turn) for turn in stored_spans(tmp_path)] == [2, 1]


def test_known_tool_workspace_mismatch_and_direct_reuse_are_separate(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt"))
    adapter.record(tmp_path, scoped_event("preToolUse", tool_use_id="reused"))
    adapter.record(
        tmp_path,
        event(
            "postToolUse",
            "conversation",
            tool_use_id="reused",
            workspace_roots=["/synthetic/other"],
            tool_output="wrong",
        ),
    )
    adapter.record(tmp_path, scoped_event("stop", status="completed"))
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "b"))
    adapter.record(tmp_path, scoped_event("preToolUse", "b", tool_use_id="reused"))
    adapter.record(
        tmp_path,
        scoped_event("postToolUse", "conversation", tool_use_id="reused", tool_output="ambiguous"),
    )
    adapter.record(
        tmp_path, scoped_event("postToolUse", "b", tool_use_id="reused", tool_output="direct result")
    )
    adapter.record(tmp_path, scoped_event("stop", "b", status="completed"))
    first, second = stored_spans(tmp_path)
    assert len(first) == len(second) == 2
    assert span_attributes(first[1])["traceroot.cursor.outcome"] == "unfinished"
    assert span_attributes(second[1])["traceroot.span.output"] == '"direct result"'
    assert span_attributes(second[1])["traceroot.cursor.correlation"] == "generation"


def test_tool_ownership_survives_policy_purge_without_content(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", prompt="old private content"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="old"))
    config(tmp_path, capture_content=False)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "b", prompt="metadata canary"))
    adapter.record(
        tmp_path,
        scoped_event(
            "postToolUseFailure",
            "conversation",
            tool_use_id="old",
            error_message="late canary",
            duration=1,
        ),
    )
    adapter.record(
        tmp_path,
        scoped_event("preToolUse", "conversation", tool_use_id="new", tool_input="metadata canary"),
    )
    adapter.record(
        tmp_path,
        scoped_event(
            "postToolUseFailure", "conversation", tool_use_id="new", error_message="metadata canary"
        ),
    )
    adapter.record(tmp_path, scoped_event("stop", "b", status="completed"))
    turns = stored_spans(tmp_path)
    assert len(turns) == 1 and len(turns[0]) == 2
    assert "canary" not in str(turns) and "old private content" not in str(turns)
    assert turns[0][1].status.code == 2
    with adapter.state(tmp_path) as db:
        owners = str(db.execute("select * from tools").fetchall())
        assert "private" not in owners and "canary" not in owners
        assert "/synthetic" not in owners and "conversation" not in owners


def test_tool_ownership_is_bounded_and_expires(tmp_path, monkeypatch):
    import time

    config(tmp_path)
    monkeypatch.setattr(adapter, "MAX_TOOLS", 2)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt"))
    for tool in ["one", "two", "three"]:
        adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id=tool))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from tools").fetchone() == (2,)
        assert db.execute("select count from diagnostics where reason='tool_limit'").fetchone() == (1,)
        db.execute("update tools set expires=?", (time.time() - 1,))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="three"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from tools").fetchone() == (1,)


def test_ownership_schema_upgrade_preserves_batches_and_requires_namespace(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt"))
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        original = db.execute("select payload from batches").fetchone()[0]
        namespace = db.execute("select value from metadata where name='namespace'").fetchone()
        db.execute("drop table tools")
    with adapter.state(tmp_path) as db:
        assert db.execute("select payload from batches").fetchone()[0] == original
        assert db.execute("select value from metadata where name='namespace'").fetchone() == namespace
        assert db.execute("select count(*) from tools").fetchone() == (0,)
        db.execute("delete from batches")
        db.execute("delete from terminal")
        db.execute("insert into tools values (?,?,?,?)", ("a" * 64, "b" * 64, "c" * 64, 10**10))
        db.execute("delete from metadata")
    adapter.record(tmp_path, event("beforeSubmitPrompt", "fresh"))
    with adapter.state(tmp_path) as db:
        assert db.execute("select count(*) from tools").fetchone() == (0,)
        assert db.execute("select count from diagnostics where reason='database_reset'").fetchone() == (
            1,
        )


def test_invalid_owner_becomes_ambiguity_marker_without_reparenting(tmp_path):
    import time

    config(tmp_path)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="old"))
    adapter.record(tmp_path, scoped_event("stop", status="aborted"))
    with adapter.state(tmp_path) as db:
        db.execute("update tools set turn='invalid',workspace='private-path',expires=?", (float("inf"),))
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "b"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="old"))
    adapter.record(tmp_path, scoped_event("stop", "b", status="completed"))
    assert [len(turn) for turn in stored_spans(tmp_path)] == [2, 1]
    with adapter.state(tmp_path) as db:
        turn, workspace, expires = db.execute("select turn,workspace,expires from tools").fetchone()
        assert turn == workspace == "" and time.time() < expires <= time.time() + adapter.DAY


def test_negative_owner_expiry_cannot_reassign_an_old_tool(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="old"))
    adapter.record(tmp_path, scoped_event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        db.execute("update tools set expires=-1")
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "b"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="old"))
    adapter.record(tmp_path, scoped_event("postToolUse", "conversation", tool_use_id="old"))
    adapter.record(tmp_path, scoped_event("stop", "b", status="completed"))
    assert [len(turn) for turn in stored_spans(tmp_path)] == [2, 1]


def test_invalid_candidate_identity_cannot_poison_next_prompt(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt"))
    with adapter.state(tmp_path) as db:
        db.execute("update turns set id=null")
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="discard"))
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "b"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="valid"))
    adapter.record(tmp_path, scoped_event("stop", "b", status="completed"))
    assert len(stored_spans(tmp_path)[0]) == 2


def test_terminal_conversation_id_does_not_block_later_degraded_tools(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "conversation"))
    adapter.record(tmp_path, scoped_event("stop", "conversation", status="completed"))
    adapter.record(tmp_path, scoped_event("beforeSubmitPrompt", "b"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="new"))
    adapter.record(tmp_path, scoped_event("postToolUse", "conversation", tool_use_id="new"))
    adapter.record(tmp_path, scoped_event("stop", "b", status="completed"))
    assert [len(turn) for turn in stored_spans(tmp_path)] == [1, 2]


def test_legacy_prompt_has_no_fallback_and_long_tool_ids_remain_distinct(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt"))
    adapter.record(tmp_path, scoped_event("preToolUse", "conversation", tool_use_id="no-context"))
    for tool in [None, "", 17]:
        adapter.record(tmp_path, event("preToolUse", tool_use_id=tool))
    for tool in ["x" * 1000 + "one", "x" * 1000 + "two"]:
        adapter.record(tmp_path, event("preToolUse", tool_use_id=tool))
        adapter.record(tmp_path, event("postToolUse", tool_use_id=tool))
    adapter.record(tmp_path, event("stop", status="completed"))
    spans = stored_spans(tmp_path)[0]
    assert len(spans) == 3 and spans[1].span_id != spans[2].span_id


@pytest.mark.parametrize(
    "content,extra,message,kind",
    [
        (True, {"error_message": "exit 1", "failure_type": "timeout"}, "exit 1", "timeout"),
        (True, {"error_message": "x" * 5000}, "x" * adapter.MAX_STATUS, "error"),
        (True, {"error_message": "password=hunter2"}, "[redacted]", "error"),
        (True, {"failure_type": "Not a type"}, "Tool call failed: error", "error"),
        (
            False,
            {"error_message": "private text", "failure_type": "permission_denied"},
            "Tool call failed: permission_denied",
            "permission_denied",
        ),
    ],
)
def test_failed_tool_reports_status_message_and_exception_type(tmp_path, content, extra, message, kind):
    config(tmp_path, capture_content=content)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="hello"))
    tool = {"tool_use_id": "tool", "tool_name": "Shell"}
    adapter.record(tmp_path, event("preToolUse", **tool))
    adapter.record(tmp_path, event("postToolUseFailure", duration=1, **tool, **extra))
    adapter.record(tmp_path, event("stop", status="completed"))
    root, child = stored_spans(tmp_path)[0]
    assert root.name == "Cursor Turn" and root.status.code != 2 and not root.events
    assert child.status.code == 2 and child.status.message == message
    assert [e.name for e in child.events] == ["exception"]
    assert child.events[0].time_unix_nano == child.end_time_unix_nano
    assert {a.key: a.value.string_value for a in child.events[0].attributes} == {"exception.type": kind}
    assert ("error.message" in span_attributes(child)) == (content and "error_message" in extra)
    assert "private text" not in str(child)


def test_batch_scope_names_the_package_and_version(tmp_path):
    config(tmp_path)
    adapter.record(tmp_path, event("beforeSubmitPrompt", prompt="hello"))
    adapter.record(tmp_path, event("stop", status="completed"))
    with adapter.state(tmp_path) as db:
        payload = db.execute("select payload from batches").fetchone()[0]
    scope = ExportTraceServiceRequest.FromString(payload).resource_spans[0].scope_spans[0].scope
    assert (scope.name, scope.version) == ("traceroot-cursor", adapter.package_version())
