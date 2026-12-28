#!/bin/sh
# Swaps in a new MoneyMoney Cospend.app after the running one has quit.
# Started detached by updater.py from a copy inside the stage dir:
#   update_helper.sh <pid> <installed app> <new app> <stage dir> <lock file> <result file> <version>
# Waits until <pid> and every process running from the installed app have
# exited, moves the installed app into the stage dir, moves the new app into
# its place, and moves the old one back if anything fails. Then runs
# lsregister -f, removes the stage dir and the lock, and opens the app.
# Writes "ok <version>" or "failed: <reason>" to the result file, which the app
# shows on its next start, and appends to the app's log.
#
# Environment (tests): MMC_LSREGISTER, MMC_OPEN (default open), MMC_UPDATE_WAIT
# (seconds to wait for the app to quit, default 120), MONEYMONEY_COSPEND_LOG.
set -u

pid=$1 target=$2 new=$3 stage=$4 lock=$5 result=$6 version=$7
lsregister="${MMC_LSREGISTER:-/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister}"
opener="${MMC_OPEN:-open}"
wait_secs="${MMC_UPDATE_WAIT:-120}"
logfile="${MONEYMONEY_COSPEND_LOG:-$HOME/Library/Logs/moneymoney-cospend.log}"
old="$stage/old/$(basename "$target")"

log() {
  printf '%s update helper: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >> "$logfile" 2>/dev/null
}

finish() {  # finish <result line>
  printf '%s\n' "$1" > "$result" 2>/dev/null
  rm -f "$lock"
}

fail() {  # fail <reason>: nothing is left changed when this runs
  log "failed: $1"
  rm -rf "$stage" 2>/dev/null
  finish "failed: $1"
  exit 1
}

running() {
  kill -0 "$pid" 2>/dev/null && return 0
  pgrep -f "$target/Contents/MacOS/" >/dev/null 2>&1
}

ticks=0
while running; do
  ticks=$((ticks + 1))
  if [ "$ticks" -gt $((wait_secs * 5)) ]; then
    fail "the app did not quit within $wait_secs seconds; the installed version is unchanged"
  fi
  sleep 0.2
done

run() {  # run <cmd...>: logs stderr through log(), so the log file never decides success
  err=$("$@" 2>&1) && return 0
  rc=$?
  [ -n "$err" ] && log "$err"
  return "$rc"
}

run mkdir -p "$stage/old" || fail "cannot write next to the app; the installed version is unchanged"
run mv "$target" "$old" || fail "cannot move the installed app aside; the installed version is unchanged"

if ! run mv "$new" "$target" || [ ! -f "$target/Contents/Info.plist" ]; then
  if [ -e "$target" ]; then rm -rf "$target"; fi
  # A target that is still there would make mv put the old app inside it.
  if [ ! -e "$target" ] && run mv "$old" "$target"; then
    log "rolled back to the previous version"
    rm -rf "$stage"
    finish "failed: the new version could not be moved into place; the previous version is restored"
    "$opener" "$target" >/dev/null 2>&1
  else
    log "rollback failed; the previous app is at $old"
    finish "failed: the update broke halfway and the previous app could not be put back; it is at $old"
  fi
  exit 1
fi

if [ -x "$lsregister" ]; then
  "$lsregister" -f "$target" >/dev/null 2>&1 || log "note: lsregister failed"
fi
rm -rf "$stage"
log "installed version $version"
finish "ok $version"
"$opener" "$target" >/dev/null 2>&1 || log "note: could not reopen the app"
exit 0
