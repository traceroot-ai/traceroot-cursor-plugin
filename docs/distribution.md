# Installation routes

[Back to the README](../README.md)

The Cursor plugin and direct CLI use the same Python capture adapter. Both
require explicit enablement with a dedicated project key. This is a limited
desktop preview; see [native validation](validation.md) for demonstrated
capabilities, latency failures and remaining gaps. The marketplace listing and
Python registry publication are separate release steps and have not occurred.

## Plugin setup

Install the package outside an agent turn, from a reviewed checkout:

```sh
uv tool install --python 3.11.14 .
traceroot-cursor install --plugin
```

For local review before listing, copy the plugin files from this checkout:

```sh
mkdir -p ~/.cursor/plugins/local/traceroot-observability
cp -R .cursor-plugin hooks scripts ~/.cursor/plugins/local/traceroot-observability/
```

Only use that destination when it is yours and contains no unrelated plugin.
Reload the desktop window and confirm the plugin under Customize. Local plugin
imports must be allowed; an Enterprise administrator may need to enable them.
Use a real directory there: the host skips a symlink to a checkout elsewhere.
See the [host plugin guide](https://docs.grok.com/build/agents-window/plugins).
For local updates, disable capture before replacing those same plugin files.
Remove only this owned local plugin directory when uninstalling a local copy.
Do not keep a local and marketplace copy installed together; the host can load
both, and the user-hook duplicate guard below does not deduplicate two plugin
copies.

Once approved, install the Marketplace listing instead. The plugin manifest is
`.cursor-plugin/plugin.json`; `hooks/hooks.json` supplies seven supported events.
An installed marketplace plugin supplies its own hooks, so do not also run the
user-hook installer for that route.

`install --plugin` records the running interpreter in
`~/.traceroot-desktop/python-path` with mode 600. The launcher reads that absolute
path instead of relying on the Dock-launched app's PATH. Python runs in isolated
mode so workspace modules and `PYTHONPATH` cannot shadow the installed adapter.
Hooks do not bootstrap an environment, download packages or prompt for keys.
A missing runtime exits1, which the host treats as a fail-open tracing failure.
Registration starts OFF and refuses enabled capture, sharing the maintenance
locks and previous-worker drain with direct installation.

Reload the desktop window, then configure the project from a terminal:

```sh
traceroot-cursor enable --endpoint https://app.traceroot.ai
```

Enter the dedicated project key at the private prompt. Add `--metadata-only`
when enabling to omit content. Keep keys out of agent chats and repository files.

## Direct CLI setup

The direct route installs the same package and registers owned user hooks:

```sh
uv tool install --python 3.11.14 .
traceroot-cursor install
```

Use the enable command above after reloading the desktop window. Installation
preserves unrelated user settings. `uv tool install` supplies a persistent tool
environment; do not register an ephemeral `uvx` environment as a hook runtime.

## Change routes and update

Stop active agents and disable capture with the old runtime before replacing
files. To switch from user hooks to plugin hooks:

```sh
traceroot-cursor disable
traceroot-cursor uninstall
traceroot-cursor install --plugin
traceroot-cursor enable --endpoint https://app.traceroot.ai
```

Install/enable the plugin in Cursor as part of that switch. Uninstall discards
old captured content and the old key; re-enter the key when enabling. For the
reverse switch, disable, run `uninstall --plugin`, remove the plugin in Cursor,
then run `install` and explicitly enable.

If both sources are present, plugin hooks skip an event when the default user
hooks file has an owned adapter hook for that event/home. Unrelated hooks remain
active. An unreadable or malformed user-hook inventory also makes plugin capture
skip, preserving the fail-open agent behavior. This is a static-configuration
duplicate guard; external hook/configuration edits can race it. Custom copies
of hook commands, project hooks and other import mechanisms are not recognized
as owned user hooks. Use one supported route, keep capture OFF during migration
and close external settings editors.

To replace an installed checkout while staying on plugin hooks:

```sh
traceroot-cursor disable
uv tool install --reinstall --python 3.11.14 .
traceroot-cursor install --plugin
traceroot-cursor enable --endpoint https://app.traceroot.ai
```

Keep the previous runtime available until disable/drain succeeds. A ten-second
worker-drain timeout requires leaving capture OFF and retrying after the worker
exits. Different older CLI writers, in-flight old hooks and external edits remain
outside the serialization contract.

## Uninstall

For plugin hooks:

```sh
traceroot-cursor disable
traceroot-cursor uninstall --plugin
```

Then remove the plugin in Cursor's plugin settings and run
`uv tool uninstall traceroot-desktop`. The plugin-only uninstall removes the
runtime registration and configuration and purges open/queued content without
editing user hooks or backups. Removing the plugin in Cursor alone stops its
future callbacks; it does not disable an already-running sender or purge data.

For direct user hooks, run `traceroot-cursor uninstall` before removing the
Python tool. That path removes owned user entries and runtime registration,
disables/drains capture and purges open/queued content, retaining the documented
settings backup and content-free bounded state. Unrelated settings are preserved
semantically; formatting/permissions may change. These paths share configuration,
so uninstalling either route disables capture for both.
