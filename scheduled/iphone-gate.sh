#!/usr/bin/env bash
# ExecCondition for the OMEN iPhone backup: exit 0 runs it, exit 1 skips.
# The timer fires hourly, so the backup happens the first time each day the
# phone is reachable, over Wi-Fi or plugged in over USB. A run needs: no
# success yet today, fewer than 3 upload attempts today, the phone reachable
# (find_iphone), and working DNS. Also nags once a day when no iPhone backup
# succeeded in 3 days.

JOB=iphone
BACKUP_NAME="iPhone backup"
source "$(dirname "$0")/lib.sh"

MAX_UPLOADS=3

today=$(date +%F)
skip() {
  log "skip: $*"
  exit 1
}

stale_check 'The iPhone backup runs hourly on omen whenever the phone is on the home Wi-Fi or plugged into omen (most reliably while charging). Check `journalctl --user -u drive-backup-iphone` on omen, or run it by hand with:

```sh
~/Code/drive-profile-backup/scheduled/iphone-backup.sh
```'

if [[ -f $STATE_DIR/last-success ]] && [[ $(date -d "@$(cat "$STATE_DIR/last-success")" +%F) == "$today" ]]; then
  skip "already backed up today"
fi
read -r upload_day uploads 2>/dev/null <"$STATE_DIR/uploads" || true
if [[ ${upload_day:-} == "$today" ]] && ((uploads >= MAX_UPLOADS)); then
  skip "already tried uploading $uploads times today"
fi
find_iphone || { restart_netmuxd && find_iphone; } || skip "no iPhone${IPHONE_UDID:+ $IPHONE_UDID} on Wi-Fi or USB"
getent hosts www.googleapis.com >/dev/null || skip "no network"
log "conditions met: iPhone reachable over $IPHONE_VIA"
