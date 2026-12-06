"""Helpers shared by the recording hooks and the span builder.

No third-party imports: recording hooks run under plain python3.
"""

from __future__ import annotations

import hashlib
import json

TOOL_EVENTS = ("postToolUse", "postToolUseFailure")


def middle_truncate(s, max_chars: int) -> str:
    """Keep the head and tail of s within max_chars, eliding the middle."""
    if s is None:
        return ""
    if not isinstance(s, str):
        s = json.dumps(s, default=str)
    if len(s) <= max_chars:
        return s
    half = max(max_chars, 0) // 2
    tail = s[-half:] if half else ""  # s[-0:] is the whole string
    return f"{s[:half]}\n…[{len(s)} chars, middle elided]…\n{tail}"


def canonical_input(v) -> str:
    """One string per input value: a JSON string and its parsed dict compare equal."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            return v
    return json.dumps(v, sort_keys=True, default=str)


def input_hash(v) -> str:
    """Stands in for a tool input too long to keep (see handle_record)."""
    return hashlib.sha256(canonical_input(v).encode()).hexdigest()
