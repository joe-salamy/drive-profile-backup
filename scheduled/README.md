# Scheduled backups

systemd user timers that run `drive-backup` unattended and report to the
[joe-inbox](https://github.com/joe-salamy/joe-inbox) on OMEN. Each run first
checks every repo in `~/Code` for uncommitted or untracked files, commits on
no remote, and stashes, and sends one "Unpushed work" message if it finds
any. Messages are sent only when there is something to act on.

| Host          | Unit                   | When                                                  | Config               |
|---------------|------------------------|-------------------------------------------------------|----------------------|
| omen          | `drive-backup-nightly` | 03:00 Pacific (±10 min), catches up after downtime    | `config.omen.yaml`   |
| omen          | `drive-backup-iphone`  | hourly check; once a day, on Wi-Fi or plugged in USB  | `config.iphone.yaml` |
| inspiron-3535 | `drive-backup-evening` | after 18:00, once on AC for 30+ min (see below)       | `config.linux.yaml`  |

Uploads hold a host-wide lock (`drive-backup.lock`), so OMEN's two jobs never
upload at the same time; the later one waits.

## Install

Once per host, from the repo root:

```sh
scheduled/install.sh
```

It needs `credentials.json` in the repo root and `~/.drive-backup/token.json`
and `~/.drive-backup/secrets.key`, all copied from a machine that has them
(use the same `secrets.key` everywhere). It builds `.venv` if missing, links
the units into `~/.config/systemd/user`, and enables the timer.

## The 3535's evening run

Closing the lid shuts the laptop down, so the run waits until the laptop is
likely to stay on. The timer fires every 5 minutes all day, and
`laptop-gate.sh` (the unit's `ExecCondition`) lets a run start only when:

- it is 18:00 or later,
- the laptop has been on AC continuously for 30+ minutes (a gap of more than
  12 minutes between ticks, meaning it was off, resets the count),
- no backup has succeeded today,
- there were fewer than 2 attempts today, the last one over an hour ago,
- DNS works.

Being interrupted is safe: `drive-backup` treats SIGTERM like Ctrl+C,
checkpoints its manifest, and the next run resumes. If no backup has
succeeded in 3 days, each host sends one reminder a day until a backup
succeeds (the 3535 gate checks before any skip; OMEN checks at the start of
its nightly run).

The unit is capped at 2 CPU threads and runs at idle I/O priority, to keep
the laptop cool.

## Inbox delivery

On OMEN, messages go straight to `~/go/bin/joe-inbox send`. The 3535 sends
them over `ssh omen`, which needs a key without a passphrase or a running
agent. If OMEN can't be reached, the message is written to the 3535's own
`~/Inbox` with a note saying so.

What gets sent:

- **Unpushed work on HOST**: the repo check found something.
- **Backup finished with errors on HOST**: `drive-backup` exited 2 (some files,
  prunes, or the manifest snapshot failed). The message includes the last 60
  lines of output.
- **Backup failed on HOST**: any other non-zero exit.
- **iPhone backup finished with errors / failed on omen**: the same, for the
  phone's Drive upload. A failed `idevicebackup2` run is only logged (the phone
  leaving the Wi-Fi or being unplugged mid-backup is normal); the next hourly
  check retries.
- **iPhone backup encryption is off**: the job refuses to back up until it is
  on, once a day.
- **localfin snapshot failed on omen** / **autotrader snapshot failed on omen**.
- **No backup from HOST in 3+ days** / **No iPhone backup from omen in 3+ days**: each job watches its own last success, one reminder a day until a backup succeeds.

## OMEN specifics

`omen-nightly.sh` copies live WAL databases with SQLite's backup API into
`~/_snapshots/`, and `config.omen.yaml` excludes the live files:
`autotrader/data/executor.db` (written all day by the executor service) and
`localfin-ai/data/budget.db`. OMEN's localfin checkout is dev-only, so that
snapshot is usually empty; the live budget.db is on the 3535 and is backed up
there directly. `Documents/` and `Downloads/` are excluded because they mirror
the 3535's copies, and `models/` because model weights can be downloaded again.

## iPhone backup (OMEN)

A full device backup (messages, app data, Health, settings, keychain), not
just photos: `idevicebackup2` from
[libimobiledevice](https://libimobiledevice.org) writes the same format
Finder/iTunes do into `~/Backups/iphone`, and `config.iphone.yaml` uploads that
folder to `Computer Backups/iphone` with no exclusions and no size limit.
Skipping any file would make the copy unrestorable, so to shrink it, delete
things on the phone; each run's "Top 10 biggest files" in `last-run.log` shows
what grew. `config.omen.yaml` excludes `Backups/iphone*` (the backup and its
restores) so nothing is uploaded twice.

The timer fires hourly. `iphone-gate.sh` lets a run start when no iPhone backup
has succeeded today, fewer than 3 uploads were tried today, the phone is
reachable, and DNS works. Reachable means netmuxd lists it (Wi-Fi), or else
`idevice_id -l` does (USB); Wi-Fi wins when both do. So plugging the phone
into OMEN gets it backed up within the hour even without Wi-Fi.

Ubuntu's `usbmuxd` 1.1.1 cannot find phones on the network, so Wi-Fi goes
through [netmuxd](https://github.com/jkcoxson/netmuxd), run as the user
service `netmuxd.service` on `$XDG_RUNTIME_DIR/netmuxd.sock`; USB stays with
the system `usbmuxd`. A long-running netmuxd can miss a phone that comes back
under the same mDNS name, so the gate restarts it before looking.
`iphone-backup.sh` then:

1. checks that backup encryption is on (`WillEncrypt`), else stops;
2. runs `idevicebackup2 [-n] -u UDID backup ~/Backups/iphone` over the chosen
   transport (incremental after the first run);
3. only if that succeeded, runs `drive-backup --config config.iphone.yaml --prune`.
   `--prune` marks files the phone dropped as pruned and keeps their Drive
   copies; trash them by hand with `--prune-trash` when you want the space.

An interrupted upload leaves Drive holding a mix of two backups until the next
successful run finishes; restore from a run that ended with exit 0.

One-time setup on OMEN, with the phone plugged in:

```sh
sudo apt install libimobiledevice-utils usbmuxd
idevicepair pair                                 # tap "Trust" on the phone
idevicebackup2 -i encryption on                  # save this password: restore needs it
idevicebackup2 backup ~/Backups/iphone           # first full backup over USB (optional, faster)
```

For Wi-Fi, install netmuxd (pinned to a tested commit; `--locked` matters,
the build fails without it), turn on Wi-Fi connections on the phone while it
is still plugged in, then re-run `scheduled/install.sh`, which enables
`netmuxd.service`:

```sh
cargo install --locked --git https://github.com/jkcoxson/netmuxd --rev a59ccad790af0af3354ccf264aa96378f8395de8 netmuxd
uvx --from pymobiledevice3 pymobiledevice3 lockdown wifi-connections on
scheduled/install.sh
USBMUXD_SOCKET_ADDRESS=UNIX:$XDG_RUNTIME_DIR/netmuxd.sock idevice_id -n   # unplugged, on the home Wi-Fi: lists the phone
```

With more than one paired device, set its UDID:
`systemctl --user edit drive-backup-iphone.service` and add
`[Service]` / `Environment=IPHONE_UDID=<udid>`.

iOS asks for the phone's passcode at the start of every backup, over USB and
Wi-Fi alike (seen on iOS 27.2.1, 2026-12-11: "Waiting for passcode to be
entered on the device" in `idevicebackup2.log`). The run waits until it is
entered on the phone, so a daily backup needs one tap-and-passcode from you.

Restore (new or wiped phone, plugged in, during or after setup). The Drive copy
is a standard encrypted Finder/iTunes backup, so a Mac or Windows PC can also
restore it: copy the restored `<UDID>` folder into Finder's/Apple Devices'
`MobileSync/Backup` folder. Either way restore needs the backup password and a
phone on the same or a newer iOS.

```sh
drive-backup --config config.iphone.yaml --restore --output ~/Backups/iphone-restore
idevicebackup2 -i restore --system --settings ~/Backups/iphone-restore   # add -s OLD_UDID for a different phone
```

## Operating

```sh
systemctl --user list-timers 'drive-backup-*'
systemctl --user start drive-backup-nightly.service   # OMEN: run now
scheduled/iphone-backup.sh                            # OMEN: back up the phone now, skipping the gate
scheduled/laptop-evening.sh                           # 3535: run now, skipping the gate
journalctl --user -u drive-backup-evening -n 50        # gate decisions and run output
tail -f ~/.local/state/drive-backup-scheduled/last-run.log
```

State lives in `~/.local/state/drive-backup-scheduled/`: `last-success`,
`attempts`, `ac-streak`, `stale-nag`, `installed`, and `last-run.log`. The
iPhone job keeps its own in `iphone/`: `last-success`, `uploads`, `stale-nag`,
`encryption-nag`, `installed`, `idevicebackup2.log`, and `last-run.log`.
