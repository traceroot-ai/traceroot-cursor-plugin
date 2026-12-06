"""Plugin config: env vars first, then ~/.cursor/traceroot.json.

Cursor started from the Dock does not inherit shell env vars, and plugin
"variables" are not passed to hook processes, so a config file is the
reliable place for the API key.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_FILE = Path.home() / ".cursor" / "traceroot.json"


@dataclass
class Config:
    api_key: str
    host_url: str
    max_chars: int
    debug: bool
    enabled: bool = True


def _file_values() -> dict:
    try:
        data = json.loads(CONFIG_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_config() -> Config:
    f = _file_values()

    def get(env: str, key: str, default: str = "") -> str:
        return os.environ.get(env) or str(f.get(key) or "") or default

    try:
        max_chars = int(get("TRACEROOT_PLUGIN_MAX_CHARS", "max_chars", "20000"))
    except ValueError:
        max_chars = 20000
    debug = get("TRACEROOT_PLUGIN_DEBUG", "debug").lower() in ("1", "true", "yes")
    # Same switch and values traceroot-py reads: false, 0, no or off turns tracing off.
    enabled_raw = os.environ.get("TRACEROOT_ENABLED") or str(f.get("enabled", ""))
    enabled = enabled_raw.strip().lower() not in ("false", "0", "no", "off")
    return Config(
        api_key=get("TRACEROOT_API_KEY", "api_key"),
        host_url=get("TRACEROOT_HOST_URL", "host_url", "https://app.traceroot.ai"),
        max_chars=max_chars,
        debug=debug,
        enabled=enabled,
    )
