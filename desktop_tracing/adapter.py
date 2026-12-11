"""Local desktop turn capture and durable delivery."""

import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

DAY = 86400
MAX_TURN = 1024 * 1024
MAX_QUEUE = 20 * MAX_TURN
POLICY = "2:content-16KiB:structured-secret-redaction:24h"
CONTENT_FIELDS = ("prompt", "text", "tool_input", "tool_output", "error_message")
EVENTS = {
    "beforeSubmitPrompt",
    "preToolUse",
    "postToolUse",
    "postToolUseFailure",
    "afterAgentResponse",
    "sessionEnd",
    "stop",
}
SECRET = re.compile(
    r"(?i)(bearer\s+[^\s\"',;]+|(?:sk|tr)-[a-z0-9_-]{8,}|"
    r"(?:api[_-]?key|password|token)[\"']?\s*[:=]\s*[\"']?[^\s\"',;}]+)"
)
SECRET_FIELD = re.compile(r"(?i)^(?:api[_-]?key|password|token|authorization|secret)$")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def read_config(home: Path) -> dict[str, Any] | None:
    try:
        path = home / "config.json"
        if path.is_symlink() or path.stat().st_mode & 0o077:
            return None
        config = json.loads(path.read_text())
        if not isinstance(config, dict) or config.get("enabled") is not True:
            return None
        key = config["key"]
        url = urlsplit(config["endpoint"])
        if (
            not isinstance(key, str)
            or not key
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            return None
        if not url.hostname or (
            url.scheme != "https"
            and not (
                url.scheme == "http"
                and url.hostname in ("localhost", "127.0.0.1", "::1")
                and config.get("loopback_test") is True
            )
        ):
            return None
        if url.path not in ("", "/", "/api/v1/public/traces"):
            return None
        host = url.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        port = url.port or (443 if url.scheme == "https" else 80)
        endpoint = f"{url.scheme}://{host}:{port}/api/v1/public/traces"
        content = config.get("content", True)
        if not isinstance(content, bool):
            return None
        binding = json.dumps([endpoint, digest(key), content, POLICY], separators=(",", ":"))
        return {"key": key, "endpoint": endpoint, "content": content, "binding": binding}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


@contextmanager
def state(home: Path) -> Iterator[sqlite3.Connection]:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.is_symlink():
        raise ValueError("invalid state directory")
    home.chmod(0o700)
    db_path = home / "state.sqlite"
    if db_path.is_symlink():
        raise ValueError("invalid state path")
    db = sqlite3.connect(db_path, timeout=0.1)
    db_path.chmod(0o600)
    try:
        db.execute("pragma secure_delete=ON")
        db.executescript("""
        create table if not exists metadata (name text primary key, value text);
        create table if not exists turns (id text primary key, session text, binding text,
          events text, updated real);
        create table if not exists batches (id text primary key, binding text, payload blob,
          checksum text, created real, attempts integer, next_attempt real);
        create table if not exists terminal (id text primary key, expires real);
        create table if not exists diagnostics (reason text primary key, count integer);
        """)
        db.execute("begin immediate")
        yield db
        db.commit()
    finally:
        db.close()


def count(db: sqlite3.Connection, reason: str, amount: int = 1) -> None:
    if amount:
        db.execute(
            "insert into diagnostics values (?,?) on conflict(reason) do update set count=count+excluded.count",
            (reason, amount),
        )


def reconcile(db: sqlite3.Connection, config: dict[str, Any] | None, now: float) -> None:
    binding = config["binding"] if config else ""
    db.execute(
        "insert or ignore into terminal select id,? from turns where binding != ?", (now + DAY, binding)
    )
    for table in ("turns", "batches"):
        count(
            db,
            "policy_invalidated",
            db.execute(f"delete from {table} where binding != ?", (binding,)).rowcount,
        )
    count(
        db,
        "retry_expired",
        db.execute("delete from batches where created < ? or attempts >= 20", (now - DAY,)).rowcount,
    )
    db.execute("delete from terminal where expires < ?", (now,))


def clean(value: Any, key: str) -> str:
    def redact(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                name: "[redacted]" if SECRET_FIELD.fullmatch(name) else redact(content)
                for name, content in item.items()
            }
        if isinstance(item, list):
            return [redact(content) for content in item]
        if isinstance(item, str):
            return (
                SECRET.sub("[redacted]", item.replace(key, "[redacted]"))
                .encode(errors="replace")
                .decode()
            )
        return item

    text = json.dumps(redact(value), ensure_ascii=False)
    if len(text.encode()) <= 16384:
        return text
    # Bound the encoded JSON, including its escaping and truncation marker.
    low, high = 0, min(len(text), 16384)
    while low < high:
        middle = (low + high + 1) // 2
        if len(json.dumps(text[:middle] + " [truncated]", ensure_ascii=False).encode()) <= 16384:
            low = middle
        else:
            high = middle - 1
    return json.dumps(text[:low] + " [truncated]", ensure_ascii=False)


def observation(payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    result = {"event": payload["hook_event_name"], "time": time.time_ns()}
    for field in ("tool_use_id", "tool_name", "model", "model_id", "status"):
        value = payload.get(field)
        if isinstance(value, str):
            result[field] = value[:256]
    duration = payload.get("duration")
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and 0 <= duration <= DAY * 1000
    ):
        result["duration"] = duration
    if config["content"]:
        for field in CONTENT_FIELDS:
            if field in payload:
                result[field] = clean(payload[field], config["key"])
    return result


def make_batch(turn_id: str, session: str, events: list[dict[str, Any]], outcome: str) -> bytes:
    req = ExportTraceServiceRequest()
    scope = req.resource_spans.add().scope_spans.add()
    scope.scope.name = "traceroot.desktop"
    trace = bytes.fromhex(turn_id[:32])
    start = events[0]["time"]
    end = max(event["time"] for event in events)

    def span(
        name: str,
        kind: str,
        identity: str,
        begin: int,
        finish: int,
        attrs: dict[str, str],
        parent: bytes = b"",
    ) -> Any:
        item = scope.spans.add(
            trace_id=trace,
            span_id=bytes.fromhex(digest(turn_id + identity)[:16]),
            parent_span_id=parent,
            name=name,
            start_time_unix_nano=begin,
            end_time_unix_nano=max(begin, finish),
        )
        attrs = {"traceroot.span.type": kind, "traceroot.trace.session_id": session, **attrs}
        for k, v in attrs.items():
            item.attributes.add(key=k).value.string_value = v
        path = item.attributes.add(key="traceroot.span.path").value.array_value
        if parent:
            path.values.add().string_value = "Desktop turn"
            item.attributes.add(
                key="traceroot.span.ids_path"
            ).value.array_value.values.add().string_value = parent.hex()
        path.values.add().string_value = name
        return item

    attrs = {"traceroot.desktop.outcome": outcome}
    if outcome == "interrupted":
        attrs["traceroot.desktop.inferred"] = "true"
    for event in events:
        if event["event"] == "beforeSubmitPrompt" and "prompt" in event:
            attrs["traceroot.span.input"] = event["prompt"]
        if event["event"] == "afterAgentResponse" and "text" in event:
            attrs["traceroot.span.output"] = event["text"]
        model = event.get("model_id") or event.get("model")
        if model:
            attrs["gen_ai.request.model"] = model
    root = span("Desktop turn", "AGENT", "root", start, end, attrs)
    if outcome == "error":
        root.status.code = 2
    starts: dict[str, dict[str, Any]] = {}
    finished: set[str] = set()
    for event in events:
        tool = event.get("tool_use_id")
        if not tool:
            continue
        if event["event"] == "preToolUse":
            starts.setdefault(tool, event)
        elif event["event"] in ("postToolUse", "postToolUseFailure") and tool not in finished:
            begin = starts.get(tool)
            if begin is None and "duration" not in event:
                continue
            started = (
                begin["time"] if begin else max(start, event["time"] - int(event["duration"] * 1e6))
            )
            values = {}
            for field, attr in (
                ("tool_input", "traceroot.span.input"),
                ("tool_output", "traceroot.span.output"),
                ("error_message", "error.message"),
            ):
                value = event.get(field) or (begin or {}).get(field)
                if value is not None:
                    values[attr] = value
            child = span(
                event.get("tool_name", "Tool"),
                "TOOL",
                "tool:" + tool,
                started,
                event["time"],
                values,
                root.span_id,
            )
            if event["event"] == "postToolUseFailure":
                child.status.code = 2
            finished.add(tool)
    for tool, begin in starts.items():
        if tool not in finished:
            values = {
                "traceroot.desktop.outcome": "unfinished",
                "traceroot.desktop.end_inferred": "true",
            }
            if "tool_input" in begin:
                values["traceroot.span.input"] = begin["tool_input"]
            span(
                begin.get("tool_name", "Tool"),
                "TOOL",
                "tool:" + tool,
                begin["time"],
                end,
                values,
                root.span_id,
            )
    return req.SerializeToString()


def seal(
    db: sqlite3.Connection,
    identity: str,
    session: str,
    binding: str,
    events: list[dict[str, Any]],
    outcome: str,
    now: float,
) -> None:
    payload = make_batch(identity, session, events, outcome)
    total = db.execute("select coalesce(sum(length(payload)),0) from batches").fetchone()[0]
    if len(payload) <= MAX_TURN and total + len(payload) <= MAX_QUEUE:
        db.execute(
            "insert or ignore into batches values (?,?,?,?,?,?,?)",
            (identity, binding, payload, hashlib.sha256(payload).hexdigest(), now, 0, now),
        )
    else:
        count(db, "queue_limit")
    db.execute("insert or ignore into terminal values (?,?)", (identity, now + DAY))
    db.execute("delete from turns where id=?", (identity,))


def recover(db: sqlite3.Connection, config: dict[str, Any] | None, now: float) -> None:
    reconcile(db, config, now)
    for identity, session, binding, raw in db.execute(
        "select id,session,binding,events from turns where updated < ?", (now - DAY,)
    ).fetchall():
        try:
            events = json.loads(raw)
            if not isinstance(events, list) or not events:
                raise ValueError("invalid events")
            seal(db, identity, session, binding, events, "interrupted", now)
        except (ValueError, TypeError, KeyError):
            count(db, "invalid_state")
            db.execute("delete from turns where id=?", (identity,))


def record(home: Path, payload: dict[str, Any]) -> None:
    now = time.time()
    with state(home) as db:
        config = read_config(home)
        recover(db, config, now)
        if config is None or payload.get("hook_event_name") not in EVENTS:
            return
        session, generation = payload.get("conversation_id"), payload.get("generation_id")
        if (
            not isinstance(session, str)
            or not session
            or not isinstance(generation, str)
            or not generation
            or len(session) > 256
            or len(generation) > 256
        ):
            return
        namespace = db.execute("select value from metadata where name='namespace'").fetchone()
        if namespace is None:
            namespace = (os.urandom(16).hex(),)
            db.execute("insert into metadata values ('namespace',?)", namespace)
        identity = digest(json.dumps([namespace[0], session, generation]))
        if db.execute("select 1 from terminal where id=?", (identity,)).fetchone():
            return
        row = db.execute("select events from turns where id=?", (identity,)).fetchone()
        if row is None and payload["hook_event_name"] != "beforeSubmitPrompt":
            return
        events = json.loads(row[0]) if row else []
        events.append(observation(payload, config))
        raw = json.dumps(events, ensure_ascii=False)
        total = db.execute(
            "select coalesce(sum(length(cast(events as blob))),0) from turns where id != ?", (identity,)
        ).fetchone()[0]
        total += db.execute("select coalesce(sum(length(payload)),0) from batches").fetchone()[0]
        if len(raw.encode()) > MAX_TURN or total + len(raw.encode()) > MAX_QUEUE:
            count(db, "capture_limit")
            db.execute("delete from turns where id=?", (identity,))
            db.execute("insert or ignore into terminal values (?,?)", (identity, now + DAY))
            return
        if payload["hook_event_name"] == "stop" and payload.get("status") in (
            "completed",
            "aborted",
            "error",
        ):
            seal(db, identity, session, config["binding"], events, payload["status"], now)
        elif payload["hook_event_name"] == "sessionEnd":
            seal(db, identity, session, config["binding"], events, "interrupted", now)
        else:
            db.execute(
                "insert or replace into turns values (?,?,?,?,?)",
                (identity, session, config["binding"], raw, now),
            )
