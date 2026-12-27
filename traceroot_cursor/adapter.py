"""Local desktop turn capture and durable delivery."""

import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

PACKAGE = "traceroot-cursor"
DAY = 86400
MAX_TURN = 1024 * 1024
MAX_QUEUE = 20 * MAX_TURN
MAX_TOOLS = 4096
MAX_ATTEMPTS = 20
MAX_STATUS = 2000
POLICY = "13:content-16KiB:metadata-secret-redaction:24h"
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
TOOL_EVENTS = {"preToolUse", "postToolUse", "postToolUseFailure"}
SECRET_NAME = r"(?:api[_-]?key|(?:access|private)[_-]?key|password|passwd|token|authorization|secret)"
ASSIGNMENT = r"""[\\"']*\s*(?::=|=>|[:=])\s*"""
SECRET_ASSIGNMENT = SECRET_NAME + ASSIGNMENT
QUOTED = (
    r"""[bu]?(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|"""
    r"""\\"[^\s\\"',;}]*\\"|\\'[^\s\\"',;}]*\\'|"""
    r"""\\+["'][^\r\n]*|["'][^\r\n]*)"""
)
BARE = r"""[^\s"',;}]+"""
# Keep later credential labels available for their own value-redaction match.
# The length bound keeps long unbroken text linear.
LABEL = r"""[\\"']*[a-z0-9_.=:-]{0,128}""" + SECRET_NAME
VALUE_GUARD = "(?!" + LABEL + ASSIGNMENT + ")"
# A quoted string is a label only when its closing quote precedes the operator.
QUOTED_GUARD = "(?!" + LABEL + r"""[\\"']+\s*(?::=|=>|[:=]))"""
AUTH_PARAMETER = r"[a-z_][a-z0-9_.-]*" + ASSIGNMENT
AUTH_ATOM = "(?:" + QUOTED_GUARD + QUOTED + "|" + VALUE_GUARD + BARE + ")"
AUTH_VALUE = (
    r"(?:(?:Basic|Bearer|Token|ApiKey|Digest)\s+(?:"
    + AUTH_PARAMETER
    + r")?)+"
    + AUTH_ATOM
    + r"(?:[ \t]*,[ \t]*"
    + AUTH_PARAMETER
    + AUTH_ATOM
    + ")*"
)
SCHEME_VALUE = r"(?:Basic|Bearer)\s+" + VALUE_GUARD + BARE
SECRET = re.compile(
    r"(?i)(bearer\s+"
    + VALUE_GUARD
    + r"""[^\s"',;]+|(?:sk|tr)-[a-z0-9_-]{8,}|"""
    + "authorization"
    + ASSIGNMENT
    + AUTH_VALUE
    + "|"
    + SECRET_ASSIGNMENT
    + "(?:"
    + QUOTED_GUARD
    + QUOTED
    + "|"
    + VALUE_GUARD
    + "(?:"
    + SCHEME_VALUE
    + "|"
    + BARE
    + ")))"
)
SECRET_FIELD = re.compile("(?i)(?:" + SECRET_NAME + "|cookie)$")
PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL
)
# Credentials recognized by their own shape rather than by a field name.
SHAPED_SECRET = re.compile(
    r"(?i)\b(?:gh[pousr]_|github_pat_)[a-z0-9_]{8,}|"
    r"""\b(?:set-)?cookie:[ \t]*[^\s=;,"']+=[^\r\n"']*"""
)
URL_PASSWORD = re.compile(r"""(://[^\s:/@"']{0,256}:)[^\s/@"']{1,1024}(?=@)""")
# A marker followed by an expression is not a finished scalar value.
SCALAR_MARKER = (
    r"\[[a-z_][a-z0-9_-]*\]"
    r"(?=[ \t]*(?:$|[\r\n,;}])|[ \t]+"
    r"(?!(?:and|or|if|else|in|is|not|for)\b|[a-z]*[\"'])[a-z0-9_])"
)
SECRET_CONTAINER = re.compile("(?i)" + SECRET_ASSIGNMENT + r"(?=[{\[])(?!" + SCALAR_MARKER + ")")
REDACTION_MARKER = re.compile(r"(?i)\[(?:redacted|filtered|hidden|removed|masked)\]")
TABLES = {
    "metadata": "name text primary key, value text",
    "turns": "id text primary key, session text, binding text, events text, updated real",
    "batches": "id text primary key, binding text, payload blob, checksum text, created real, "
    "attempts integer, next_attempt real",
    "terminal": "id text primary key, expires real",
    "diagnostics": "reason text primary key, count integer",
    "tools": "id text primary key, turn text, workspace text, expires real",
}
SQL_TOKENS = re.compile(r"[a-z_][a-z_0-9]*|[^ \t\r\n\f]")


class InvalidStateSchema(ValueError):
    """The persisted tables do not have the supported shape."""


def open_database(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=0.1)
    path.chmod(0o600)
    try:
        db.execute("pragma secure_delete=ON")
        for name, columns in TABLES.items():
            existing = db.execute(
                "select type from sqlite_master where name=? collate nocase", (name,)
            ).fetchone()
            if existing and existing[0] != "table":
                raise InvalidStateSchema("invalid state object")
            db.execute(f"create table if not exists {name} ({columns})")
            definition = db.execute(
                "select sql from sqlite_master where type='table' and name=? collate nocase", (name,)
            ).fetchone()
            if not definition or not isinstance(definition[0], str):
                raise InvalidStateSchema("missing state definition")
            actual = definition[0]
            expected = f"create table {name} ({columns})"
            if SQL_TOKENS.findall(actual.lower()) != SQL_TOKENS.findall(expected.lower()):
                raise InvalidStateSchema("invalid state schema")
            indexes = list(db.execute(f"pragma index_list({name})"))
            if len(indexes) != 1 or indexes[0][2] != 1 or indexes[0][3] != "pk" or indexes[0][4] != 0:
                raise InvalidStateSchema("invalid state indexes")
        if db.execute("select 1 from sqlite_master where type='trigger' limit 1").fetchone():
            raise InvalidStateSchema("invalid state triggers")
        namespace = db.execute("select value from metadata where name='namespace'").fetchone()
        if namespace is None:
            if db.execute(
                "select 1 from turns union all select 1 from batches union all select 1 from terminal "
                "union all select 1 from tools limit 1"
            ).fetchone():
                raise InvalidStateSchema("missing installation identity")
        elif not isinstance(namespace[0], str) or re.fullmatch(r"[a-f0-9]{32}", namespace[0]) is None:
            raise InvalidStateSchema("invalid installation identity")
        db.commit()
        return db
    except Exception:
        db.close()
        raise


def corrupt_database(error: Exception) -> bool:
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    return isinstance(error, InvalidStateSchema) or code in (
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    )


def reset_database(path: Path) -> sqlite3.Connection:
    # The state lock protects every adapter connection during replacement.
    # Invalid payloads are discarded rather than retained in another copy.
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    db = open_database(path)
    db.execute("insert into diagnostics values ('database_reset',1)")
    db.commit()
    return db


def package_version() -> str:
    # Imported on use: most hook calls never need it.
    from importlib.metadata import version

    return version(PACKAGE)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def parse_config(config: Any) -> dict[str, Any] | None:
    try:
        if not isinstance(config, dict) or config.get("enabled") is not True:
            return None
        key = config["api_key"]
        url = urlsplit(config["host_url"])
        if (
            not isinstance(key, str)
            or not key
            or len(key) > 8192
            or any(not "!" <= character <= "~" for character in key)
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
        content = config.get("capture_content", True)
        if not isinstance(content, bool):
            return None
        binding = json.dumps([endpoint, digest(key), content, POLICY], separators=(",", ":"))
        return {
            "api_key": key,
            "endpoint": endpoint,
            "capture_content": content,
            "binding": binding,
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def read_config(home: Path) -> dict[str, Any] | None:
    try:
        path = home / "config.json"
        if path.is_symlink() or path.stat().st_mode & 0o077:
            return None
        return parse_config(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError):
        return None


@contextmanager
def state(home: Path) -> Iterator[sqlite3.Connection]:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.is_symlink():
        raise ValueError("invalid state directory")
    home.chmod(0o700)
    db_path = home / "state.sqlite"
    if any(Path(str(db_path) + suffix).is_symlink() for suffix in ("", "-journal", "-wal", "-shm")):
        raise ValueError("invalid state path")
    fd = os.open(home / "state.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lock:
        deadline = time.monotonic() + 0.1
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.001)
        try:
            db = open_database(db_path)
        except (sqlite3.DatabaseError, InvalidStateSchema) as error:
            if not corrupt_database(error):
                raise
            db = reset_database(db_path)
        try:
            db.execute("begin immediate")
            yield db
            db.commit()
        except sqlite3.DatabaseError as error:
            db.close()
            if corrupt_database(error):
                reset_database(db_path).close()
            raise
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
        "insert or ignore into terminal select id,? from turns where binding is not ?",
        (now + DAY, binding),
    )
    for table in ("turns", "batches"):
        count(
            db,
            "policy_invalidated",
            db.execute(f"delete from {table} where binding is not ?", (binding,)).rowcount,
        )
    # Hooks also reconcile while the sender is waiting for a response.
    count(
        db,
        "retry_expired",
        db.execute(
            "delete from batches where (created < ? or attempts >= ?) "
            "and not exists (select 1 from metadata where name='in_flight' and value=batches.id)",
            (now - DAY, MAX_ATTEMPTS),
        ).rowcount,
    )
    db.execute("delete from terminal where expires < ?", (now,))
    count(
        db,
        "invalid_state",
        db.execute(
            "delete from tools where typeof(id) != 'text' or length(id) != 64 or id glob '*[^0-9a-f]*'"
        ).rowcount,
    )
    # Invalid ownership becomes a content-free ambiguity marker, not a fresh
    # opportunity to associate an old callback with a different turn.
    count(
        db,
        "invalid_state",
        db.execute(
            "update tools set turn='',workspace='',expires=? "
            "where typeof(expires) not in ('integer','real') or expires < 0 or expires > ? "
            "or typeof(turn) != 'text' or (turn != '' and "
            "(length(turn) != 64 or turn glob '*[^0-9a-f]*')) "
            "or typeof(workspace) != 'text' or (workspace != '' and "
            "(length(workspace) != 64 or workspace glob '*[^0-9a-f]*'))",
            (now + DAY, now + DAY),
        ).rowcount,
    )
    db.execute("delete from tools where expires < ?", (now,))


def redact_text(value: str, key: str) -> str:
    value = PRIVATE_KEY.sub("[redacted]", value.replace(key, "[redacted]"))
    # Decode only to locate container ends. Equal-length padding keeps source
    # offsets intact when key replacement introduced an unquoted marker.
    parse_view = REDACTION_MARKER.sub(lambda match: "0".ljust(len(match[0])), value)
    pieces: list[str] = []
    position = 0
    for match in SECRET_CONTAINER.finditer(value):
        if match.start() < position:
            continue
        try:
            _, end = json.JSONDecoder().raw_decode(parse_view, match.end())
        except (ValueError, RecursionError):
            # A truncated credential container has no safe closing boundary.
            end = len(value)
        pieces.extend((value[position : match.start()], "[redacted]"))
        position = end
    pieces.append(value[position:])
    value = SHAPED_SECRET.sub("[redacted]", SECRET.sub("[redacted]", "".join(pieces)))
    return URL_PASSWORD.sub(r"\1[redacted]", value).encode(errors="replace").decode()


def clean(value: Any, key: str) -> str:
    def redact(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                redact(name): "[redacted]" if SECRET_FIELD.search(name) else redact(content)
                for name, content in item.items()
            }
        if isinstance(item, list):
            return [redact(content) for content in item]
        if isinstance(item, str):
            item = item.replace(key, "[redacted]")
            try:
                decoded = json.loads(item)
                if isinstance(decoded, (dict, list, str)):
                    return json.dumps(redact(decoded), ensure_ascii=False, allow_nan=False)
            except (ValueError, RecursionError):
                pass
            return redact_text(item, key)
        return item

    text = json.dumps(redact(value), ensure_ascii=False, allow_nan=False)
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


def workspace_id(payload: dict[str, Any]) -> str:
    roots = payload.get("workspace_roots")
    if (
        not isinstance(roots, list)
        or not 1 <= len(roots) <= 16
        or any(
            not isinstance(root, str) or not os.path.isabs(root) or len(root) > 4096 or "\0" in root
            for root in roots
        )
    ):
        return ""
    return digest(json.dumps(sorted({os.path.normpath(root) for root in roots})))


def observation(payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    result = {"event": payload["hook_event_name"], "time": time.time_ns()}
    if payload["hook_event_name"] == "beforeSubmitPrompt" and (workspace := workspace_id(payload)):
        result["workspace"] = workspace
    for field in ("tool_use_id", "tool_name", "model", "model_id", "status"):
        if payload["hook_event_name"] in TOOL_EVENTS and field in ("model", "model_id"):
            continue
        value = payload.get(field)
        if isinstance(value, str):
            result[field] = (
                digest(value) if field == "tool_use_id" else redact_text(value, config["api_key"])[:256]
            )
    duration = payload.get("duration")
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and 0 <= duration <= DAY * 1000
    ):
        result["duration"] = duration
    failure = payload.get("failure_type")
    if isinstance(failure, str) and re.fullmatch(r"[a-z_]{1,64}", failure):
        result["failure_type"] = failure
    if config["capture_content"]:
        for field in CONTENT_FIELDS:
            if field in payload:
                result[field] = clean(payload[field], config["api_key"])
    return result


def error_text(event: dict[str, Any]) -> str:
    """Return the readable error; the full stored value stays in `error.message`."""
    text = event.get("error_message", "")
    try:
        decoded = json.loads(text)
        if isinstance(decoded, str):
            text = decoded
    except (ValueError, RecursionError):
        pass
    return text[:MAX_STATUS].encode(errors="replace").decode()


def make_batch(turn_id: str, session: str, events: list[dict[str, Any]], outcome: str) -> bytes:
    req = ExportTraceServiceRequest()
    scope = req.resource_spans.add().scope_spans.add()
    scope.scope.name = PACKAGE
    scope.scope.version = package_version()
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
            path.values.add().string_value = "Cursor Turn"
            item.attributes.add(
                key="traceroot.span.ids_path"
            ).value.array_value.values.add().string_value = parent.hex()
        path.values.add().string_value = name
        return item

    attrs = {"traceroot.cursor.outcome": outcome}
    if outcome == "interrupted":
        attrs["traceroot.cursor.inferred"] = "true"
    for event in events:
        if event["event"] == "beforeSubmitPrompt" and "prompt" in event:
            attrs["traceroot.span.input"] = event["prompt"]
        if event["event"] == "afterAgentResponse" and "text" in event:
            attrs["traceroot.span.output"] = event["text"]
        model = (
            (event.get("model_id") or event.get("model")) if event["event"] not in TOOL_EVENTS else None
        )
        if model:
            attrs["gen_ai.request.model"] = model
    root = span("Cursor Turn", "AGENT", "root", start, end, attrs)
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
            correlation = (begin or event).get("correlation", "generation")
            values["traceroot.cursor.correlation"] = correlation
            if correlation == "prompt_window":
                values["traceroot.cursor.correlation_inferred"] = "true"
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
                failure = event.get("failure_type", "error")
                child.status.code = 2
                child.status.message = error_text(event) or f"Tool call failed: {failure}"
                exception = child.events.add(name="exception", time_unix_nano=child.end_time_unix_nano)
                exception.attributes.add(key="exception.type").value.string_value = failure
            finished.add(tool)
    for tool, begin in starts.items():
        if tool not in finished:
            values = {
                "traceroot.cursor.outcome": "unfinished",
                "traceroot.cursor.end_inferred": "true",
                "traceroot.cursor.correlation": begin.get("correlation", "generation"),
            }
            if begin.get("correlation") == "prompt_window":
                values["traceroot.cursor.correlation_inferred"] = "true"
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
    total += db.execute(
        "select coalesce(sum(length(cast(events as blob))),0) from turns where id != ?", (identity,)
    ).fetchone()[0]
    if len(payload) <= MAX_TURN and total + len(payload) <= MAX_QUEUE:
        db.execute(
            "insert or ignore into batches values (?,?,?,?,?,?,?)",
            (identity, binding, payload, hashlib.sha256(payload).hexdigest(), now, 0, now),
        )
    else:
        count(db, "queue_limit")
    db.execute("insert or ignore into terminal values (?,?)", (identity, now + DAY))
    db.execute("delete from turns where id=?", (identity,))


def load_events(raw: str) -> list[dict[str, Any]]:
    events = json.loads(raw)
    if not isinstance(events, list) or not events:
        raise ValueError("invalid events")
    for event in events:
        if (
            not isinstance(event, dict)
            or event.get("event") not in EVENTS
            or type(event.get("time")) is not int
            or not 0 < event["time"] < 2**64
        ):
            raise ValueError("invalid event")
        for field, value in event.items():
            if field in ("event", "time"):
                continue
            if field == "duration":
                if (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or not 0 <= value <= DAY * 1000
                ):
                    raise ValueError("invalid duration")
            elif field == "workspace":
                if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
                    raise ValueError("invalid workspace")
            elif field == "correlation":
                if value not in ("generation", "prompt_window"):
                    raise ValueError("invalid correlation")
            elif field not in (
                *CONTENT_FIELDS,
                "tool_use_id",
                "tool_name",
                "model",
                "model_id",
                "status",
                "failure_type",
            ) or not isinstance(value, str):
                raise ValueError("invalid event field")
    return events


def read_turn(
    db: sqlite3.Connection, identity: str, session: str, now: float
) -> list[dict[str, Any]] | None:
    if not isinstance(identity, str) or re.fullmatch(r"[a-f0-9]{64}", identity) is None:
        count(db, "invalid_state")
        db.execute("delete from turns where id is ? and session=?", (identity, session))
        return None
    row = db.execute("select events from turns where id=? and session=?", (identity, session)).fetchone()
    if row is None:
        return None
    try:
        events = load_events(row[0])
        if events[0]["event"] != "beforeSubmitPrompt":
            raise ValueError("missing prompt")
        return events
    except (ValueError, TypeError):
        count(db, "invalid_state")
        db.execute("delete from turns where id=?", (identity,))
        db.execute("insert or ignore into terminal values (?,?)", (identity, now + DAY))
        return None


def correlate_tool(
    db: sqlite3.Connection,
    payload: dict[str, Any],
    identity: str,
    session: str,
    namespace: str,
    now: float,
) -> tuple[str, list[dict[str, Any]], str] | None:
    tool = payload.get("tool_use_id")
    if not isinstance(tool, str) or not tool:
        count(db, "invalid_tool")
        return None
    key = digest(json.dumps([namespace, payload["conversation_id"], tool]))
    workspace = workspace_id(payload)
    direct = read_turn(db, identity, session, now)
    if direct and direct[0].get("workspace") and direct[0]["workspace"] != workspace:
        count(db, "tool_context")
        return None
    owner = db.execute("select turn,workspace from tools where id=?", (key,)).fetchone()
    is_start = payload["hook_event_name"] == "preToolUse"
    if owner:
        if direct and owner[0] == identity and owner[1] == workspace:
            return identity, direct, "generation"
        if direct and is_start and owner[0] != identity:
            # Canonical generations may reuse a tool ID. Preserve those
            # observations, but no longer infer ownership for this reused ID.
            db.execute("update tools set turn='',workspace='' where id=?", (key,))
            return identity, direct, "generation"
        if (
            direct
            and owner[0] == ""
            and any(e["event"] == "preToolUse" and e.get("tool_use_id") == digest(tool) for e in direct)
        ):
            return identity, direct, "generation"
        if (
            not direct
            and owner[0]
            and workspace
            and owner[1] == workspace
            and payload["generation_id"] == payload["conversation_id"]
        ):
            owned = read_turn(db, owner[0], session, now)
            if owned and owned[0].get("workspace") == workspace:
                return owner[0], owned, "prompt_window"
        count(db, "tool_unassigned")
        return None
    correlation = "generation"
    if direct is None:
        if not is_start or not workspace or payload["generation_id"] != payload["conversation_id"]:
            count(db, "tool_unassigned")
            return None
        candidates = db.execute("select id from turns where session=? limit 2", (session,)).fetchall()
        if len(candidates) != 1:
            count(db, "tool_unassigned")
            return None
        identity = candidates[0][0]
        direct = read_turn(db, identity, session, now)
        if not direct or direct[0].get("workspace") != workspace:
            count(db, "tool_context")
            return None
        correlation = "prompt_window"
    if db.execute("select count(*) from tools").fetchone()[0] >= MAX_TOOLS:
        count(db, "tool_limit")
        return None
    db.execute("insert into tools values (?,?,?,?)", (key, identity, workspace, now + DAY))
    return identity, direct, correlation


def recover(db: sqlite3.Connection, config: dict[str, Any] | None, now: float) -> None:
    reconcile(db, config, now)
    count(
        db,
        "invalid_state",
        db.execute(
            "delete from turns where typeof(events) != 'text' "
            "or typeof(updated) not in ('real','integer') or updated < 0 or updated > ?",
            (now + DAY,),
        ).rowcount,
    )
    for row_id, identity, session, binding, raw in db.execute(
        "select rowid,id,session,binding,events from turns where updated < ?", (now - DAY,)
    ).fetchall():
        try:
            if (
                not isinstance(identity, str)
                or re.fullmatch(r"[a-f0-9]{64}", identity) is None
                or not isinstance(session, str)
                or not session
            ):
                raise ValueError("invalid turn identity")
            events = load_events(raw)
            seal(db, identity, session, binding, events, "interrupted", now)
        except (ValueError, TypeError, KeyError):
            count(db, "invalid_state")
            db.execute("delete from turns where rowid=?", (row_id,))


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
        if redact_text(session, config["api_key"]) != session:
            session = "redacted-" + digest(session)
        item = observation(payload, config)
        if payload["hook_event_name"] in TOOL_EVENTS:
            target = correlate_tool(db, payload, identity, session, namespace[0], now)
            if target is None:
                return
            identity, events, item["correlation"] = target
        else:
            events = read_turn(db, identity, session, now) or []
            if not events and payload["hook_event_name"] != "beforeSubmitPrompt":
                return
        if db.execute("select 1 from terminal where id=?", (identity,)).fetchone():
            return
        events.append(item)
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
        elif payload["hook_event_name"] == "sessionEnd" and payload.get("final_status") != "generating":
            seal(db, identity, session, config["binding"], events, "interrupted", now)
        else:
            db.execute(
                "insert or replace into turns values (?,?,?,?,?)",
                (identity, session, config["binding"], raw, now),
            )
