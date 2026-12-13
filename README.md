# traceroot-cursor-plugin

Opt-in local desktop agent tracing for TraceRoot using version 1 JSON hooks.
Validated with synthetic prompts in the Agents Window on Cursor 3.32.10
(`0d3b96e46ce65af82ed74bc6f14883b33e1a0590`), macOS 27.0 (26A428), arm64,
and Python 3.11.14. A later live probe on Grok Build 3.34.8 found that tool
hooks supplied a generation ID that differed from prompt and stop hooks. Turn
roots ingested, but tool children did not correlate. Full turn/tool tracing on
3.34.8 is not supported. The IDE entry point and remaining builds are unverified.

## Local setup

Use uv to create the isolated Python environment from the runtime lockfile.
From the checkout:

```sh
uv sync --locked --python 3.11.14
.venv/bin/python -m desktop_tracing.cli install
```

Install registers owned entries in the user hooks file; tracing stays off until
explicitly enabled. Reload the desktop window. In a disposable test account:

```sh
.venv/bin/python -m desktop_tracing.cli enable --endpoint https://app.traceroot.ai
```

Enter a dedicated project ingest key at the prompt. Enablement records prompt,
assistant response, tool input, tool result and error text when supplied. Content
is bounded and common credential patterns are redacted best-effort. Content may
still contain sensitive information; use `--metadata-only` to omit content.
Raw thoughts, transcripts, email and workspace paths are not separately captured.
Hashed workspace context and bounded tool ownership are retained locally for
correlation; workspace fingerprints are not exported.
The private configuration and durable queue are stored in
`~/.traceroot-desktop`. Do not edit configuration while the sender runs; use the
CLI to change destination or policy. Changes discard incompatible queued and
open content. An already transmitted request cannot be recalled.

```sh
.venv/bin/python -m desktop_tracing.cli status
.venv/bin/python -m desktop_tracing.cli disable
.venv/bin/python -m desktop_tracing.cli uninstall
```

Run install again after updating the environment to refresh owned hook entries.
Uninstall removes owned entries, disables capture and discards queued content.
A backup of the previous hooks settings is retained alongside the settings.
Unrelated hook entries are preserved.
Close other editors of the hooks file during install, update or uninstall.
Conflict checks are optimistic; external writers do not participate in the
adapter's locks and can race a final file replacement.

## Delivery

One observed terminal generation becomes one root span; successful or failed
tools with correlatable IDs and durations become children. Aborted and failed
generations retain available partial observations. A tool without an observed
completion is marked unfinished, with its end inferred from the last turn
observation. Timing uses hook arrival clocks and includes dispatch overhead.
Direct generation matches are preferred. When a tool hook supplies the
conversation ID as its generation ID, an observed tool start may instead be
associated with the conversation's sole open prompt, requiring the same
workspace context. Such children carry `traceroot.desktop.correlation` set to
`prompt_window` and `traceroot.desktop.correlation_inferred` set to `true`.
This is a best-effort association, not an authoritative native turn ID.
On that fallback, unknown completions, ambiguous open turns and mismatched
workspaces are dropped.

Tool ownership prevents known late callbacks from moving into a newer turn.
Frozen batches are never changed by late results; an unfinished tool can therefore
remain incomplete after its native command finishes. Ownership retains at most
4096 hashed IDs for 24 hours from first acceptance, including after disable or
uninstall; new tools are dropped at capacity rather than evicting live owners.
Canonical generations may reuse an ID, but inferred ownership for that ID then
becomes ambiguous. A first-seen late start can still resemble a current start,
and callbacks after ownership expires are outside that protection window.

Inactivity for 24 hours can seal an inferred interruption. The root records the
last model ID observed on a turn lifecycle hook (falling back to the model name);
selected model parameters are not captured.
Tool-hook model fields do not determine the root model.
Separate model child boundaries require live evidence. Delivery is best effort
with frozen batch bytes, bounded retry and stable IDs. A successful HTTP response establishes
queue acceptance, not trace visibility. Restarting the sender or invoking another
hook resumes compatible pending work. No exactly-once delivery is promised.
Each network attempt runs in a supervised process with a five-second deadline,
including DNS resolution. An invalid SQLite database or unsupported schema
is discarded under the state lock and rebuilt with a `database_reset` diagnostic;
unrecoverable observations are lost. Malformed queued payloads are discarded.
Capture is best effort: if the state lock remains busy for 100 ms, the agent
continues and that observation can be lost.
Terminal and cloud agents are outside this implementation.

## Development checks

```sh
uv pip install --python .venv/bin/python pytest==8.4.2 ruff==0.14.8 mypy==1.19.0
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy desktop_tracing
```

Component tests use synthetic events and a loopback HTTP receiver. Live checks on
Cursor 3.32.10 used disposable project hooks and a local TraceRoot test project:
two turns shared a session, tool failures and cancellation were represented,
metadata-only mode omitted content, and retry/replay preserved the logical trace.
The installer is also covered with synthetic settings. Model-step boundaries,
generation-level errors, hosted ingest and downstream replay effects remain
unverified. Closing the desktop window can resume under a new generation without
a terminal event for the old one; restart alone does not seal that old generation.
