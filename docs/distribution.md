# Installation routes

[Back to the README](../README.md)

The Cursor plugin and direct CLI use the same installed Python adapter and
private capture configuration. Both require explicit enablement with a dedicated
project key. See [native validation](validation.md) for the limited preview's
capabilities, failed latency samples and remaining gaps. The Python package is
published on PyPI; a Marketplace listing is a separate step and has not occurred.

## Install the Python runtime

Outside an agent turn:

```sh
uv tool install --python 3.11.14 traceroot-cursor
traceroot-cursor install
```

The CLI registers its interpreter in `~/.traceroot-desktop/python-path` with
mode 600 and adds owned entries to `~/.cursor/hooks.json`, preserving unrelated
settings. Capture stays OFF. Use this setup for both the plugin and direct
routes: user hooks provide the desktop compatibility path even when plugin-only
callbacks do not run.

The plugin launcher reads the registered absolute interpreter instead of relying
on the Dock-launched app's PATH. User hooks, plugin hooks, senders and network
workers run Python in isolated mode, excluding workspace modules and
`PYTHONPATH` from installed imports. Hooks never download dependencies or prompt
for keys. Install uses a persistent environment; do not register an ephemeral
`uvx` environment as a runtime. If your shell cannot find the CLI, run
`uv tool update-shell` and open a new terminal.

## Add the Cursor plugin

For local review before listing, copy the plugin files from a checkout of this
repository:

```sh
mkdir -p ~/.cursor/plugins/local/traceroot-observability
cp -R .cursor-plugin hooks scripts ~/.cursor/plugins/local/traceroot-observability/
```

Use that destination only when it is yours and contains no unrelated plugin.
Reload the desktop window and confirm the plugin under Customize. Local imports
must be allowed; an Enterprise administrator may need to enable them. Use a real
directory: the host skips a symlink to a checkout elsewhere. See the
[host plugin guide](https://docs.grok.com/build/agents-window/plugins).

After listing approval, install the Marketplace plugin instead of the local
copy. Do not keep both copies: the host can load both, and the user-hook guard
does not deduplicate two plugin copies. The manifest is
`.cursor-plugin/plugin.json`; `hooks/hooks.json` declares seven supported events.
The direct CLI route needs no plugin copy or Marketplace installation.

On Grok Build 3.34.14, local plugin discovery displayed all seven events, but two
marked native turns produced no admitted gate events or exported batch, including
a fresh chat after window reload. That observation does not establish the
underlying cause or hosted Marketplace behavior. Keep the CLI-installed user
hooks for the compatibility path; discovery alone does not prove callback
execution. The plugin callbacks skip events covered by owned user hooks, so
supported coexistence does not depend on two exporters racing to deduplicate.

## Enable capture

Reload the desktop window after installation, then configure from a terminal:

```sh
traceroot-cursor enable --endpoint https://app.traceroot.ai
```

Enter the dedicated project key at the private prompt. Add `--metadata-only`
when enabling to omit content. Keep keys out of agent chats and repository files.
See [Privacy](../README.md#privacy) for capture and redaction limits.

## Update

Stop active agents and disable with the old runtime before replacing files:

```sh
traceroot-cursor disable
uv tool install --upgrade --python 3.11.14 traceroot-cursor
traceroot-cursor install
traceroot-cursor enable --endpoint https://app.traceroot.ai
```

Keep the previous runtime available until disable/drain succeeds. Install
refreshes both the user-hook command and plugin runtime registration while OFF.
For a local plugin copy, replace its same owned files while capture is OFF too.
A ten-second drain timeout requires leaving capture OFF and retrying after the
old worker exits. Current-version CLI writers serialize; older CLI writers,
in-flight old hooks and external edits remain outside that contract. An update
that changes the masking rules discards queued content instead of sending it.

Close other editors of the hooks file during install, update or uninstall.
Conflict checks are optimistic; external writers do not use the adapter's locks
and can race a final file replacement. Each successful hook update first saves
the previous settings to `~/.cursor/hooks.json.traceroot-backup`; uninstall
leaves that backup in place rather than restoring it.

When changing between local and Marketplace plugin copies, disable first,
remove the old plugin copy, install the new one and refresh the CLI installation
before explicitly enabling. Switching to direct CLI operation only requires
removing the plugin copy while OFF and retaining the installed user hooks.

## Uninstall

For either route:

```sh
traceroot-cursor disable
traceroot-cursor uninstall
```

Then remove the plugin through Cursor, or remove only your owned local plugin
directory, and run `uv tool uninstall traceroot-cursor`. The CLI removes owned
user hooks, runtime registration and configuration, drains the sender and purges
open/queued content. It retains the documented backup and bounded content-free
state. Unrelated settings are preserved semantically; formatting/permissions may
change. Removing the plugin in Cursor alone does not disable a running sender,
remove user hooks or purge data.

## Runtime-only setup

`install --plugin` only registers the interpreter while OFF, leaving user hooks
unchanged. It is available for hosts where native plugin dispatch has separately
been qualified; it is insufficient for the observed 3.34.14 plugin-only case.
`uninstall --plugin` disables/drains and purges shared capture configuration and
registration without editing user hooks. It does not remove compatibility hooks;
use ordinary `uninstall` for the recommended setup.

Plugin dispatch skips an event when the default user hooks file contains an owned
adapter hook for that event/home. An unreadable or malformed inventory also
makes plugin capture skip. This is a static-configuration guard: external edits
can race it, and custom wrappers, project hooks and other imports are not
recognized as owned user hooks. Close external settings editors during maintenance.
