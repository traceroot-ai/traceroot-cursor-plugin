# traceroot-cursor-plugin

traceroot observability plugin for Cursor. Every Cursor agent turn shows up in traceroot as one trace:

```
AGENT  Cursor Turn          prompt in, final answer out
├─ LLM   <model>            one per model step
│   ├─ TOOL  Shell          tool input, output, error
│   └─ TOOL  Read
└─ LLM   <model>
```

## How it works

Cursor runs `hooks/traceroot_hook.py` on five hook events:

| Hook | What the plugin does |
|---|---|
| `beforeSubmitPrompt` | Saves the turn start time |
| `postToolUse`, `postToolUseFailure` | Saves the tool output, duration and error |
| `afterAgentResponse` | Saves the final answer text |
| `stop` | Reads the transcript, joins in the saved events, sends one trace |

Cursor's transcript lists the prompt, the model's text and its tool calls. It has no tool results, timestamps, or token counts. The recording hooks fill in results and timing. Saved events live in `~/.cursor/state/traceroot/<conversation_id>/` until `stop` sends them.

Cursor can fire `stop` before the transcript has this turn's lines. The plugin waits up to 2 seconds until the transcript's last turn has this turn's prompt and is finished. If the prompt never shows up, it builds the trace from the saved hook events instead, so it never sends the previous turn by mistake.

A turn counts as sent only when traceroot accepts it. If the send fails (offline, server error, timeout), the turn stays in `pending/` and the next `stop` in any conversation sends it again, for up to 24 hours. A resend reuses the same span ids, so traceroot keeps one copy. Tracing never blocks Cursor: every error is swallowed and the hook always exits 0.

Cursor does not expose token usage to hooks, so LLM spans carry no token counts or cost.

## Install

1. Get an API key from your traceroot workspace.
2. Create `~/.cursor/traceroot.json`:

   ```json
   { "api_key": "tr-...", "host_url": "https://app.traceroot.ai" }
   ```

   Env vars `TRACEROOT_API_KEY` and `TRACEROOT_HOST_URL` win over the file.
   Cursor started from the Dock does not see shell env vars, so the file is the safer choice.
3. Copy this repo to `~/.cursor/plugins/local/traceroot-observability`, then run **Developer: Reload Window**.

The `stop` hook uses [`uv`](https://docs.astral.sh/uv/) to install `traceroot` on first run. Without `uv`, it falls back to `python3`, which needs Python 3.11+ and `pip install traceroot`. Stock macOS ships Python 3.9, so install `uv` there.

## Config

| Key (file / env) | Default | Meaning |
|---|---|---|
| `api_key` / `TRACEROOT_API_KEY` | none | Required. No key, no tracing |
| `host_url` / `TRACEROOT_HOST_URL` | `https://app.traceroot.ai` | traceroot host |
| `max_chars` / `TRACEROOT_PLUGIN_MAX_CHARS` | `20000` | Truncate each input/output, middle elided |
| `debug` / `TRACEROOT_PLUGIN_DEBUG` | `false` | Log to `~/.cursor/state/traceroot/debug.log` |
| `enabled` / `TRACEROOT_ENABLED` | `true` | `false`, `0`, `no` or `off` turns tracing off |

## Develop

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

Lint and format follow the TraceRoot repo's ruff rules.

Feed a hook payload by hand:

```bash
echo '{"hook_event_name":"stop","conversation_id":"c1","generation_id":"g1","transcript_path":"tests/fixtures/two-turn/transcript.jsonl","status":"completed","model":"gpt-5"}' \
  | uv run --script hooks/traceroot_hook.py
```

## Not covered yet

- Subagents (`subagentStart` / `subagentStop`) are not traced as nested spans.
- Token counts and cost, until Cursor exposes usage to hooks.
