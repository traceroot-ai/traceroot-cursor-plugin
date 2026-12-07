"""Which app this process serves: Cursor (the default) or the Grok CLI.

One process serves one app. The hook script picks it from its flags before
config, state or emit is imported, because they read their folders at import.
Names and labels come from app.current. emit.py also checks its name where the two
apps work differently, such as the worker's pass over the saved turns.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class App:
    name: str
    home: str  # under the user's home, and in a folder of its own
    home_env: str  # environment variable that replaces the home folder
    env: str  # prefix of this app's own environment variables
    turn: str  # name of the top span
    subagent: str
    tag: str  # span labels, and the tag the backend sees
    agent: str  # model name when the app gives none
    tracer: str  # OpenTelemetry tracer name
    version: bool = False  # hooks carry the app's version
    live_step_ends: bool = False  # a later step proves an earlier one is over


CURSOR = App(
    "cursor",
    ".cursor",
    "",
    "TRACEROOT_CURSOR_",
    "Cursor Turn",
    "Cursor Subagent",
    "cursor",
    "cursor-agent",
    "traceroot.cursor",
    version=True,
)
GROK = App(
    "grok",
    ".grok",
    "GROK_HOME",
    "TRACEROOT_GROK_",
    "Grok Turn",
    "Grok Subagent",
    "grok",
    "grok-agent",
    "traceroot.grok",
    live_step_ends=True,
)
current = CURSOR


def use(name: str) -> None:
    global current
    current = GROK if name == "grok" else CURSOR


def home() -> Path:
    """This app's folder under the user's home. GROK_HOME replaces ~/.grok only."""
    override = os.environ.get(current.home_env) if current.home_env else None
    return Path(override) if override else Path.home() / current.home
