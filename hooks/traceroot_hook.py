#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["traceroot>=0.1.11"]
# ///
"""Cursor hook entry point. Reads the hook JSON on stdin, prints the reply JSON.

Always exits 0 and always prints valid JSON: tracing must never block Cursor.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    reply: dict = {}
    try:
        if sys.argv[1:] == ["--recover"]:
            from traceroot_cursor.emit import run_recovery

            run_recovery()
            return 0
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if payload.get("hook_event_name") == "beforeSubmitPrompt":
            reply = {"continue": True}
        from traceroot_cursor.emit import dispatch

        reply = dispatch(payload)
    except Exception:
        try:
            from traceroot_cursor.debug import debug_exc

            debug_exc("hook failed")
        except Exception:
            pass
    sys.stdout.write(json.dumps(reply))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    main()
    # Skip atexit handlers: a send that timed out still runs on a daemon thread,
    # and Cursor waits on this process until it exits.
    os._exit(0)
