#!/bin/sh
[ "${AO_CMD_GUARD:-1}" != 0 ] || exit 0
dir=${0%/*}
[ "$dir" != "$0" ] || dir=.
node="$dir/../../node_modules/.bin/node"
if [ ! -x "$node" ]; then
  command -v node >/dev/null || exit 0
  node=node
fi
"$node" "$dir/pre-tool-use.mjs"
if [ "$?" -eq 2 ]; then exit 2; fi
exit 0
