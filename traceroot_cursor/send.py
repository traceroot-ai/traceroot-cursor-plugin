"""Build one turn's spans on a private provider and collect them for export.

traceroot.flush() reports nothing back, so a send that failed looked like one
that worked and the turn was gone. Here the spans are collected instead, and
the caller posts them with an exporter whose result it can read.

Span and trace ids come from a seed (conversation id + turn key), so resending
the same turn writes the same ids and the server keeps one copy.

The span-path attributes match what TracerootSpanProcessor stamps: the backend
uses them to place each span in the tree.
"""

from __future__ import annotations

import hashlib

from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.id_generator import IdGenerator

SPAN_PATH = "traceroot.span.path"
SPAN_IDS_PATH = "traceroot.span.ids_path"


class SeededIds(IdGenerator):
    """Same seed, same build order -> same ids."""

    def __init__(self, seed: str):
        self._seed = seed
        self._spans = 0

    def _id(self, label: str, nbytes: int) -> int:
        digest = hashlib.sha256(f"{self._seed}:{label}".encode()).digest()
        return int.from_bytes(digest[:nbytes], "big") or 1  # 0 is the invalid id

    def generate_trace_id(self) -> int:
        return self._id("trace", 16)

    def generate_span_id(self) -> int:
        self._spans += 1
        return self._id(f"span:{self._spans}", 8)


class _Collect(SpanProcessor):
    def __init__(self, git: tuple):
        self.spans: list[ReadableSpan] = []
        self._git = git
        self._paths: dict[str, tuple[list, list]] = {}

    def on_start(self, span, parent_context=None) -> None:
        parent = span.parent
        pid = format(parent.span_id, "016x") if parent and parent.is_valid else None
        ppath, pids = self._paths.get(pid, ([], [])) if pid else ([], [])
        path = ppath + [span.name]
        ids = pids + [pid] if pid else []
        self._paths[format(span.context.span_id, "016x")] = (path, ids)
        span.set_attribute(SPAN_PATH, path)
        span.set_attribute(SPAN_IDS_PATH, ids)
        repo, ref = self._git
        if repo:
            span.set_attribute("traceroot.git.repo", repo)
        if ref:
            span.set_attribute("traceroot.git.ref", ref)

    def on_end(self, span: ReadableSpan) -> None:
        self.spans.append(span)


def collect_spans(seed: str, git: tuple, build) -> list[ReadableSpan]:
    """Run build(tracer) and return the spans it ended, in end order."""
    col = _Collect(git)
    provider = TracerProvider(id_generator=SeededIds(seed), shutdown_on_exit=False)
    provider.add_span_processor(col)
    build(provider.get_tracer("traceroot.cursor"))
    return col.spans
