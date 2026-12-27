# traceroot-cursor-plugin

Opt-in observability for local Cursor desktop agents that sends per-turn traces
to [TraceRoot](https://traceroot.ai) using version 1 JSON hooks.

Each observed terminal generation becomes a root span with correlated tool
children, grouped by conversation session. Model identification is recorded on
the root; individual model-step boundaries remain unverified.

This is a limited desktop preview. Native validation covers Grok Build 3.34.14
on macOS and 3.34.23 on Linux, and includes inferred tool association and a
latency target missed on macOS. See
[validation results and support limits](docs/validation.md) before use.

## Installation

Install [uv](https://docs.astral.sh/uv/). The adapter requires Python 3.11;
uv downloads it automatically when needed. The Python package provides the
`traceroot-cursor` CLI.

```sh
uv tool install --python 3.11.14 traceroot-desktop
traceroot-cursor install
```

This registers owned entries in `~/.cursor/hooks.json` and its interpreter;
tracing stays OFF until explicitly enabled. Reload the desktop window after
installation. If your shell cannot find the CLI, run `uv tool update-shell`
and open a new terminal.

The Marketplace route is not available for this preview. For local plugin
review and setup, see [plugin installation](docs/distribution.md). CLI-installed
user hooks provide the demonstrated desktop compatibility path.

### Updating and uninstalling

```sh
traceroot-cursor status
traceroot-cursor disable
traceroot-cursor uninstall
```

Before updating the runtime, stop active agents and run `disable` with the old
runtime. Keep capture off while updating the environment, then run `install`
with the new runtime to refresh owned hook entries, and only then enable.
Use the same `install`/`uninstall` commands with either route. Disable capture
and uninstall owned hooks before removing the plugin from Cursor, then remove
the Python tool with `uv tool uninstall traceroot-desktop`. See
[distribution](docs/distribution.md) for the complete sequence.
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

## Configuration

In a disposable test account, enable tracing with a dedicated project ingest
key from [TraceRoot](https://app.traceroot.ai):

```sh
traceroot-cursor enable --endpoint https://app.traceroot.ai
```

Enter the key at the prompt. For a self-hosted deployment, set `--endpoint` to
your TraceRoot base URL. To omit content, add `--metadata-only` when enabling.
See [Privacy](#privacy) before enabling capture.

The private configuration and durable queue are stored in
`~/.traceroot-desktop`. Do not edit configuration while the sender runs; use the
CLI to change destination or policy. Changes discard incompatible queued and
open content. An already transmitted request cannot be recalled.
Invalid endpoint, key or content settings are rejected before replacing a
working configuration or discarding its queued content.

## Sending and retries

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
Closing a chat tab while its reported final status is `generating` leaves the
turn open for later tool results and the terminal `stop` event. Without a later
terminal event, the existing inactivity recovery still applies.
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

## Privacy

Enablement records prompt, assistant response, tool input, tool result and error
text when supplied. Content is bounded and common credential patterns are
redacted best-effort. Content may
still contain sensitive information; use `--metadata-only` to omit content.
JSON-encoded content is decoded recursively for redaction and its formatting
may be normalized. Unparseable quoted credential values may mask the rest of
their line; an unparseable credential container may mask the rest of its text.
Credential-like arrow-function parameters can also mask the remaining source output.
Unrecognized names and ambiguous text, such as a value separated from its
credential name by a comma or an unquoted password containing spaces, may not
be redacted.
A redaction-policy update discards incompatible queued
content instead of rewriting or sending it under the new policy.
Raw thoughts, transcripts, email and workspace paths are not separately captured.
Hashed workspace context and bounded tool ownership are retained locally for
correlation; workspace fingerprints are not exported.

## License

Apache License 2.0 — see [LICENSE](LICENSE).
