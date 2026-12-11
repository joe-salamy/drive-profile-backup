#!/usr/bin/env bash
# Shared helpers for the scheduled backup jobs. Sourced, not executed.

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Callers may set before sourcing: JOB (own state subdirectory, e.g. "iphone")
# and BACKUP_NAME (used in inbox titles; default "Backup").
STATE_ROOT="${XDG_STATE_HOME:-$HOME/.local/state}/drive-backup-scheduled"
STATE_DIR="$STATE_ROOT${JOB:+/$JOB}"
BACKUP_NAME="${BACKUP_NAME:-Backup}"
HOST="$(hostname)"
INBOX_HOST="omen" # the one inbox; other hosts deliver over ssh
JOE_INBOX="go/bin/joe-inbox" # relative to $HOME, locally and over ssh
mkdir -p "$STATE_DIR"

log() { printf '%s %s\n' "$(date '+%F %T')" "$*"; }

# notify FROM TITLE < body.md — deliver a message to the OMEN inbox, falling
# back to this host's ~/Inbox when OMEN can't be reached.
notify() {
  local from=$1 title=${2//[\'\\]/} body
  body=$(cat)
  if [[ $HOST == "$INBOX_HOST" ]]; then
    printf '%s\n' "$body" | "$HOME/$JOE_INBOX" send -from "$from" -title "$title" && return
  elif printf '%s\n' "$body" | ssh -o BatchMode=yes -o ConnectTimeout=10 "$INBOX_HOST" \
    "~/$JOE_INBOX send -from '$from' -title '$title'"; then
    return
  fi
  log "inbox delivery to $INBOX_HOST failed; writing to local ~/Inbox"
  deliver_local "$from" "$title" "$body"
}

# The by-hand delivery from joe-inbox's README: write aside, then mv in.
deliver_local() {
  local from=$1 title=$2 body=$3 dir="${INBOX_DIR:-$HOME/Inbox}" tmp
  mkdir -p "$dir/.tmp"
  tmp=$(mktemp "$dir/.tmp/XXXXXX")
  {
    printf -- '---\nfrom: %s\ntitle: %s\ndate: %s\n---\n\n' "$from" "$title" "$(date -Iseconds)"
    printf '%s\n\n_(%s could not reach the inbox on %s.)_\n' "$body" "$HOST" "$INBOX_HOST"
  } >"$tmp"
  mv "$tmp" "$dir/$(date +%Y-%m-%dT%H%M%S)-$from.md"
}

STALE_AFTER=$((3 * 24 * 3600))

# stale_check HOW_TO_RUN — send one inbox reminder a day when no backup has
# succeeded in 3+ days. HOW_TO_RUN is per-host markdown telling how to run
# the backup by hand. Call before any skip so it fires even when the backup
# never starts; run_backup records success, which silences it.
stale_check() {
  local how_to_run=$1 now today last_success
  now=$(date +%s)
  today=$(date +%F)
  last_success=$(cat "$STATE_DIR/last-success" 2>/dev/null || cat "$STATE_DIR/installed" 2>/dev/null || echo "$now")
  if ((now - last_success > STALE_AFTER)) && [[ $(cat "$STATE_DIR/stale-nag" 2>/dev/null) != "$today" ]]; then
    echo "$today" >"$STATE_DIR/stale-nag"
    printf '# No %s from %s in %s days\n\n%s\n\nLast success: %s.\n' \
      "${BACKUP_NAME,}" "$HOST" "$(((now - last_success) / 86400))" "$how_to_run" "$(date -d "@$last_success" '+%F %R')" |
      notify "drive-backup" "No ${BACKUP_NAME,} from $HOST in 3+ days"
  fi
}

# Ubuntu's usbmuxd 1.1.1 cannot see phones on the network, so Wi-Fi goes
# through netmuxd (netmuxd.service) on its own socket; USB stays on usbmuxd.
NETMUXD_SOCKET="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/netmuxd.sock"

# restart_netmuxd — make netmuxd browse mDNS afresh (a long-running one can
# miss a phone that comes back under the same service name), then give it up
# to 10 s to see a device. Does nothing when netmuxd.service is not running.
restart_netmuxd() {
  systemctl --user try-restart netmuxd.service 2>/dev/null || return 0
  local i
  for i in {1..10}; do
    sleep 1
    [[ -S $NETMUXD_SOCKET ]] && [[ -n $(USBMUXD_SOCKET_ADDRESS="UNIX:$NETMUXD_SOCKET" idevice_id -n 2>/dev/null) ]] && return 0
  done
  return 0
}

# find_iphone — pick the iPhone to back up, Wi-Fi (netmuxd) first, then USB.
# Sets IPHONE_ENV (environment pointing libimobiledevice at the right muxer;
# run idevice* tools as `env "${IPHONE_ENV[@]}" tool`), IPHONE_ARGS (flags
# naming that device and transport) and IPHONE_VIA ("Wi-Fi" or "USB");
# returns 1 when it is reachable neither way. IPHONE_UDID picks the device
# when several are paired; otherwise the first one listed, pinned by UDID so
# every later idevice* call hits the same one.
find_iphone() {
  local udid net= usb
  [[ -S $NETMUXD_SOCKET ]] && net=$(USBMUXD_SOCKET_ADDRESS="UNIX:$NETMUXD_SOCKET" idevice_id -n 2>/dev/null)
  usb=$(idevice_id -l 2>/dev/null)
  if [[ -n ${IPHONE_UDID:-} ]]; then
    udid=$IPHONE_UDID
    grep -qxF "$udid" <<<"$net" && net=$udid || net=
    grep -qxF "$udid" <<<"$usb" && usb=$udid || usb=
  fi
  if [[ -n $net ]]; then
    IPHONE_ENV=("USBMUXD_SOCKET_ADDRESS=UNIX:$NETMUXD_SOCKET")
    IPHONE_ARGS=(-n -u "${net%%$'\n'*}")
    IPHONE_VIA=Wi-Fi
  elif [[ -n $usb ]]; then
    IPHONE_ENV=()
    IPHONE_ARGS=(-u "${usb%%$'\n'*}")
    IPHONE_VIA=USB
  else
    return 1
  fi
}

# repo_report [ROOT] — markdown list of repos with work not on any remote.
# Uses local remote-tracking refs only (no fetch), so it never needs network.
repo_report() {
  local root=${1:-$HOME/Code} dir name changes stashes branch count
  for dir in "$root"/*/; do
    [[ -e $dir/.git ]] || continue
    name=$(basename "$dir")
    local issues=()
    changes=$(git -C "$dir" status --porcelain 2>/dev/null | wc -l)
    ((changes)) && issues+=("$changes uncommitted/untracked files")
    if [[ -z $(git -C "$dir" remote) ]]; then
      issues+=("no remote")
    else
      while read -r branch; do
        count=$(git -C "$dir" rev-list --count "refs/heads/$branch" --not --remotes 2>/dev/null)
        ((count)) && issues+=("\`$branch\` has $count unpushed commit(s)")
      done < <(git -C "$dir" for-each-ref --format='%(refname:short)' refs/heads)
    fi
    stashes=$(git -C "$dir" stash list 2>/dev/null | wc -l)
    ((stashes)) && issues+=("$stashes stashes")
    if ((${#issues[@]})); then
      local joined
      joined=$(printf '%s; ' "${issues[@]}")
      printf -- '- **%s**: %s\n' "$name" "${joined%; }"
    fi
  done
}

# repo_check — send the report to the inbox, only when something is unpushed.
repo_check() {
  local report
  report=$(repo_report)
  if [[ -z $report ]]; then
    log "repo check: everything is pushed"
    return
  fi
  log "repo check: unpushed work found"
  printf '%s\n' "$report"
  {
    printf '# Unpushed work on %s\n\n' "$HOST"
    printf '%s\n\n' "$report"
    printf 'Commit and push, or stash/drop what you do not need. Checked %s.\n' "$(date '+%F %R')"
  } | notify "repo-check" "Unpushed work on $HOST"
}

# run_backup CONFIG UNIT [DRIVE_BACKUP_ARGS...] — run drive-backup, record
# success, report failures. Runs hold a host-wide lock so two jobs never
# upload at once (they share token.json and the uplink).
# Output goes to a file, not a pipe: on shutdown SIGTERM hits every process in
# the unit, and a dead pipe reader would kill drive-backup mid-checkpoint.
run_backup() {
  local config=$1 unit=$2 out="$STATE_DIR/last-run.log" status=0
  shift 2
  trap 'log "SIGTERM received; waiting for drive-backup to checkpoint"' TERM
  log "running drive-backup --config $config $* (live output: $out)"
  COLUMNS=120 flock "$STATE_ROOT/drive-backup.lock" \
    "$REPO/.venv/bin/drive-backup" --config "$config" "$@" >"$out" 2>&1 || status=$?
  trap - TERM
  cat "$out"
  case $status in
    0)
      date +%s >"$STATE_DIR/last-success"
      log "backup succeeded"
      ;;
    130 | 143)
      log "backup interrupted (exit $status); the next run resumes"
      return 0
      ;;
    *)
      local title="$BACKUP_NAME failed on $HOST"
      ((status == 2)) && title="$BACKUP_NAME finished with errors on $HOST"
      {
        printf '# %s\n\n' "$title"
        printf 'drive-backup exited %s at %s.\n\n' "$status" "$(date '+%F %R')"
        printf 'Last lines of the run:\n\n```text\n%s\n```\n\n' "$(tail -n 60 "$out")"
        printf 'Full output: `%s`, or `journalctl --user -u %s` on %s.\n' "$out" "$unit" "$HOST"
      } | notify "drive-backup" "$title"
      ;;
  esac
  return "$status"
}
