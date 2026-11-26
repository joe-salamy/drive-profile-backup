#!/usr/bin/env bash
# OMEN iPhone job (drive-backup-iphone.service), started when iphone-gate.sh
# sees the phone on the network: back the phone up over Wi-Fi with
# libimobiledevice, then upload the backup folder as the "iphone" profile.
# Nothing is uploaded unless the phone backup succeeded and is encrypted, so
# a half-written or plaintext backup never replaces the Drive copy.
#
# Set IPHONE_UDID (systemctl --user edit drive-backup-iphone.service) when
# more than one device is paired; otherwise the first one on the network is
# backed up.

JOB=iphone
BACKUP_NAME="iPhone backup"
source "$(dirname "$0")/lib.sh"

PHONE_DIR="$HOME/Backups/iphone" # backup_root in config.iphone.yaml
PHONE_LOG="$STATE_DIR/idevicebackup2.log"
device=(-n)
[[ -n ${IPHONE_UDID:-} ]] && device+=(-u "$IPHONE_UDID")

today=$(date +%F)
if ! encrypted=$(ideviceinfo "${device[@]}" -q com.apple.mobile.backup -k WillEncrypt 2>&1); then
  log "could not reach the iPhone: $encrypted"
  exit 1
fi
if [[ $encrypted != true ]]; then
  log "iPhone backup encryption is off (WillEncrypt: ${encrypted:-unset}); nothing backed up or uploaded"
  if [[ $(cat "$STATE_DIR/encryption-nag" 2>/dev/null) != "$today" ]]; then
    echo "$today" >"$STATE_DIR/encryption-nag"
    printf '# iPhone backup encryption is off\n\n%s refused to back up the iPhone: an unencrypted backup would put messages and other data on Drive in plain text. Turn encryption on once, with the phone on the Wi-Fi or plugged into %s:\n\n```sh\nidevicebackup2 -i encryption on\n```\n\nSave the backup password: restoring needs it.\n' \
      "$HOST" "$HOST" | notify "drive-backup" "iPhone backup encryption is off"
  fi
  exit 1
fi

mkdir -p "$PHONE_DIR"
log "backing up the iPhone over Wi-Fi into $PHONE_DIR (live output: $PHONE_LOG)"
status=0
idevicebackup2 "${device[@]}" backup "$PHONE_DIR" >"$PHONE_LOG" 2>&1 || status=$?
if ((status)); then
  tail -n 20 "$PHONE_LOG"
  log "idevicebackup2 failed (exit $status); nothing uploaded, the next hourly check retries"
  exit "$status"
fi
log "iPhone backup complete"

read -r upload_day uploads 2>/dev/null <"$STATE_DIR/uploads" || true
[[ ${upload_day:-} == "$today" ]] || uploads=0
echo "$today $((uploads + 1))" >"$STATE_DIR/uploads"

# --prune only marks files the phone dropped; their Drive copies stay.
run_backup "$REPO/config.iphone.yaml" drive-backup-iphone.service --prune
