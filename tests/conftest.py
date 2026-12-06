import time
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace.export import SpanExportResult

from traceroot_cursor import config, emit, state


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Keep state, config and API key away from the real machine."""
    monkeypatch.setattr(state, "STATE_ROOT", tmp_path / "state")
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "nope.json")
    monkeypatch.setenv("TRACEROOT_API_KEY", "test-key")
    monkeypatch.setattr(emit, "_SETTLE_TIMEOUT_S", 0.3)
    monkeypatch.setattr(emit, "_warm_uv", lambda: None)  # never spawn uv from tests
    monkeypatch.setattr(emit, "_start_recovery", lambda cfg: None)
    return tmp_path


class FakeExporter:
    """Stands in for the OTLP exporter: same export() result type, no network.

    get_finished_spans() holds only what the "server" accepted. Set `answer` to
    FAILURE (server error or offline), or `raises` to an exception, to fail sends.
    """

    def __init__(self):
        self.answer = SpanExportResult.SUCCESS
        self.raises: Exception | None = None
        self.accepted: list = []
        self.attempts: list[list] = []  # every batch posted, accepted or not
        self.open = 0

    def build(self, cfg):
        self.open += 1
        return self

    def export(self, spans):
        self.attempts.append(list(spans))
        if self.raises:
            raise self.raises
        if self.answer == SpanExportResult.SUCCESS:
            self.accepted.extend(spans)
        return self.answer

    def shutdown(self):
        self.open -= 1

    def get_finished_spans(self):
        return tuple(self.accepted)


@pytest.fixture
def exporter(monkeypatch):
    """Send spans to memory instead of traceroot. traceroot is never imported."""
    exp = FakeExporter()
    monkeypatch.setattr(emit, "_exporter", exp.build)
    monkeypatch.setattr(emit, "_resolve_git", lambda payload, st: ("o/r", "abc"))
    return exp


@pytest.fixture
def clock(monkeypatch):
    """Every hook gets a ts_ns 1 ms after the last one, so event order is known."""
    now = [time.time_ns()]

    def tick():
        now[0] += 1_000_000
        return now[0]

    monkeypatch.setattr(
        emit, "time", SimpleNamespace(time_ns=tick, monotonic=time.monotonic, sleep=time.sleep)
    )
    return now


@pytest.fixture
def worker_clock(clock, monkeypatch):
    """Advance the worker's backoff and transcript age without waiting in real time."""
    elapsed = []

    def sleep(delay):
        elapsed.append(delay)
        clock[0] += round(delay * 10**9)

    monkeypatch.setattr(emit.time, "sleep", sleep)
    monkeypatch.setattr(emit.time, "monotonic", lambda: sum(elapsed))
    return elapsed
