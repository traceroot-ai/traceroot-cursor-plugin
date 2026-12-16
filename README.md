# traceroot-cursor-plugin

Opt-in local desktop agent tracing for TraceRoot using version 1 JSON hooks.
Validated with synthetic prompts in the Agents Window on Grok Build 3.34.14
(`7150af14776f93fecc5aa6e07b0ad37930f6e920`), macOS 27.0 (26A428), arm64,
and Python 3.11.14. This host supplies the conversation ID as the tool generation
ID; tool children use the inferred prompt-window association described below.
The earlier implementation lost tool children on 3.34.8. The corrected adapter
has not been rerun on that build. The IDE entry point and other builds remain
unverified. This is a limited desktop preview.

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

Before updating the runtime, stop active agents and run `disable` with the old
runtime. Keep capture off while updating the environment, then run `install`
with the new runtime to refresh owned hook entries, and only then enable.
Install refuses enabled capture. Disable, install, uninstall and enable from
off wait up to ten seconds for an existing sender to exit. If that wait times
out, keep capture off and retry maintenance after the sender exits. These
operations serialize current-version CLI writers; concurrent old CLI writers,
in-flight old hooks and external configuration edits are outside that contract.
Uninstall removes owned entries, disables capture and discards queued content.
A backup of the previous hooks settings is retained alongside the settings.
Unrelated hook entries are preserved.
Preservation applies to settings and entries; JSON formatting and file permissions
may change. The backup records settings immediately before each successful hook
update. Uninstall leaves that backup rather than restoring an earlier backup file.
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

Component tests use synthetic events and a loopback HTTP receiver. Native
validation of adapter implementation `c8643e6` used Grok Build 3.34.14, gated user
hooks, synthetic prompts in a disposable workspace and a seeded local TraceRoot
project. Nine marked generations, including one with capture disabled, produced
eight AGENT roots and thirteen TOOL children across two sessions. Immutable
protobuf, full API responses and Chrome agreed. All thirteen tools disclosed
inferred prompt-window association; model identification remained on the root.

Two completed turns shared a session, including a failed Shell followed by a
successful Shell. Actual Stop during a running command produced an aborted root
with no fabricated answer and an unfinished tool child. Metadata-only content
was absent from an open SQLite snapshot and final protobuf/API while model,
topology and failed-tool status remained. The positive Read result supplied a
path/content-length summary; file-byte capture and the exact native
error-message canary premise remain unverified. A marked native turn while
capture was OFF produced no new batch, send or trace.

A native turn captured during a controlled local 503 outage retained identical
batch bytes, identity and creation time through an owned sender restart. Natural
retry delivered the batch. An exact replay was processed by the worker without
changing the logical stored tree or count; downstream exactly-once effects were
not inspected. Two conversations overlapped at the generation level with
separate sessions and markers. Their Shell intervals did not overlap.

Actual installation started OFF, repeated installation preserved unrelated
settings, and an OFF-state command-path update was qualified before explicit
re-enable and a native Read/Shell smoke. Both interpreter paths resolved to the
same binary. Product uninstall removed owned entries/configuration and purged
open/queued content; a separate guarded test harness restored the original
user-hook and backup bytes and modes. This does not establish a native update
across different runtime binaries with an old worker still loaded.

The two 24-call enabled-capture samples had candidate-subprocess p95 values of
132.573 ms and 126.308 ms, with maxima of 322.561 ms and 141.936 ms. Both exceed
the 100 ms target. A separate seven-call post-update smoke had p95/max 68.567 ms;
it does not replace those failed samples or the historical 135 ms p95 result.
These measurements exclude the test gate and host dispatch; they are not a
whole-host latency benchmark or evidence of an unavoidable upstream floor.

Individual model-step boundaries, generation-level errors, actual native late
callbacks, tab/session closure, live 24-hour inactivity recovery, hosted ingest
and downstream replay effects remain unverified. Restart alone does not seal a
still-active generation. This remains a limited desktop preview.
