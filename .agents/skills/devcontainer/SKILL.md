---
name: devcontainer
description: Design, implement, review or troubleshoot Harmonist's Linux devcontainer and dependency lifecycle. Use for Dockerfiles, devcontainer.json, setup and attachment hooks, environment isolation or container validation. Routine setup and usage follow docs/development.md.
---

# Harmonist devcontainer

Read [AGENTS.md](../../../AGENTS.md) and the
[development guide](../../../docs/development.md) before choosing commands.
Keep usage commands, supported versions and lifecycle behaviour in the guide;
update it alongside implementation changes. This skill guides the design. It
does not install hooks or prove that attachment currently refreshes dependencies.

## Establish the actual workspace

- Inspect `.devcontainer/devcontainer.json`, its Dockerfile, setup script and
  shell profile. The root Dockerfile and Compose file deploy the app.
- Read `pyproject.toml`, `uv.lock`, `package.json`, `package-lock.json` and the
  relevant Make targets before changing dependency setup. Harmonist uses the
  `dev` and `e2e` Python extras, not a dependency group named `dev`.
- Check the installed CLI version and help when relying on a lifecycle option
  or default. Editor integrations can bundle a different CLI. Derive minimum
  versions from features actually used; do not require platform-argument support
  for a Dockerfile that does not use it. Consult the
  [CLI changelog](https://github.com/devcontainers/cli/blob/main/CHANGELOG.md).
- Inspect container mounts and the imported checkout before changing a running
  environment. The fixed container name and published port intentionally support
  one primary workspace; nested Git worktrees may still share that container.

## Separate the image from workspace dependencies

Keep system tools, the supported Python and pinned uv in the image. Synchronize
workspace dependencies after the source mount is available. Image rebuilds use
the local checkout; they do not update Git branches or nested worktrees.

Keep the Linux Python environment outside the mounted host `.venv`. Preserve the
Dockerfile's container-wide `VIRTUAL_ENV`, `UV_PROJECT_ENVIRONMENT` and `PATH`, and
the matching editor interpreter. Check ordinary exec, login shells and any host
direnv integration: shell startup can replace PATH or activate the host venv.
Image environment changes require container recreation.

Cache downloads separately from installed environments. Preserve `UV_LINK_MODE`
appropriate to the cache mount, and container-user ownership. Do not share native
build outputs between incompatible platforms. See
[uv's Docker guide](https://docs.astral.sh/uv/guides/integration/docker/).
To keep Linux bind-mounted files owned by the host user, Dev Containers'
`updateRemoteUserUID` can remap the container user after the project Dockerfile
runs. Its remapping step changes home ownership, leaving `/opt/venv`
at the image's old UID; a reused cache volume can also retain old ownership.
Dockerfile-time `chown` cannot account for that later change. Keep the repair in
full setup, after remapping, and out of read-only attachment checks. This matters
when IDs differ; it is not evidence of a permissions problem on every host. See
[the UID-matching documentation](https://code.visualstudio.com/remote/advancedcontainers/add-nonroot-user).

## Keep attachment checks small

Separate initial provisioning, dependency checks and explicit refresh. Default
to check-and-notify on attachment; automatic installation is a separate policy
choice. Do not turn a freshness check into a general repair system. Prefer the
package manager's native checks and exit status over output parsing, fingerprint
caches, custom state or orchestration. Measure the actual no-change path before
adding optimizations.

Harmonist uses one setup script, with `--check` for attachment. Share inputs and
keep the check path free of ownership changes, installs and builds. Full setup
runs on creation; its attachment mode checks Python runtime/dev/e2e dependencies
and npm direct dependencies. Preserve that scope.
Use `uv sync --locked ... --check` for lockfile freshness; `uv pip check` only
checks compatibility among installed packages. `--inexact --no-install-project`
deliberately tolerates extra tools and excludes the editable project while still
checking its dependencies. Keep `make deps-check` usable without e2e packages.

`npm ls --depth=0` checks the direct requirements in `package.json`; Harmonist
pins them exactly. It is not a full comparison with `package-lock.json`, nor does
it validate generated assets. Package checks also do not validate Playwright
browser builds, system libraries or the imported checkout. State those limits;
leave installation and asset rebuilding to the documented explicit commands.

Keep failures visible, with a nonzero status and a useful refresh command. Use
`--locked` so inconsistent metadata fails without rewriting `uv.lock`;
`--frozen` skips that consistency check. Explicit exact sync removes unselected
packages, so personal tools belong in separate environments. See
[uv's sync guide](https://docs.astral.sh/uv/concepts/projects/sync/).

Creation can run both hooks. Ordinary CLI `up` runs attachment hooks on a reused
container unless skipped; `devcontainer exec`, plain Docker exec and TRAMP
connections do not run them. `postStartCommand` covers starts, not every
attachment. Git pulls and branch changes in a live session need an explicit
check. Inspect the configured hooks before claiming behaviour: a skill edit
alone does not enable it. Wait for initial setup before dependent tasks. See the
[lifecycle specification](https://github.com/devcontainers/spec/blob/main/docs/specs/devcontainerjson-reference.md#lifecycle-scripts)
and [CLI implementation](https://github.com/devcontainers/cli/blob/main/src/spec-common/injectHeadless.ts).

## Keep worktree environments separate

One shared environment cannot satisfy different lockfiles at once. Before calling
it outdated, compare the active worktree's lockfile with the primary checkout's
and inspect the installed versions. A successful rebuild can match the primary
checkout while differing from another worktree.

Syncing from a worktree also repoints Harmonist's editable install to that
worktree. Keep shared setup scoped to the checkout that owns the environment;
use a separate container-local environment for a worktree with different
dependencies. Select that environment consistently for sync, execution and
validation, and verify the imported source path. Coordinate explicit setup with
active sessions. Read-only attachment checks need no installation lock.

## Personalization and recreation

Keep personal repository URLs out of shared configuration. Use client dotfiles
support and distinguish CLI options from editor settings; preserve the intended
options when recreating the container. Inspect mounts before recreation and
identify which source files, settings, caches and private environments survive.

## Validate lifecycle changes

Match validation to the changed behaviour, following the
[testing skill](../testing/SKILL.md). For check-only hooks, exercise current and
stale dependencies and inconsistent metadata in a temporary checkout/environment;
verify exit status, refresh guidance and unchanged packages/lockfiles. Exercise
the actual hook when its wiring changes. Use distinct container names and ports
where isolation requires another container.

Image or provisioning changes warrant creation checks; a small notification hook
does not by itself justify a permanent container lifecycle test framework or CI
job. Report what was exercised and its limits. An image build alone does not
establish attachment behaviour.
