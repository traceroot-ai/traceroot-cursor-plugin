#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["traceroot>=0.1.11"]
# ///
"""Hook entry point for Cursor and the Grok CLI. Reads the hook JSON on stdin.

Cursor gets a reply JSON on stdout. The Grok CLI gets nothing: exit 0 and no
output, because printed text can reach the model and exit 2 blocks the prompt.
Always exits 0: tracing must never block the agent.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    flags = set(sys.argv[1:])
    reply: dict = {}
    try:
        if "--grok" in flags:
            # Before config, state or emit is imported: they read their folders at import.
            from traceroot_cursor import app

            app.use("grok")
        if "--recover" in flags:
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
    if "--grok" not in flags:
        sys.stdout.write(json.dumps(reply))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    main()
    # Skip atexit handlers: a send that timed out still runs on a daemon thread,
    # and the app waits on this process until it exits.
    os._exit(0)
