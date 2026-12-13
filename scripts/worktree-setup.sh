#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../engine"

if ! command -v pnpm >/dev/null 2>&1; then
  printf '%s\n' 'Install the pnpm version pinned in engine/package.json and run scripts/worktree-setup.sh again.' >&2
  exit 1
fi

if install_output=$(pnpm install --frozen-lockfile --offline --reporter=append-only 2>&1); then
  printf '%s\n' "$install_output"
else
  status=$?
  case $install_output in
    *ERR_PNPM_NO_OFFLINE_TARBALL*|*ERR_PNPM_NO_OFFLINE_META*)
      printf '%s\n' 'The pnpm store is missing a locked package. Retrying with --prefer-offline.' >&2
      exec pnpm install --frozen-lockfile --prefer-offline
      ;;
    *)
      printf '%s\n' "$install_output" >&2
      exit "$status"
      ;;
  esac
fi
