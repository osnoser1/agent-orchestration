#!/bin/bash
pid=
pending=
forward() {
  if [[ -z $pid ]]; then
    pending=$1
    return
  fi
  trap '' INT HUP TERM
  kill -s "$1" "$pid" 2>/dev/null || :
  wait "$pid" 2>/dev/null
  exit "$?"
}
trap 'forward INT' INT
trap 'forward HUP' HUP
trap 'forward TERM' TERM
(trap - INT QUIT; exec "$@") <&0 &
pid=$!
if [[ -n $pending ]]; then
  forward "$pending"
fi
wait "$pid" 2>/dev/null
exit "$?"
