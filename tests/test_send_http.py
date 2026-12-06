"""The real OTLP exporter against a local HTTP server: what the stop hook posts
and how the server's answer decides whether a turn stays pending."""

import gzip
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from traceroot_cursor import emit, state

CID = "c1"


@pytest.fixture
def server(isolated, monkeypatch):
    """Local stand-in for traceroot. Set `status` to choose the answer."""
    got: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        status = 200

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            req = ExportTraceServiceRequest()
            req.ParseFromString(body)
            got.append({"path": self.path, "auth": self.headers["Authorization"], "req": req})
            self.send_response(Handler.status)
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("TRACEROOT_HOST_URL", f"http://127.0.0.1:{srv.server_port}/")
    monkeypatch.setattr(emit, "_resolve_git", lambda payload, st: ("o/r", "abc"))
    yield Handler, got
    srv.shutdown()
    srv.server_close()


def turn(gid, text):
    base = {"conversation_id": CID, "generation_id": gid}
    emit.dispatch({**base, "hook_event_name": "beforeSubmitPrompt", "prompt": text})
    emit.dispatch({**base, "hook_event_name": "stop", "status": "completed"})


def span_names(post):
    return sorted(
        s.name for rs in post["req"].resource_spans for ss in rs.scope_spans for s in ss.spans
    )


def test_accepted_post_marks_turn_sent(server):
    _, got = server

    turn("g1", "hi")

    assert [(p["path"], p["auth"], span_names(p)) for p in got] == [
        ("/api/v1/public/traces", "Bearer test-key", ["Cursor Turn", "cursor-agent"])
    ]
    assert (state.load_state(CID).emitted_keys, state.list_pending()) == (["g1"], [])


def test_rejected_post_keeps_turn_pending(server):
    handler, _ = server
    handler.status = 400

    turn("g1", "hi")

    assert [r["key"] for r in state.list_pending()] == ["g1"]
    assert state.load_state(CID).emitted_keys == []
