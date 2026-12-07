# traceroot-cursor-plugin

traceroot observability plugin for Cursor and the Grok CLI. Every Cursor agent turn shows up in traceroot as one trace:

```
AGENT  Cursor Turn          prompt in, final answer out
├─ LLM   <model>            one per model step
│   ├─ TOOL  Shell          tool input, output, error
│   └─ TOOL  Task
│       └─ AGENT  Cursor Subagent    its own LLM and TOOL spans
└─ LLM   <model>
```

The same plugin also traces Grok CLI turns. `grok` is the terminal app, and each turn is one trace:

```
AGENT  Grok Turn          prompt in, final answer out
├─ LLM   <model>          one per model step
│   ├─ TOOL  <tool>
│   └─ TOOL  spawn_subagent
│       └─ AGENT  Grok Subagent    its own LLM and TOOL spans
└─ LLM   <model>
```

## How it works

Cursor runs `hooks/traceroot_hook.py` on seven hook events:

| Hook | What the plugin does |
|---|---|
| `beforeSubmitPrompt` | Saves the prompt and the turn start time |
| `postToolUse`, `postToolUseFailure` | Saves the tool input, output, duration and error |
| `afterAgentThought` | Saves the model's thinking text and duration |
| `afterAgentResponse` | Saves the final answer text |
| `subagentStop` | Saves the subagent's end time, status and summary |
| `stop` | Reads the transcript, joins in the saved events, sends the trace or what is left of it |

Cursor's transcript lists the prompt, the model's text and its tool calls. It has no tool results, timestamps, or token counts. The recording hooks fill in results and timing, and `stop` brings the token counts. Saved events live in `~/.cursor/state/traceroot/<conversation_id>/` until the turn is over and stored for sending. Only your user can open that folder. Unsent turns are removed after 7 days, and this cleanup runs only while tracing is on. To remove them sooner, delete `~/.cursor/state/traceroot`.

A turn that runs longer than a minute is sent in pieces, so a long run is not lost if it never finishes. About every 30 seconds, a background worker sends the steps that are done. The root span goes last, when the turn ends, because traceroot reads it as "this trace is done". The plugin writes down which spans traceroot accepted, so each piece goes on where the last one stopped. Big turns are split into requests of about 2 MB. Live sending needs Cursor's transcript and a generation id. Without them, the whole turn is sent at `stop`.

A subagent has its own transcript, in `<conversation_id>/subagents/`. The plugin finds it by the `Task` call's prompt and puts its steps under that call, in the same trace. Subagents of subagents nest the same way, up to 32 levels deep. A subagent the plugin cannot find or read is left out, and the rest of the turn is still sent.

Cursor can fire `stop` before the transcript has this turn's lines. The plugin waits up to 2 seconds until the transcript's last turn has this turn's prompt and is finished. If the prompt never shows up, it builds the trace from the saved hook events instead, so it never sends the previous turn by mistake.

A turn counts as sent only when traceroot accepts it. If the send fails (offline, server error, timeout), the turn stays in `pending/`. The background worker and the next `stop` in any conversation send it again, for up to 7 days. A resend reuses the same span ids, so traceroot keeps one copy. Tracing never blocks Cursor: every error is swallowed and the hook always exits 0.

If Cursor misses a stop, a background worker or the next stop in any chat can recover the turn. Recovery starts when a newer turn in the same chat has started working, or when the transcript shows the turn ended. Both need a quiet minute first, so a late stop can still bring its token counts. Recovered turns use the saved hook data and matching transcript. Usage-limit errors show as errors and user cancellations show as aborted. The server estimates token counts for recovered turns. Recovery uses the same pending queue and deduplicates late stops.

Cursor thinking text and duration appear in the matching model span’s metadata when Cursor sends them. Thinking text uses the same truncation as other trace text.

Recording hooks and a stop that leaves pending work can start a detached worker. It checks for missed turns and retries queued uploads for about two minutes, with up to 15 seconds between checks. If a missed turn is still in its quiet minute by then, a fresh worker takes over. A fresh worker also takes over when a big turn needs more time. Later hooks, including those inside a subagent, can pick up work left in the queue.

Cursor counts tokens per turn, not per model step. The turn's totals go on its last LLM span, and the other LLM spans of that turn carry 0, so the trace total is right. While a turn is still running, its LLM spans show 0. A subagent's totals go on its own last LLM span. Cursor leaves the counts out of some turns, such as cancelled ones, and does not always send them for subagents. Those LLM spans carry no counts, and traceroot estimates them from the text. traceroot works out the cost from the model name.

## Install

1. Get an API key from your traceroot workspace.
2. Create `~/.cursor/traceroot.json`:

   ```json
   { "api_key": "tr-...", "host_url": "https://app.traceroot.ai" }
   ```

   The file wins over `TRACEROOT_API_KEY` and `TRACEROOT_HOST_URL`, so the key of an app you are building does not pull your Cursor turns into that app's project. `TRACEROOT_HOST_URL` counts only when the key comes from `TRACEROOT_API_KEY`. If you self-host, put `host_url` next to your key. Use `https` for a host that is not on your own machine, because the API key and traces are sent to it.
   Cursor started from the Dock does not see shell env vars, so the file is the safer choice.
3. Copy this repo to `~/.cursor/plugins/local/traceroot-observability`, then run **Developer: Reload Window**.

The `stop` hook uses [`uv`](https://docs.astral.sh/uv/) to install `traceroot` on first run. Without `uv`, it falls back to `python3`, which needs Python 3.11+ and `pip install traceroot`. Stock macOS ships Python 3.9, so install `uv` there.

## Config

These go in `~/.cursor/traceroot.json` or in env vars. For a setting in more than one place, the first place in its row wins.

| Key | Where, first wins | Default | Meaning |
|---|---|---|---|
| `api_key` | `TRACEROOT_CURSOR_API_KEY`, file, `TRACEROOT_API_KEY` | none | Required. No key, no tracing |
| `host_url` | `TRACEROOT_CURSOR_HOST_URL`, file, `TRACEROOT_HOST_URL` (only with `TRACEROOT_API_KEY`) | `https://app.traceroot.ai` | traceroot host |
| `user_id` | `TRACEROOT_CURSOR_USER_ID`, folder file, file | none | Your name on the Users page |
| `environment` | folder file, file, `TRACEROOT_ENVIRONMENT` | none | Environment label on the trace |
| `enabled` | see below | `true` | `false`, `0`, `no` or `off` turns tracing off |
| `max_chars` | `TRACEROOT_PLUGIN_MAX_CHARS`, file | `20000` | Truncate each input/output, middle elided |
| `debug` | `TRACEROOT_PLUGIN_DEBUG`, file | `false` | Log to `~/.cursor/state/traceroot/debug.log` |

### Settings for one folder

A folder can have its own `.cursor/traceroot.json`. To keep a private repo out of traceroot:

```json
{ "enabled": false }
```

- It counts for that folder and everything inside it. Commit it, or git worktrees and other clones will not have it.
- It can set `enabled`, `user_id` and `environment`. A key or host in it is ignored, so a cloned repo cannot choose where your prompts go.
- Off wins. If any open folder or `TRACEROOT_ENABLED` says off, nothing is saved or sent.
- `"enabled": true` in a folder turns tracing on there when `~/.cursor/traceroot.json` says off. Use this to trace only some repos.
- A settings file that cannot be read counts as off. If it is `~/.cursor/traceroot.json`, tracing is off everywhere.

## Grok CLI

The same plugin traces `grok`, the Grok CLI, in the terminal.

> The Grok part has not run in a live CLI yet. Its hook and transcript formats come from the CLI's public source, and the tests use lines in that format.

### How it works

The CLI hooks save a note for each turn. A background worker reads the note and `updates.jsonl`, the CLI's transcript. It builds the finished turn, queues it, and sends it root-last. Only a `turn_completed` line ends a turn. An end hook alone proves nothing, because another plugin's hook can keep the agent working.

The end hooks only add the end to the note. The CLI writes the tokens after `Stop` returns, so the worker does the build and the send.

The worker is shared with Cursor: the same queue, the same retries and the same span builder. Only the code that reads a turn differs.

Every Grok hook runs this command, with a 5 s limit:

```bash
python3 "${GROK_PLUGIN_ROOT}/hooks/traceroot_hook.py" --grok
```

### Install

1. Get an API key from your traceroot workspace.
2. Create `~/.grok/traceroot.json`:

   ```json
   { "api_key": "tr-...", "host_url": "https://app.traceroot.ai" }
   ```

3. Install the plugin:

   ```bash
   grok plugin install traceroot-ai/traceroot-cursor-plugin --trust
   grok plugin enable traceroot-observability
   ```

   Without `--trust`, the hooks do not run. A local path works in place of the repo name.
4. Start a new `grok` session.

The hooks are in `hooks/grok-hooks.json`.

### Config

These go in `~/.grok/traceroot.json` or in env vars. The keys, their order and their defaults are the same as in the Cursor table above.

| What | Grok CLI |
|---|---|
| Settings file | `~/.grok/traceroot.json`. `GROK_HOME` replaces `~/.grok`, but not a folder's `.grok` |
| Settings for one folder | `.grok/traceroot.json` in that folder |
| This app's env vars | `TRACEROOT_GROK_*` |
| Saved state | `~/.grok/state/traceroot/` |

`TRACEROOT_ENABLED` and the other shared `TRACEROOT_*` variables count for both apps. Each app never reads the other's file or variables, so a Cursor key never affects Grok, and the other way round.

### What is different from Cursor

- Tokens and cost come from `turn_completed`. It gives one total per turn, on the last LLM span. The others say 0. The cost is sent only when it is complete.
- Tool outputs match by id. A result goes to the call with the same id, so a call with no result has no output.
- Subagent totals are split off the parent total. The CLI total can include subagents, so their counts come off the parent, count by count.
- Each subagent is a session of its own. The plugin finds it by the session id the CLI saves in `meta.json`, and puts its steps under the `spawn_subagent` call.
- A cancelled turn is not red. It says why it was cancelled.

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

- A live run of the Grok CLI part. It is tested only with lines in the format of the CLI's source.
- If a background subagent is still running when its parent stops, the worker keeps sending its finished steps. After 30 minutes with no sign of work, the trace is closed with the steps available. A subagent that was never seen at work gets about a minute.
- Subagent steps when Cursor writes no transcript. The `Task` call itself still shows.
- Token counts for each model step. Cursor and the Grok CLI give only the turn's total.
- Windows. It is not tested, and the background worker needs `sh`.
