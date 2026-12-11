#!/usr/bin/env bash
# Install this host's backup timers: builds .venv if missing, links the units
# into ~/.config/systemd/user, and enables the timers. Safe to re-run.

set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/drive-backup-scheduled"

case "$(hostname)" in
  omen) units=(drive-backup-nightly drive-backup-iphone) ;;
  inspiron-3535) units=(drive-backup-evening) ;;
  *) echo "no scheduled backup defined for host $(hostname)" >&2; exit 1 ;;
esac
iphone=
[[ " ${units[*]} " == *" drive-backup-iphone "* ]] && iphone=1
if [[ -n $iphone ]] && ! command -v idevicebackup2 >/dev/null; then
  echo "warning: idevicebackup2 not found; the iPhone backup skips until libimobiledevice is installed (scheduled/README.md)" >&2
fi
# Wi-Fi for the iPhone job; without it the job runs over USB only.
netmuxd=
if [[ -n $iphone ]]; then
  if [[ -x $HOME/.cargo/bin/netmuxd ]]; then
    netmuxd=1
  else
    echo "warning: ~/.cargo/bin/netmuxd not found; the iPhone backup runs over USB only until it is installed (scheduled/README.md)" >&2
  fi
fi

for f in credentials.json; do
  [[ -f $REPO/$f ]] || { echo "missing $REPO/$f (copy it from another machine)" >&2; exit 1; }
done
for f in token.json secrets.key; do
  [[ -f $HOME/.drive-backup/$f ]] || { echo "missing ~/.drive-backup/$f (copy it from another machine)" >&2; exit 1; }
done

if [[ ! -x $REPO/.venv/bin/drive-backup ]]; then
  if command -v uv >/dev/null; then
    uv venv --quiet "$REPO/.venv"
    uv pip install --quiet --python "$REPO/.venv/bin/python" -e "$REPO"
  else
    python3 -m venv "$REPO/.venv"
    "$REPO/.venv/bin/pip" install --quiet -e "$REPO"
  fi
fi

mkdir -p "$STATE_DIR"
[[ -f $STATE_DIR/installed ]] || date +%s >"$STATE_DIR/installed"
if [[ -n $iphone ]]; then
  mkdir -p "$STATE_DIR/iphone"
  [[ -f $STATE_DIR/iphone/installed ]] || date +%s >"$STATE_DIR/iphone/installed"
fi

for unit in "${units[@]}"; do
  systemctl --user link "$REPO/scheduled/systemd/$unit.service" "$REPO/scheduled/systemd/$unit.timer"
done
[[ -n $netmuxd ]] && systemctl --user link "$REPO/scheduled/systemd/netmuxd.service"
systemctl --user daemon-reload
for unit in "${units[@]}"; do
  systemctl --user enable --now "$unit.timer"
done
[[ -n $netmuxd ]] && systemctl --user enable --now netmuxd.service
systemctl --user list-timers "${units[@]/%/.timer}" --no-pager
