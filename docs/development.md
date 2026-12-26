# Development with a devcontainer and Emacs

For application execution conventions, see [Async execution and ownership](async.md).

The workspace provides Python 3.15, uv, Node 26 with npm, Git, Make, zsh, and Oh My Zsh.
It is defined by `.devcontainer/devcontainer.json`, so the
[Dev Container CLI](https://github.com/devcontainers/cli) and VS Code build and
run it the same way. Emacs stays on the host, including when managed by Nix Home
Manager. The container user is `vscode`; on Linux hosts the CLI matches its
UID/GID to yours, so files written in the checkout keep your ownership.
This remapping happens after the Dockerfile's ownership setup. Full setup gives
the remapped user ownership of `/opt/venv` and both Docker volumes (the uv cache
and `node_modules`). Ordinary attachments only check dependencies.

## Host prerequisites

Install [Docker Engine](https://docs.docker.com/engine/install/) and its Compose
plugin on the machine holding this checkout. On Ubuntu, install the buildx
plugin too, which Compose uses for builds:

```sh
sudo apt install docker.io docker-compose-v2 docker-buildx
```

Check that these work as your user:

```sh
docker version
docker compose version
docker run --rm hello-world
```

The Dev Container CLI needs Node and npm on the host:

```sh
npm install -g @devcontainers/cli
devcontainer --version
```

Home Manager can supply client tools, but the host also needs a running Docker
daemon. No host Python environment is required.

## Create the workspace

From the repository root:

```sh
devcontainer up
devcontainer exec zsh
```

`devcontainer up` builds the image, starts the container `harmonist-dev`, and
runs `.devcontainer/setup.sh` on creation. Setup installs the locked dependencies
in `/opt/venv`, which is on PATH for terminals, login shells, and Docker exec,
plus Playwright browsers and browser assets. Attachments run the lightweight
`.devcontainer/setup.sh --check`: it installs nothing and reports dependency drift
with refresh instructions. Successful checks are silent; failures appear in the
lifecycle output with a nonzero exit status.
The checkout is mounted at
`/workspaces/harmonist`; edits persist on the host. The production Dockerfile and
root Compose file are for deploying the app.

The second command opens zsh with Oh My Zsh. Personal shell configuration
belongs in a dotfiles repository rather than the image:
`devcontainer up --dotfiles-repository <url>` installs it in each new container.

Inside the container:

```sh
make check
make demo
```

`make check` and `make test` run the Python suite across four processes, matching
CI, and report the slowest test phases. `make check TEST_WORKERS=0` runs serially
for debugging or a machine with less memory. Each supported Python version's CI
job retains a `pytest-results-<version>` JUnit artifact, including successful runs.
These checks run without browser dependencies; `make e2e` remains separate.

Open http://localhost:8000 on the Docker host. The port is published on host
loopback only. Demo mode supplies sample albums and mocks Bandcamp/MusicBrainz;
no account or music files are needed. `make demo` enables live reload and keeps
demo settings in `.dev-data/demo-config/`. Stop the server with Ctrl+C. From
Emacs, use `C-x p c` with `make demo` and `M-x kill-compilation` to stop it.
The [README recording guide](demo.md) has the setup and shot list for each clip.

For ordinary development, run
`uvicorn harmonist.web.main:app --reload --host 0.0.0.0`. Music goes in `music/`
and config in `.dev-data/config/`, both ignored by Git and preserved on rebuild.
Use copies of albums when testing tagging or file moves. Run `make css` after
template changes, or `make css-watch` in another container terminal. The pinned
Tailwind binary downloads on first use.

## Restart and rebuild

```sh
# Stop / resume the existing workspace:
docker stop harmonist-dev
devcontainer up

# Rebuild after changing anything in .devcontainer/:
devcontainer up --remove-existing-container

# Check after a pull or lockfile change in an existing session:
devcontainer exec bash .devcontainer/setup.sh --check

# Refresh explicitly when needed:
devcontainer exec bash .devcontainer/setup.sh
```

The attachment check uses `uv sync --locked --extra dev --extra e2e --check
--inexact --no-install-project` and `npm ls --depth=0`. The Python check compares
the selected dependencies with `uv.lock`, tolerating unrelated installed tools
and ignoring Harmonist's editable installation. The npm check detects missing or
wrong versions of the exactly pinned direct dependencies in `package.json`; it
does not verify the full npm lockfile. Neither check validates installed browser
builds, system libraries, generated assets or the imported checkout.

A pull or branch switch during a live session does not trigger a hook. Neither
do ordinary `devcontainer exec`, `docker exec`, or Emacs/TRAMP connections.
Another `devcontainer up` or VS Code attachment runs the checks. `make check`
also starts with `make deps-check`, which checks Python runtime/dev dependencies
without requiring e2e packages or npm in non-container environments.

Explicit setup synchronizes Python, installs Playwright browsers and their
system libraries, and rebuilds browser assets. A metadata mismatch fails without
rewriting `uv.lock`. Exact sync removes unrelated Python packages; personal tools
belong in separate environments. For only an npm update, `make browser-assets`
inside the container installs and rebuilds the browser assets.

Existing containers need one recreation to load changed lifecycle configuration
and `HARMONIST_DEV_WORKSPACE`, which identifies the primary mounted checkout.
The rebuild command replaces container-local environments and files, so finish
sessions using them first and include any dotfiles options again.

Python dependencies are resolved in the committed `uv.lock`. Development, CI
and release images install with `uv sync --locked`, so a manifest change without
its resolution fails the build. `uv lock` updates the resolution after a
`pyproject.toml` edit; `uv lock --upgrade-package NAME` upgrades one dependency.
Both files belong in the same commit. MusicBrainz's client is a Git dependency
pinned to a full revision, built in the image's builder stage; the runtime
contains neither Git nor uv.

A rebuild creates a new container, and setup runs again in it; `/opt/venv` does
not survive the old container. The uv download cache lives in the
`harmonist-uv-cache` volume, so reinstalling is quick. The fixed name
`harmonist-dev` supports one workspace at a time; change it and the published
port in `devcontainer.json` if you need multiple checkouts running
simultaneously.

VS Code users can also use **Dev Containers: Reopen in Container**, which reads
the same `devcontainer.json`.

### Worktrees and shared environments

Full setup belongs to the primary checkout. Running its setup script from a nested
worktree is refused before dependencies change: syncing there would repoint the
shared editable install and could replace another branch's dependencies. A
rebuild installs the primary checkout's local lockfile; it does not update Git
branches or synchronize other worktrees.

Worktree-specific environments belong outside the mounted host `.venv`. For
example, from a worktree inside the container:

```sh
UV_PROJECT_ENVIRONMENT=/tmp/harmonist-worktree-venv uv sync --locked --extra dev --extra e2e
UV_PROJECT_ENVIRONMENT=/tmp/harmonist-worktree-venv PATH="/tmp/harmonist-worktree-venv/bin:$PATH" make check
```

Each worktree needs a distinct environment path. These temporary environments
are lost on recreation. Check the imported `harmonist.__file__` when comparing
runs; dependency versions alone do not establish which checkout is being tested.

Attachment checks do not change shared dependencies. Before explicit setup,
coordinate with other sessions and finish tests or servers using that environment;
run one setup at a time. Restart long-running Python processes after an update.

## Browser dependencies

HTMX, Idiomorph and the Inter and Fira Code web fonts (from Fontsource) are
pinned in `package.json` and `package-lock.json`. The production Docker build
installs them in a separate Node stage and copies only their browser scripts,
font stylesheets, font files and licenses into the Python image. The app serves
those files locally, so a page asks no other host for anything; Node and
`node_modules` are not runtime dependencies.

The devcontainer mounts a separate Docker volume at `node_modules/` for each
workspace. This lets `npm ci` replace packages even when the host checkout
contains packages owned by another user. The generated files in `static/vendor/`
remain visible on the host.

For development outside the container, Node 24 or newer and npm are needed
once after cloning, and after changes to the lockfile:

```sh
make browser-assets
```

This runs `npm ci` with package lifecycle scripts disabled, then copies the
locked distributions into `static/vendor/`. That directory and `node_modules/`
are generated and ignored by Git. The template uses the existing static-file
cache versioning so a new build refreshes the browser's scripts and font
stylesheets.

Dependabot checks the npm packages weekly, grouping minor and patch updates.
Its PRs change the manifest and lockfile; the ordinary container and browser
test builds then use those new versions. Nothing the build copies is committed
or manually refreshed.

For a deliberate version change:

```sh
npm install --save-exact --ignore-scripts htmx.org@<version> idiomorph@<version>
npm run build
make check
make e2e
```

Commit the manifest and lockfile together. `npm ci` checks that they agree
and verifies package integrity. The browser suite exercises the generated
scripts with external requests blocked as well as the app's normal interactions.

## Browser tests and timings

CI runs both browser jobs in a digest-pinned Playwright image containing the
browser builds and their system libraries, with Python 3.15 selected separately
by `setup-python`. It does not install OS packages or download browsers per run.
The browser jobs share a Python dependency cache. The CSS install and each
Python test interpreter use separate caches.

Dependabot groups the Python Playwright update (`pyproject.toml` and `uv.lock`)
with the image tag and digest in [the browser Dockerfile](../.github/playwright/Dockerfile)
in a weekly PR. CI reads its single `FROM` line and checks the tag against the
Python pin before starting the browser jobs. Each job also checks the installed
package against the driver version inside the image.

If the two releases arrive at different times, or for a manual upgrade, the
matching image is `mcr.microsoft.com/playwright/python:v<version>-noble`.
`docker buildx imagetools inspect` on that tag reports the image index digest
to use in the Dockerfile. The tag and digest belong in the same change as the
Python update.

The devcontainer's setup installs the e2e extras and their matching browser
builds, so the suite runs there once the container is created. After a
Playwright upgrade, install them again:

```sh
uv sync --locked --extra dev --extra e2e
playwright install --with-deps chromium webkit
E2E_TRACE_DIR=/tmp/e2e-traces make e2e
```

`make e2e` runs the whole suite on four workers. CI splits it across two
parallel runners, each with four workers. Each runner collects the same tests,
then assigns whole modules in descending order of case count to the runner
with fewer cases so far. This keeps each module's demo server on one worker.
To reproduce one CI job, add `--e2e-shard=1` or `--e2e-shard=2` to the
following command. Omitting the option runs all selected cases.

```sh
RUN_E2E=1 E2E_TRACE_DIR=/tmp/e2e-traces pytest test/e2e -q -rs \
  -n 4 --dist loadscope --durations=30 --junitxml=/tmp/e2e-results.xml
```

The duration report separates slow setup, test calls, and teardown. JUnit times
include all three phases. CI retains `e2e-results-1` and `e2e-results-2` on
successful and failed runs. Each failing job uploads its own `e2e-traces-1`
or `e2e-traces-2`. Combine both reports when comparing case IDs. The browser
stage ends when the last runner finishes. Summing test durations measures
worker time because tests run concurrently. Compare the same revision,
dependency versions, worker count, and tracing mode.

Each worker reuses its Playwright driver and browser processes through
`browser_factory`. Each `browser.new_page(...)` creates an isolated context;
the fixture closes contexts even after a failed assertion. Passing tests drain
active route handlers; failed tests discard abandoned callbacks so cleanup cannot
deadlock behind the failure. A separate Python fork server per worker preloads
the web stack. Each demo server still starts in a fresh process with its own
configuration, temporary directory and listening socket. The application and
fixture-specific patches are created only in the child.

Waits observe requests, DOM conditions, or scoped HTMX lifecycle events.
`htmx_complete` arms an observation before an action and follows that request
through its completion; `htmx_ready` waits for a particular control to be wired.
Timer tests use Playwright's clock. The
[testing skill](../.agents/skills/testing/SKILL.md) describes the alternatives
to fixed sleeps, including positive controls for negative assertions. Check
changed synchronization repeatedly with `E2E_LATENCY_MS=300` and four workers.
