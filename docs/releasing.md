# Version bumps and releases

[Back to the README](../README.md)

A version bump, a GitHub release, a Python registry publication and a Cursor
Marketplace listing are separate steps. Feature pushes and ordinary merges do
not publish packages or releases. No initial package or marketplace listing has
been published from this preview.

## Prepare a version bump

Create a branch and update the package, runtime lock and plugin manifest
together, using the next approved stable version:

```sh
python3 scripts/release.py bump 0.1.1
uv lock --check
python3 scripts/release.py check
```

The example prepares the next patch version; it does not create a tag, release
or PR. The first release may use the current initial version without a bump.
Open a version-bump PR and review its diff, release notes and upgrade sequence.
The three file replacements are not a filesystem transaction. If a write fails,
inspect and restore the partial version edits from Git before retrying; the
mandatory check rejects mixed versions.
CI on pull requests and main checks version agreement, Ruff, mypy and component
tests, then builds and validates the wheel/source archive on Linux and macOS.
Each distribution is installed into a separate clean runtime outside the checkout.
The installed CLI is checked for disabled capture, repeated installation without
duplicate hooks, permission-hook replies and preservation of unrelated settings
through uninstall. These checks use disposable homes and do not enable capture.
These are package/component checks, not native desktop acceptance.

After review and merge, tag the approved exact commit as `vX.Y.Z` and explicitly
publish a GitHub release for that tag. The tag must match the package, lockfile
and plugin manifest versions exactly. Do not publish directly from a feature
branch or guess the target from a moving branch name.

## Release workflow

`.github/workflows/pypi-publish.yml` runs on `release: published`. Its first job
checks out the release tag, validates its version, installs the locked runtime,
runs checks/tests and builds both distributions. It rejects a tagged commit that
is not an ancestor of `main`, including an unmerged feature-branch release.
The artifact check rejects
unexpected files and stale source bytes. Only those validated artifacts are
uploaded after both clean-install checks pass; the publication job downloads
them without rebuilding. Pushing a tag alone does not upload a package: the
matching GitHub release must be explicitly published.

The `publish` job uses PyPI Trusted Publishing through GitHub OIDC, with
`id-token: write` limited to that job. It has no stored registry token. Before
the first release, a maintainer must:

1. Verify ownership/availability of the `traceroot-desktop` project on PyPI.
2. Configure its trusted publisher for GitHub owner `traceroot-ai`, repository
   `traceroot-cursor-plugin`, workflow `pypi-publish.yml`, environment `pypi`.
3. Configure the GitHub `pypi` environment's required reviewers and allowed
   release tags. Declaring the environment in YAML does not configure approval
   rules or prove that the publisher/account exists.
4. Confirm the release workflow and package checks on the exact release commit.

For a new project, configure a pending trusted publisher in the PyPI account
before the first upload; an absent public package does not establish that its
name is available. Keep the same owner, repository, workflow and environment
values listed above. Verify these account settings directly before publishing.

Once a version is actually available on PyPI, users can install it directly:

```sh
uv tool install --python 3.11.14 traceroot-desktop==0.1.0
```

That is the initial-version example for after publication. Until then, install
from a reviewed checkout as described in [distribution](distribution.md).
Validate registry metadata/provenance and a clean install after publication.

## Release announcement

The shared `announce-release-discord.yml` runs on a published GitHub release,
using the organization `DISCORD_RELEASE_CHANNEL_WEBHOOK_URL` secret. Its manual
dispatch reannounces an existing release and sends a real message; use it only
when an announcement is intended. No duplicate repository secret is needed.
This workflow announces GitHub release notes independently of PyPI publication;
an announcement alone does not establish that the package upload succeeded.

## Cursor Marketplace

The marketplace uses the public plugin repository and
`.cursor-plugin/plugin.json`, not the Python registry upload. Before submission,
qualify the exact manifest/hooks/runtime setup through a local plugin install
using the [host guide](https://docs.grok.com/build/agents-window/plugins), and
retain the exact desktop build and behavior evidence. Existing native adapter
evidence does not establish plugin discovery or marketplace approval.

Submit the reviewed repository through the
[Marketplace publish page](https://cursor.com/marketplace/publish). The host
team reviews the submission. Do not advertise a listing, managed updates or
approval until verified. Marketplace caching/update timing is host-controlled
and must be qualified separately from a Python CLI runtime update. For every
runtime replacement, stop agents and use the OFF/drain sequence in
[distribution](distribution.md); then refresh both plugin files and the CLI
runtime registration before explicitly enabling capture.
