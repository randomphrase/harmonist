#!/bin/sh
# Stop `make check` when installed packages differ from the committed lockfile.
#
# A stale environment otherwise shows up as failures that look like bugs in the
# code. The devcontainer installs its packages once, when it is created, so a
# dependency that changes after that goes unnoticed unless something asks uv.
#
# --dry-run matters: worktrees share the devcontainer's environment, and really
# installing from one would repoint Harmonist's editable install at it. That
# repointing is also the one change the dry run reports that isn't staleness.
set -eu
cd "$(dirname "$0")/.."

# Whoever installs with something else has no uv to ask.
command -v uv >/dev/null 2>&1 || exit 0

report=$(uv sync --locked --extra dev --inexact --color never --dry-run 2>&1) || {
    printf '%s\n' "$report" >&2
    exit 1
}

stale=$(printf '%s\n' "$report" | grep -E '^ [+~] ' | grep -Ev '^ [+~] harmonist[ =]' || true)
[ -n "$stale" ] || exit 0

cat >&2 <<EOF
The installed packages don't match uv.lock. Missing or out of date:
$stale

In the devcontainer, from the host:  devcontainer exec bash .devcontainer/setup.sh
Elsewhere:                           uv sync --locked --extra dev --extra e2e
EOF
exit 1
