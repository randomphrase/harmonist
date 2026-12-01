#!/bin/sh
# Check runtime/dev dependencies without changing the environment or lockfile.
# Extra uv arguments let the attachment hook also check e2e dependencies.
# Ignore unrelated tools and the editable project itself: a worktree can share
# dependencies while its own install would repoint the shared environment.
set -eu
cd "$(dirname "$0")/.."

# Whoever installs with something else has no uv to ask.
command -v uv >/dev/null 2>&1 || exit 0

if report=$(uv sync --locked --extra dev "$@" --check --inexact --no-install-project --color never 2>&1); then
    exit 0
fi

cat >&2 <<EOF
Python dependency check failed:
$report

To refresh the primary devcontainer checkout, from the host:
  devcontainer exec bash .devcontainer/setup.sh
For a worktree or another environment, with its UV_PROJECT_ENVIRONMENT selected:
  uv sync --locked --extra dev --extra e2e
EOF
exit 1
