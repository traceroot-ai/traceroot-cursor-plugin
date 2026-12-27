# traceroot-cursor-plugin

[![PyPI version](https://img.shields.io/pypi/v/traceroot-cursor)](https://pypi.org/project/traceroot-cursor/)

Observability plugin for [Cursor](https://cursor.com) that sends per-turn traces to [traceroot](https://traceroot.ai).

Each turn of a local desktop agent becomes a trace in traceroot showing the prompt, tool calls, final answer and outcome, all grouped by conversation:

```
Desktop turn   AGENT  prompt, final answer, model, outcome
├── Read       TOOL   one span per tool call: input, output, error
└── Shell      TOOL
```

A failed tool call is marked as an error. A tool call with no observed completion is marked unfinished, with its end inferred from the last event of the turn.

Not captured: individual model calls, token usage, cost, selected model parameters, raw thoughts and transcripts. Terminal and cloud agents are not supported.

This is a limited desktop preview, tested with Grok Build 3.34.14 on macOS and 3.34.23 on Linux. On macOS it missed its latency target. See [validation results and support limits](docs/validation.md) before use.

---

## Installation

Install [traceroot-cursor](https://pypi.org/project/traceroot-cursor/) from PyPI with [uv](https://docs.astral.sh/uv/), then register its hooks with Cursor:

```bash
uv tool install --python 3.11.14 traceroot-cursor
traceroot-cursor install
```

The package needs Python 3.11, which uv downloads when needed. If your shell cannot find `traceroot-cursor`, run `uv tool update-shell` and open a new terminal.

`install` adds its own entries to `~/.cursor/hooks.json` and keeps your other hooks. Tracing stays off until you [turn it on](#configuration). Reload the Cursor window afterwards.

The plugin is not on the Cursor Marketplace yet. To try the plugin files locally, see [installation routes](docs/distribution.md).

To update, stop active agents and turn tracing off before replacing the package:

```bash
traceroot-cursor disable
uv tool install --upgrade --python 3.11.14 traceroot-cursor
traceroot-cursor install
```

Then turn tracing on again. To uninstall:

```bash
traceroot-cursor disable
traceroot-cursor uninstall
uv tool uninstall traceroot-cursor
```

`uninstall` removes only its own hooks and discards unsent traces. See [Update](docs/distribution.md#update) and [Uninstall](docs/distribution.md#uninstall) for what each step keeps and waits for.

---

## Configuration

Tracing is opt-in. Turn it on from a terminal:

```bash
traceroot-cursor enable --endpoint https://app.traceroot.ai
```

Enter your traceroot API key at the prompt. Find it at [app.traceroot.ai](https://app.traceroot.ai) → Settings → API Keys, and use a project set aside for this preview.

| Setting           | Required | Description                                                                                                     |
| ----------------- | -------- | --------------------------------------------------------------------------------------------------------------- |
| API key           | Yes      | Your traceroot API key. Entered at the prompt, never as an option.                                              |
| `--endpoint`      | Yes      | traceroot base URL: `https://app.traceroot.ai`, or your own address when self-hosting.                          |
| `--metadata-only` | No       | Leave out prompts, answers, tool input and output, and error messages. See [Privacy](#privacy). Off by default. |

Settings come only from this command, not from environment variables, and are stored with unsent traces in `~/.traceroot-desktop`. To change them, run `enable` again; do not edit the files. Invalid settings are rejected and the working ones kept. Changing the destination, key or content setting discards traces that have not been sent.

To turn tracing off, run `traceroot-cursor disable`.

If nothing shows up in traceroot, run `traceroot-cursor status`. It prints counts of what was accepted, dropped and recovered, without any captured content.

---

## Sending and retries

- A turn is sent in the background when it ends. Closing a chat tab while the agent is still working leaves the turn open for its later results. A turn with no activity for 24 hours can be closed as interrupted.
- Each network attempt has a five-second limit. A turn is retried for up to 20 attempts and 24 hours, always with the same content and IDs. After a restart, the next hook resumes unsent turns.
- A turn can be lost when every attempt fails, the local queue is full or damaged, or the settings change before it is sent. A single event can be lost when local state is busy for 100 ms; the agent continues.
- A successful response means traceroot queued the turn, not that the trace is visible yet. Exactly-once delivery is not promised.
- Some Cursor versions do not say which turn a tool call belongs to. The call is then attached to the only open turn of that conversation and marked `traceroot.desktop.correlation_inferred`. If the match is ambiguous, the call is dropped. See [tool association](docs/validation.md#tool-association).

---

## Privacy

Content is on by default once tracing is enabled. Use `--metadata-only` to leave it out:

|                                                  | Default           | `--metadata-only` |
| ------------------------------------------------ | ----------------- | ----------------- |
| Conversation id, turn structure, timestamps      | yes               | yes               |
| Model name                                       | yes               | yes               |
| Tool names, success or failure                   | yes               | yes               |
| Turn outcome                                     | yes               | yes               |
| Prompts, answers, tool input and output          | yes, up to 16 KiB | no                |
| Error messages (they can quote files or prompts) | yes, up to 16 KiB | no                |

Your traceroot key and common credential patterns are masked before anything is stored or sent. Masking is best effort, so content can still contain sensitive information:

- Unrecognized names and ambiguous text may not be masked, such as a value separated from its credential name by a comma, or an unquoted password containing spaces.
- Masking can also hide too much: an unreadable credential value, or code with a credential-like arrow-function parameter, can mask the rest of the output.
- JSON inside content is decoded for masking, so its formatting may change.

Email addresses and workspace paths are not collected as separate fields, but they can appear inside captured content. A hash of the workspace is kept locally to match tool calls and is never sent.

---

## License

Apache License 2.0. See [LICENSE](LICENSE).
