#!/bin/sh
. "$(dirname "$0")/usb-env.sh"
cd "$USB" || exit 1
[ -n "${TS_HOSTNAME:-}" ] && export TS_HOSTNAME
# Prefix every bridge line with the Yun clock. The PC is off during WoL, so this
# file is the only timed record of a Wake press.
stamp_log() {
  while IFS= read -r line; do
    printf '%s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$line"
  done >> ./bridge.log
}

while :; do
  # The pipe is the logger. Its exit status is not the bridge's; any exit is a restart.
  ./yun-tailssh-bridge --state ./state 2>&1 </dev/null | stamp_log
  st=$?
  now=$(date '+%Y-%m-%dT%H:%M:%S%z')
  ts=$(date +%s)
  msg="$now yun-tailssh-bridge exited $st"
  printf '%s, restarting\n' "$msg" >> ./bridge.log
  printf '%s\n' "$ts" >> ./crash.times
  sh ./notify.sh "CRASH $msg" || true
  sleep 3
done
