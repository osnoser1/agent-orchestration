#!/bin/sh
set -eu
[ "${AO_CMD_GUARD:-1}" != 0 ] || exit 0
root=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
node="$root/node_modules/.bin/node"
if [ ! -x "$node" ]; then node=node; fi
exec "$node" "$root/tooling/guard/pre-tool-use.mjs"
