#!/usr/bin/env python3
# Managed by ansible (proxmox_guest_startup).
"""Start the onboot guests that pve-guests could not start because their storage came up late (ADR 0017, D9).

Usage: homelab-guest-autostart <storage> <limit_s>. homelab-guest-autostart.service runs it once per boot, after
pve-guests.service. Exit 0: nothing to start, or every guest started. 1: a read or a start failed. 2: the storage
was not active within the limit.
"""
import subprocess
import sys
import time

POLL_S = 15
READ_TIMEOUT_S = 30
START_TIMEOUT_S = 600  # longer than any qm start, so a start in progress is never killed


def say(message):
    print(message, flush=True)  # stdout is a pipe under systemd: an unflushed line reaches the journal late


def run(argv, timeout=READ_TIMEOUT_S):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as error:
        return subprocess.CompletedProcess(argv, 124, '', f'{type(error).__name__}: {error}')


def last_line(text):
    return (text.strip().splitlines() or ['no error text'])[-1]


def startable(vmid):
    """True for a stopped guest with onboot set that is neither locked nor a template. None when a read failed."""
    status, config = run(['qm', 'status', str(vmid)]), run(['qm', 'config', str(vmid)])
    if status.returncode or config.returncode:
        return None
    lines = config.stdout.splitlines()
    return (status.stdout.strip() == 'status: stopped' and 'onboot: 1' in lines and 'template: 1' not in lines
            and not any(line.startswith('lock:') for line in lines))


def storage_active(storage):
    rows = (line.split() for line in run(['pvesm', 'status', '--storage', storage]).stdout.splitlines())
    # The whole third column: "inactive" contains "active".
    return any(len(row) > 2 and row[0] == storage and row[2] == 'active' for row in rows)


def main(argv):
    storage, limit_s = argv[0], int(argv[1])
    listing = run(['qm', 'list'])
    if listing.returncode:
        say(f'autostart: qm list failed: {last_line(listing.stderr)}')
        return 1
    rows = (line.split() for line in listing.stdout.splitlines())
    stopped = sorted(int(row[0]) for row in rows if len(row) > 2 and row[0].isdigit() and row[2] == 'stopped')
    states = {vmid: startable(vmid) for vmid in stopped}
    unread = [vmid for vmid in stopped if states[vmid] is None]
    for vmid in unread:
        say(f'autostart: could not read guest {vmid}')
    guests = [vmid for vmid in stopped if states[vmid]]
    if not guests:
        if not unread:
            say('autostart: nothing to start')  # every normal boot ends here, without a look at the storage
        return 1 if unread else 0
    names = ' '.join(map(str, guests))
    say(f'autostart: waiting for storage {storage}, guests {names}')
    deadline = time.monotonic() + limit_s
    while not storage_active(storage):
        if time.monotonic() >= deadline:
            say(f'autostart: gave up after {limit_s} s, storage {storage} not active, guests {names}')
            return 2
        time.sleep(POLL_S)
    failed = bool(unread)
    for vmid in guests:
        state = startable(vmid)  # read again: the wait can take half an hour
        if state is None:
            say(f'autostart: could not read guest {vmid}')
            failed = True
        elif not state:
            say(f'autostart: skipped {vmid}, it is no longer stopped and unlocked')
        else:
            start = run(['qm', 'start', str(vmid)], timeout=START_TIMEOUT_S)
            if start.returncode:
                say(f'autostart: start {vmid} failed: {last_line(start.stderr)}')
                failed = True
            else:
                say(f'autostart: started {vmid}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
