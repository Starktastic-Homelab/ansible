"""storage-backup: restic backups of the ledgered LVs, one classic snapshot at a time (retained-backup design 4.2).

The LIO lock is held only around the snapshot's lvcreate and lvremove, never across mount, read or upload (4.3)."""
import argparse
import signal
import subprocess
import time
from pathlib import Path

from . import config, host, lvm, metrics

RUN_LOCK = '/run/lock/storage-backup'  # two runs never overlap: a second one exits 1 at once
MOUNT_ROOT = Path('/srv/bk')
MOUNTS = Path('/proc/self/mounts')
ETC = '/etc/storage-backup'
PROM = 'storage-backup'
SUCCESS = 'storage_backup_last_success_timestamp'
ERRORS = (subprocess.SubprocessError, OSError)  # OSError covers the LIO lock's TimeoutError

# SIGTERM (systemd stop or TimeoutStartSec; KillMode=process signals only us) stops the run after the current volume's
# umount and snapshot remove. Only restic is interrupted: an LVM child killed mid-call can leave an LV suspended (F11).
_stop = False
_in_restic = False


class Terminated(Exception):
    pass


def _on_sigterm(signum, frame):
    global _stop
    _stop = True
    if _in_restic:
        raise Terminated('SIGTERM')  # subprocess.run kills restic before this reaches one()


def volumes(vgs):
    """(vg, id) of every LV ledgered created and present, pending-delete ones included; retained first."""
    return [(n, i) for n in lvm.VG_NAMES if n in vgs for i in sorted(vgs[n].ledger.created_ids() & set(vgs[n].lvs))]


def _mounts():
    root = f'{MOUNT_ROOT}/'
    return [f.split()[1] for f in Path(MOUNTS).read_text().splitlines() if f.split()[1].startswith(root)]


def cleanup(vgs):
    """Unmount anything under the mount root, then remove every <id>_bk LV: what a crash, reboot or rebuild left."""
    errors = []
    for m in sorted(_mounts(), reverse=True):  # deepest first
        try:
            host.run(['umount', m])
        except ERRORS as e:
            errors.append(f'umount {m}: {e}')
    for vg, state in vgs.items():
        for id in sorted(state.backups):
            try:
                with host.LIO_LOCK:
                    lvm.remove_snapshot(vg, id)
            except ERRORS as e:
                errors.append(f'{vg}/{id}: remove stale snapshot: {e}')
    return errors


def one(vg, id, vg_state):
    """Snapshot, mount ro, restic backup, unmount, remove. The error, or None."""
    global _in_restic
    origin = vg_state.lvs[id].size_bytes
    mnt = Path(MOUNT_ROOT) / vg / id
    try:
        with host.LIO_LOCK:
            # D44: the largest origin fits in the reserve; with less free space, take all of it.
            lvm.snapshot(vg, id, origin if vg_state.free_bytes >= origin else None)
    except ERRORS as e:
        return f'{vg}/{id}: snapshot: {e}'
    error, mounted = None, False
    try:
        mnt.mkdir(parents=True, exist_ok=True)
        host.run(['mount', '-o', 'ro', f'/dev/{vg}/{id}{lvm.BACKUP_SUFFIX}', str(mnt)])
        mounted = True
        if _stop:
            raise Terminated('SIGTERM')
        # Any non-zero exit fails the volume, 3 (some files unreadable, e.g. a COW-full snapshot) included.
        _in_restic = True
        try:
            r = host.run(['restic', '--repository-file', f'{ETC}/repository', '--password-file', f'{ETC}/restic.pass',
                          '--cacert', f'{ETC}/rest.crt', '--no-cache', 'backup', str(mnt), '--host', 'storage-01',
                          '--tag', vg])
        finally:
            _in_restic = False
        host.log(r.stdout.strip()[-500:])
    except (*ERRORS, Terminated) as e:
        error = f'{vg}/{id}: {e}'
    try:
        if mounted:
            host.run(['umount', str(mnt)])
        with host.LIO_LOCK:
            lvm.remove_snapshot(vg, id)
    except ERRORS as e:  # a failed umount keeps the snapshot; the next run's cleanup retries both
        error = error or f'{vg}/{id}: cleanup: {e}'
    return error


def run():
    errors = cleanup(lvm.vgs())
    vgs = lvm.vgs()  # again: the free space without the removed snapshots
    errors += [f'VG {n} unreadable' for n, v in vgs.items() if not v.present]
    previous = metrics.read_labelled(PROM, SUCCESS)
    samples = []
    for vg, id in volumes(vgs):
        if _stop:
            errors.append('stopped by SIGTERM')
            break
        error = one(vg, id, vgs[vg])
        if error:
            errors.append(error)
        # Only this run's ids: a removed id's series ends instead of alerting forever.
        ts = int(time.time()) if error is None else previous.get((vg, id))
        if ts is not None:
            samples.append((SUCCESS, {'vg': vg, 'id': id}, ts))
    for e in errors:
        host.log(f'error: {e}')
    samples += [('storage_backup_last_run_success', {}, int(not errors)),
                ('storage_backup_last_run_timestamp', {}, int(time.time()))]
    metrics.write(PROM, samples)
    return 1 if errors else 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='storage-backup')
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('run').add_argument('--config', default=str(config.PATH))  # read at call time: tests patch it
    args = p.parse_args(argv)
    global _stop
    _stop = False
    previous = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        with host.Flock(RUN_LOCK, timeout=0):
            host.CONFIG = config.load(args.config)
            return run()
    except (config.ConfigError, OSError) as e:
        host.log(f'error: {e}')
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)
