# traceroot-cursor-plugin

Opt-in observability for local Cursor desktop agents that sends per-turn traces
to [TraceRoot](https://traceroot.ai) using version 1 JSON hooks.

Each observed terminal generation becomes a root span with correlated tool
children, grouped by conversation session. Model identification is recorded on
the root; individual model-step boundaries remain unverified.

This is a limited desktop preview. Native validation on Grok Build 3.34.14
includes inferred tool association and a failed latency target. See
[validation results and support limits](docs/validation.md) before use.

## Installation

Requires Python 3.11 and [uv](https://docs.astral.sh/uv/). The Python package
provides the `traceroot-cursor` CLI used by both installation routes.

### Cursor plugin

The repository contains the plugin manifest and hooks for Marketplace review;
the plugin has not been submitted or listed. Install the Python CLI from a
checkout containing this adapter:

```sh
uv tool install --python 3.11.14 .
traceroot-cursor install
```

The CLI registers its interpreter and owned user hooks while capture stays OFF.
Those user hooks provide the desktop compatibility path; plugin callbacks skip
events already covered by them. For local review, copy the plugin files into
Cursor's local plugin directory, then reload the desktop window as described in
[plugin setup](docs/distribution.md).
After a Marketplace listing is approved, install that listing through the same
settings. See [plugin setup and maintenance](docs/distribution.md) for details.

### Direct Python CLI

For user hooks without a marketplace plugin, use the same installed CLI:

```sh
uv tool install --python 3.11.14 .
traceroot-cursor install
```

This registers owned entries in `~/.cursor/hooks.json`; tracing stays OFF until
explicitly enabled. Reload the desktop window after installation. If your shell
cannot find the CLI, run `uv tool update-shell` and open a new terminal.

For development from a checkout, the existing module entry point also works:

```sh
uv sync --locked --python 3.11.14
.venv/bin/python -m desktop_tracing.cli install
```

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

## Updating and uninstalling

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
Raw thoughts, transcripts, email and workspace paths are not separately captured.
Hashed workspace context and bounded tool ownership are retained locally for
correlation; workspace fingerprints are not exported.

## Development

Component tests use synthetic events and a loopback HTTP receiver.

```sh
uv pip install --python .venv/bin/python pytest==8.4.2 ruff==0.14.8 mypy==1.19.0
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy desktop_tracing
```

## Validation

The native run exercised adapter implementation `c8643e6` against a seeded local
TraceRoot project. Both 24-call enabled-capture samples exceeded the 100 ms
latency target (p95 132.573 ms and 126.308 ms). See [native validation](docs/validation.md)
for the exact environment, demonstrated behavior, failed samples and remaining
gaps. A separate distribution smoke at `aa017d2` demonstrated local plugin
discovery and a CLI user-hook turn delivered to a synthetic loopback receiver.
Two plugin-only turns produced no callbacks; the cause remains unconfirmed.
That smoke does not repeat the seeded TraceRoot acceptance or establish hosted
ingest, Marketplace approval or a latency improvement.

## Releases

Package, lockfile and plugin versions are checked together. Version bumps go
through review; publishing a matching GitHub release triggers checked-artifact
Python publication and the shared release announcement. Marketplace submission
is separate. See [release instructions](docs/releasing.md), including the
required account/environment setup before the first publication.

## License

Apache License 2.0 — see [LICENSE](LICENSE).
