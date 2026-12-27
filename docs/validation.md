# Native validation

[Back to the README](../README.md)

## Compatibility

Validated with synthetic prompts in the Agents Window on Grok Build 3.34.14
(`7150af14776f93fecc5aa6e07b0ad37930f6e920`), macOS 27.0 (26A428), arm64,
and Python 3.11.14. This host supplies the conversation ID as the tool generation
ID; tool children use the inferred prompt-window association described in
[Tool association](#tool-association).
The earlier implementation lost tool children on 3.34.8. The corrected adapter
has not been rerun on that build. The IDE entry point and other builds remain
unverified. This is a limited desktop preview.

## Tool association

A tool call joins the turn whose generation ID it carries. When a tool hook
supplies the conversation ID as its generation ID, an observed tool start may
instead join the conversation's sole open prompt in the same workspace context.
Those children carry `traceroot.desktop.correlation` set to `prompt_window` and
`traceroot.desktop.correlation_inferred` set to `true`. This is a best-effort
association, not an authoritative native turn ID. Unknown completions, ambiguous
open turns and mismatched workspaces are dropped on that path.

Tool ownership keeps known late callbacks out of a newer turn. It retains at most
4096 hashed IDs for 24 hours from first acceptance, including after disable or
uninstall; new tools are dropped at capacity rather than evicting live owners.
Canonical generations may reuse an ID, but inferred ownership for that ID then
becomes ambiguous. A first-seen late start can still resemble a current start,
and callbacks after ownership expires are outside that protection window.

Timing uses hook arrival clocks and includes dispatch overhead. Sealed turns are
never changed by late results, so an unfinished tool can remain incomplete after
its command finishes. The root model is the last model ID (or name) on a turn
lifecycle hook; model fields on tool hooks do not affect it.

An invalid SQLite database or unsupported schema is discarded under the state
lock and rebuilt with a `database_reset` diagnostic; unrecoverable observations
are lost. Malformed queued payloads are discarded.

## Demonstrated behavior

Native validation of adapter implementation `c8643e6` used Grok Build 3.34.14,
gated user hooks, synthetic prompts in a disposable workspace and a seeded local traceroot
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

A later run of `5845433` used Grok Build 3.34.23 on Linux x64 with the installed
wheel and source archive, eight synthetic prompts and a seeded local traceroot
project. Capture OFF, two turns in one chat, a failed then recovered Shell,
closing the chat tab while a command ran, metadata-only capture, stopping a
running command, an outage with identical-byte recovery, and install/disable/
uninstall all behaved as documented; protobuf and API responses agreed. After
the tab closed, the tool result, answer and `stop` still arrived in the same turn.
Killing an in-flight sender and upgrading with queued content were replayed from
recorded payloads rather than demonstrated natively. That run also showed common
credential forms, such as `AWS_SECRET_ACCESS_KEY` and database URL passwords,
passing through unredacted; the redaction rules now cover them, checked by
component tests and installed-package checks rather than another native run.

## Latency

The two 24-call enabled-capture samples had candidate-subprocess p95 values of
132.573 ms and 126.308 ms, with maxima of 322.561 ms and 141.936 ms. Both exceed
the 100 ms target. A separate seven-call post-update smoke had p95/max 68.567 ms;
it does not replace those failed samples or the historical 135 ms p95 result.
These measurements exclude the test gate and host dispatch; they are not a
whole-host latency benchmark or evidence of an unavoidable upstream floor.

On Linux with Grok Build 3.34.23, 41 enabled calls had a p95 of 87.2 ms and a
maximum of 97.7 ms. This does not change the macOS result.

## Distribution validation

Implementation `aa017d2` adds the Python CLI, private runtime registration and
plugin packaging. The capture/state/OTLP adapter bytes remain identical to
`c8643e6`; CLI maintenance and interpreter startup changed. All 83 component
tests, Ruff lint/format, runtime mypy, real wheel/source builds, version/tag and
artifact checks, Twine and workflow syntax checks passed locally. These checks
do not establish GitHub Actions execution, registry publication or Marketplace
approval.

On the same Grok Build 3.34.14 Mac, a temporary local plugin appeared with all
seven hooks. Two marked synthetic turns completed Read/Shell actions but produced
no admitted gate events or batch, including a fresh chat after a window reload.
The dispatch cause remains unconfirmed. Discovery does not qualify plugin-only
capture or hosted Marketplace behavior.

With the CLI user-hook compatibility path, one marked native turn admitted seven
callbacks and produced one immutable batch with an AGENT root, inferred Read and
Shell children and root model identification. Delivery was to an owned synthetic
loopback receiver, not traceroot ingestion. All seven callbacks returned zero;
their candidate-subprocess median was 54.883 ms and p95/max 91.968 ms. This small
smoke excludes the gate/host and does not replace the two failed 24-call samples.
Native duplicate suppression across ordinary plugin/user-hook commands was not
established by the gated harness; installed component tests qualify that static
configuration guard.

The supported setup registers both the runtime and owned user hooks while OFF.
Runtime-only `install --plugin` requires separate host dispatch qualification.
Product uninstall/drain/purge completed; the guarded test harness then restored
original global hook/backup bytes and modes, original absence of the temporary
plugin/runtime registration and the original desktop view/draft. All owned
receivers/senders stopped. Other plugins were left untouched.

## Remaining gaps

On the named Mac build, individual model-step boundaries, generation-level errors,
actual native late callbacks, live 24-hour inactivity recovery, hosted ingest
and downstream replay effects remain unverified. Restart alone does not seal a
still-active generation. This remains a limited desktop preview.

Session closure and turn completion are distinct. A `sessionEnd` callback with
`final_status` set to `generating` does not finalize the turn; later tool results,
assistant responses and `stop` callbacks can still arrive. An open turn without
a later terminal event remains subject to the documented inactivity recovery.

Failed tools retain their error status and supplied message in metadata. The
error panel may show an unknown type when no exception event is available.

## Component checks

Component tests use synthetic events and a loopback HTTP receiver.

```sh
uv sync --locked --python 3.11.14
uv pip install --python .venv/bin/python pytest==8.4.2 ruff==0.15.0 mypy==1.19.0
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy desktop_tracing
```
