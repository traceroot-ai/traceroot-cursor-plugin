# traceroot-cursor-plugin

[![PyPI version](https://img.shields.io/pypi/v/traceroot-cursor)](https://pypi.org/project/traceroot-cursor/)

traceroot plugin for [Cursor](https://cursor.com) that sends per-turn traces to [traceroot](https://traceroot.ai).

Each Cursor turn is traced with its prompt, tool calls, final answer, model name and outcome, grouped by conversation. It covers local desktop agents only, and Cursor does not report individual model calls or token counts, so traces do not include them.

---

## Installation

Install [traceroot-cursor](https://pypi.org/project/traceroot-cursor/) from PyPI with [uv](https://docs.astral.sh/uv/), then register its hooks with Cursor:

```bash
uv tool install --python 3.11 traceroot-cursor
traceroot-cursor install
```

---

## Configuration

Tracing is opt-in. Turn it on from a terminal and enter your API key when asked:

```bash
traceroot-cursor enable
```

| Setting           | Required | Description                                                                                                                                                   |
| ----------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| API key           | Yes      | Your traceroot API key. Find it at [app.traceroot.ai](https://app.traceroot.ai) under Settings > API Keys.                                                    |
| `--host-url`      | No       | traceroot base URL. Defaults to the hosted service. Set this only when self-hosting.                                                                          |
| `--metadata-only` | No       | Leave out prompts, answers, tool input and output, and error messages. They are captured by default, with common credential patterns masked where recognized. |

Reload the Cursor window after installing. To turn tracing off, run `traceroot-cursor disable`.

---

## License

Apache-2.0
