# traceroot-cursor-plugin

Local desktop agent tracing for TraceRoot. This implementation is awaiting live
desktop validation. The hook contract is based on the documented version 1 JSON
events. No specific desktop build or operating system has been validated live.

## Local setup

Use an isolated Python 3.11 environment (the proposed desktop validation runtime
is 3.11.14). From the checkout:

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install .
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

## Delivery

One observed terminal generation becomes one root span; successful or failed
tools with correlatable IDs and durations become children. Aborted and failed
generations retain available partial observations. Inactivity for 24 hours can
seal an inferred interruption. Model metadata is retained on the root; separate
model child boundaries require live evidence. Delivery is best effort with frozen
batch bytes, bounded retry and stable IDs. A successful HTTP response establishes
queue acceptance, not trace visibility. Restarting the sender or invoking another
hook resumes compatible pending work. No exactly-once delivery is promised.
Terminal and cloud agents are outside this implementation.

## Development checks

```sh
.venv/bin/pip install pytest==8.4.2 ruff==0.14.8 mypy==1.19.0
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy desktop_tracing
```

Tests use synthetic events and a loopback HTTP test receiver. Live desktop and
TraceRoot acceptance remain pending.
