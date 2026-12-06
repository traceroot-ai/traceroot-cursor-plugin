"""Parse a Cursor agent transcript (JSONL) into turns.

Observed line shapes (Cursor 2026):
  {"role": "user", "message": {"content": [{"type": "text", "text": "<timestamp>..</timestamp>\\n<user_query>..</user_query>"}]}}
  {"role": "assistant", "message": {"content": [{"type": "text", "text": ".."},
                                                {"type": "tool_use", "name": "Shell", "input": {..}}]}}
  {"type": "turn_ended", "status": "success"}

The transcript has no timestamps, tool results, tool ids, model names or token
usage. Each assistant line is one model response, so one LLM step.
Thinking shows up as the literal text "[REDACTED]" and is dropped.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.DOTALL)
_TIMESTAMP_RE = re.compile(r"<timestamp>.*?</timestamp>\s*", re.DOTALL)
_REDACTED = "[REDACTED]"


@dataclass
class Step:
    text: str
    tool_calls: list = field(default_factory=list)  # [{"name": str, "input": Any}]


@dataclass
class Turn:
    index: int  # 0-based position of this turn's user line among user lines
    user_text: str
    steps: list = field(default_factory=list)
    ended: bool = False  # a turn_ended marker follows the user line


def read_records(path: str) -> list[dict]:
    """Read JSONL, skipping blank and half-written lines."""
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        pass
    return out


def _blocks(rec: dict) -> list:
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def _joined_text(rec: dict) -> str:
    return "\n".join(b.get("text") or "" for b in _blocks(rec) if b.get("type") == "text")


def clean_user_text(text: str) -> str:
    m = _QUERY_RE.search(text)
    if m:
        return m.group(1)
    return _TIMESTAMP_RE.sub("", text).strip()


def clean_assistant_text(text: str) -> str:
    return text.replace(_REDACTED, "").strip()


def last_turn(records: list[dict]) -> Turn | None:
    """Return the last turn in the transcript, or None if there is no user line."""
    user_positions = [i for i, r in enumerate(records) if r.get("role") == "user"]
    if not user_positions:
        return None
    start = user_positions[-1]
    turn = Turn(
        index=len(user_positions) - 1,
        user_text=clean_user_text(_joined_text(records[start])),
    )
    for rec in records[start + 1 :]:
        if rec.get("type") == "turn_ended":
            turn.ended = True
            continue
        if rec.get("role") != "assistant":
            continue
        tool_calls = [
            {"name": b.get("name") or "tool", "input": b.get("input")}
            for b in _blocks(rec)
            if b.get("type") == "tool_use"
        ]
        turn.steps.append(Step(text=clean_assistant_text(_joined_text(rec)), tool_calls=tool_calls))
    return turn


def has_turn_markers(records: list[dict]) -> bool:
    """True if this Cursor version writes turn_ended lines at all."""
    return any(r.get("type") == "turn_ended" for r in records)
