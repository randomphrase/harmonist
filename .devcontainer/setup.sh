#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ $# -gt 1 || ( $# -eq 1 && "${1:-}" != --check ) ]]; then
  echo "Usage: bash .devcontainer/setup.sh [--check]" >&2
  exit 2
fi

# Attachment only checks dependencies; it must not change shared installations.
if [[ "${1:-}" == --check ]]; then
  status=0
  sh scripts/check_installed_deps.sh --extra e2e || status=1
  if ! report=$(npm ls --depth=0 2>&1); then
    printf '%s\n' "$report" '' \
      'Browser package check failed. From this checkout inside the container, run:' \
      '  make browser-assets' >&2
    status=1
  fi
  exit "$status"
fi

# Explicit setup must not repoint the shared editable install to a worktree.
if [[ "$(pwd -P)" != "${HARMONIST_DEV_WORKSPACE:?Recreate the devcontainer to identify its primary checkout}" ]]; then
  echo "Shared setup belongs to $HARMONIST_DEV_WORKSPACE; use a separate environment for this worktree." >&2
  exit 1
fi

# Dev Containers remaps Linux UIDs after the Dockerfile's ownership setup.
# It fixes the home directory, but not /opt/venv or an existing cache volume.
sudo chown -R "$(id -u):$(id -g)" /opt/venv /home/vscode/.cache/uv

uv sync --locked --extra dev --extra e2e
playwright install --with-deps chromium webkit
make browser-assets
mkdir -p music .dev-data/config
