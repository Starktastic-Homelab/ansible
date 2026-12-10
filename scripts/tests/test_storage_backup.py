"""Offline checks for storage-backup: LVM, host.run and the LIO lock faked, every step recorded in order."""
import contextlib
import fcntl
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_storage_reconcile import GI, config  # noqa: E402
from homelab_storage import backup, host, lvm, metrics  # noqa: E402
from homelab_storage.ledger import Ledger  # noqa: E402
from homelab_storage.lvm import Vg  # noqa: E402
from homelab_storage.plan import LvState  # noqa: E402

NOW = 1_800_000_000
PROM = 'storage-backup.prom'


def vgstate(created=(), creating=(), lvs=(), free=50 * GI, backups=None, size=GI, pending=()):
    tags = [f'ledger:{i}:created' for i in created] + [f'ledger:{i}:creating' for i in creating]
    return Vg(ledger=Ledger.from_tags(tags), present=True, free_bytes=free, backups=dict(backups or {}),
              lvs={i: LvState(size, ('pending-delete:1',) if i in pending else ()) for i in lvs})


class Lock:
    def __init__(self, fake):
        self.fake, self.held = fake, False

    def __enter__(self):
        assert not self.held
        self.held = True
        self.fake.events.append('lock')

    def __exit__(self, *exc):
        self.held = False
        self.fake.events.append('unlock')


class Fake:
    """vgs: what each lvm.vgs() call returns (the last one repeats); fail: argv[0] -> rc, or (argv[0], path) -> rc."""

    def __init__(self, test, vgs, fail=None, mounts=''):
        self.events, self.held_at, self.fail = [], [], fail or {}
        self.reads = list(vgs) if isinstance(vgs, list) else [vgs]
        self.lock = Lock(self)
        self.tmp = Path(tempfile.mkdtemp())
        test.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / 'textfile').mkdir()
        (self.tmp / 'mounts').write_text(mounts)
        for target, name, value in [
                (host, 'run', self.run), (host, 'LIO_LOCK', self.lock), (host, 'log', lambda m: None),
                (lvm, 'vgs', self.vgs), (lvm, 'snapshot', self.snapshot), (lvm, 'remove_snapshot', self.remove),
                (metrics, 'TEXTFILE_DIR', self.tmp / 'textfile'), (backup.time, 'time', lambda: NOW),
                (backup, 'RUN_LOCK', str(self.tmp / 'storage-backup.lock')), (backup, 'MOUNTS', self.tmp / 'mounts'),
                (backup, 'MOUNT_ROOT', self.tmp / 'bk')]:
            p = mock.patch.object(target, name, value)
            p.start()
            test.addCleanup(p.stop)

    def note(self, *call):
        self.events.append(call)
        self.held_at.append((call, self.lock.held))

    def vgs(self, names=lvm.VG_NAMES):
        self.note('vgs')
        return self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]

    def snapshot(self, vg, id, size):
        self.note('snapshot', vg, id, size)

    def remove(self, vg, id):
        self.note('remove_snapshot', vg, id)

    def run(self, argv, check=True, **kw):
        self.note(*argv)
        path = argv[-1] if argv[0] in ('mount', 'umount') else argv[argv.index('backup') + 1] if argv[0] == 'restic' else ''
        rc = self.fail.get((argv[0], path), self.fail.get(argv[0], 0))
        if check and rc:
            raise subprocess.CalledProcessError(rc, argv, '', 'fake failure')
        return subprocess.CompletedProcess(argv, rc, '', '')

    def names(self):
        return [e if isinstance(e, str) else e[0] for e in self.events]

    def find(self, name):
        return [e for e in self.events if not isinstance(e, str) and e[0] == name]

    def bk(self, vg, id):
        return str(self.tmp / 'bk' / vg / id)

    def prom(self):
        return (self.tmp / 'textfile' / PROM).read_text()


class BackupTest(unittest.TestCase):
    def cli(self, fake):
        cfg = fake.tmp / 'config.json'
        cfg.write_text(json.dumps(config()))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return backup.main(['run', '--config', str(cfg)])

    def test_volumes_order_and_scope(self):
        vgs = {'regen': vgstate(created=['z', 'b'], lvs=['z', 'b']),
               'retained': vgstate(created=['c', 'a', 'gone'], creating=['n'], lvs=['c', 'a', 'n'], pending=['c'])}
        self.assertEqual(backup.volumes(vgs), [('retained', 'a'), ('retained', 'c'), ('regen', 'b'), ('regen', 'z')])

    def test_volumes_skip_unreadable_vg(self):
        absent = Vg(ledger=Ledger.from_tags(()), lvs={}, present=False)
        self.assertEqual(backup.volumes({'retained': absent, 'regen': vgstate(created=['b'], lvs=['b'])}),
                         [('regen', 'b')])

    def test_cleanup_unmounts_then_removes(self):
        f = Fake(self, {})
        (f.tmp / 'mounts').write_text(f'/dev/sda1 / ext4 rw 0 0\n/dev/mapper/retained-a_bk {f.bk("retained", "a")} ext4 ro 0 0\n')
        errors = backup.cleanup({'retained': vgstate(created=['a'], lvs=['a'], backups={'a': GI}), 'regen': vgstate()})
        self.assertEqual(errors, [])
        self.assertEqual(f.names(), ['umount', 'lock', 'remove_snapshot', 'unlock'])
        self.assertEqual(f.events[0], ('umount', f.bk('retained', 'a')))
        self.assertEqual(f.events[2], ('remove_snapshot', 'retained', 'a'))
        self.assertIn((('remove_snapshot', 'retained', 'a'), True), f.held_at)

    def test_one_locks_only_lvm(self):
        f = Fake(self, {})
        self.assertIsNone(backup.one('retained', 'a', vgstate(created=['a'], lvs=['a'])))
        self.assertEqual(f.names(), ['lock', 'snapshot', 'unlock', 'mount', 'restic', 'umount', 'lock',
                                     'remove_snapshot', 'unlock'])
        for call, held in f.held_at:
            self.assertIs(held, call[0] in ('snapshot', 'remove_snapshot'), call)

    def test_one_full_size_when_free(self):
        f = Fake(self, {})
        backup.one('retained', 'a', vgstate(created=['a'], lvs=['a'], size=4 * GI, free=4 * GI))
        backup.one('retained', 'a', vgstate(created=['a'], lvs=['a'], size=4 * GI, free=3 * GI))
        self.assertEqual(f.find('snapshot'), [('snapshot', 'retained', 'a', 4 * GI), ('snapshot', 'retained', 'a', None)])

    def test_one_restic_argv(self):
        f = Fake(self, {})
        backup.one('regen', 'b', vgstate(created=['b'], lvs=['b']))
        self.assertEqual(f.find('mount'), [('mount', '-o', 'ro', '/dev/regen/b_bk', f.bk('regen', 'b'))])
        self.assertEqual(f.find('restic'), [(
            'restic', '--repository-file', '/etc/storage-backup/repository', '--password-file',
            '/etc/storage-backup/restic.pass', '--cacert', '/etc/storage-backup/rest.crt', '--no-cache', 'backup',
            f.bk('regen', 'b'), '--host', 'storage-01', '--tag', 'regen')])
        self.assertTrue(Path(f.bk('regen', 'b')).is_dir())

    def write_previous(self, f):
        metrics.write('storage-backup', [
            ('storage_backup_last_success_timestamp', {'vg': 'retained', 'id': 'a'}, 100),
            ('storage_backup_last_success_timestamp', {'vg': 'retained', 'id': 'expired'}, 50),
            ('storage_backup_last_run_success', {}, 1)])

    def two_volumes(self, fail):
        f = Fake(self, {'retained': vgstate(created=['a', 'b'], lvs=['a', 'b']), 'regen': vgstate()}, fail=fail)
        self.write_previous(f)
        return f

    def assertFailedA(self, f, rc):
        self.assertEqual(rc, 1)
        prom = f.prom()
        self.assertIn('storage_backup_last_success_timestamp{vg="retained",id="a"} 100\n', prom)
        self.assertIn(f'storage_backup_last_success_timestamp{{vg="retained",id="b"}} {NOW}\n', prom)
        self.assertNotIn('expired', prom)
        self.assertIn('storage_backup_last_run_success 0\n', prom)
        self.assertIn(f'storage_backup_last_run_timestamp {NOW}\n', prom)
        self.assertEqual(f.find('restic')[-1][9], f.bk('retained', 'b'))  # the next id still ran

    def test_restic_exit3_is_failure(self):
        f = self.two_volumes({})
        f.fail = {('restic', f.bk('retained', 'a')): 3}
        self.assertFailedA(f, self.cli(f))

    def test_one_failure_continues(self):
        f = self.two_volumes({})
        f.fail = {('mount', f.bk('retained', 'a')): 32}
        self.assertFailedA(f, self.cli(f))
        self.assertEqual(len(f.find('remove_snapshot')), 2)  # a's snapshot is still removed

    def test_success_run(self):
        f = Fake(self, {'retained': vgstate(created=['a'], lvs=['a']), 'regen': vgstate(created=['b'], lvs=['b'])})
        self.assertEqual(self.cli(f), 0)
        self.assertEqual(f.prom(), f'storage_backup_last_success_timestamp{{vg="retained",id="a"}} {NOW}\n'
                                   f'storage_backup_last_success_timestamp{{vg="regen",id="b"}} {NOW}\n'
                                   f'storage_backup_last_run_success 1\nstorage_backup_last_run_timestamp {NOW}\n')

    def test_run_cleans_up_then_rereads(self):
        stale = {'retained': vgstate(created=['a'], lvs=['a'], backups={'a': GI}, free=0), 'regen': vgstate()}
        clean = {'retained': vgstate(created=['a'], lvs=['a'], free=GI), 'regen': vgstate()}
        f = Fake(self, [stale, clean])
        self.assertEqual(self.cli(f), 0)
        names = f.names()
        self.assertEqual(names[:5], ['vgs', 'lock', 'remove_snapshot', 'unlock', 'vgs'])
        self.assertEqual(f.find('snapshot'), [('snapshot', 'retained', 'a', GI)])  # free space read after cleanup

    def test_unreadable_vg_fails_run(self):
        absent = Vg(ledger=Ledger.from_tags(()), lvs={}, present=False)
        f = Fake(self, {'retained': absent, 'regen': vgstate(created=['b'], lvs=['b'])})
        self.assertEqual(self.cli(f), 1)
        self.assertIn('storage_backup_last_run_success 0\n', f.prom())
        self.assertEqual(len(f.find('restic')), 1)

    def test_second_run_refused(self):
        f = Fake(self, {'retained': vgstate(created=['a'], lvs=['a']), 'regen': vgstate()})
        fd = os.open(backup.RUN_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(self.cli(f), 1)
        self.assertEqual(f.events, [])
        self.assertFalse((f.tmp / 'textfile' / PROM).exists())

    def test_unmount_and_remove_even_on_restic_error(self):
        f = Fake(self, {}, fail={'restic': 1})
        err = backup.one('retained', 'a', vgstate(created=['a'], lvs=['a']))
        self.assertIn('retained/a', err)
        self.assertEqual(f.names()[-4:], ['umount', 'lock', 'remove_snapshot', 'unlock'])

    def test_failed_umount_keeps_snapshot(self):
        f = Fake(self, {}, fail={'umount': 32})
        self.assertIsNotNone(backup.one('retained', 'a', vgstate(created=['a'], lvs=['a'])))
        self.assertEqual(f.find('remove_snapshot'), [])  # the next run's cleanup retries both

    def test_failed_snapshot_skips_mount(self):
        f = Fake(self, {})
        with mock.patch.object(lvm, 'snapshot', side_effect=subprocess.CalledProcessError(5, ['lvcreate'])):
            self.assertIsNotNone(backup.one('retained', 'a', vgstate(created=['a'], lvs=['a'])))
        self.assertEqual(f.names(), ['lock', 'unlock'])

    def test_lio_lock_timeout_is_a_volume_failure(self):
        f = Fake(self, {})
        busy = mock.MagicMock()
        busy.__enter__.side_effect = TimeoutError('/run/lock/storage-lio: held')
        with mock.patch.object(host, 'LIO_LOCK', busy):
            self.assertIsNotNone(backup.one('retained', 'a', vgstate(created=['a'], lvs=['a'])))
        self.assertEqual(f.events, [])

    def test_sigterm_stops_restic_and_cleans_up(self):
        # A real child stands in for restic; SIGTERM arrives while it runs (systemd stop, KillMode=process).
        f = Fake(self, {'retained': vgstate(created=['a', 'b'], lvs=['a', 'b']), 'regen': vgstate()})
        fake_run, real_run = f.run, subprocess.run

        def run(argv, check=True, **kw):
            r = fake_run(argv, check, **kw)
            if argv[0] == 'restic':
                threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM)).start()
                real_run(['sleep', '30'], check=True)  # killed by subprocess.run when the handler raises
            return r
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        start = time.monotonic()
        with mock.patch.object(host, 'run', run):
            self.assertEqual(self.cli(f), 1)
        self.assertLess(time.monotonic() - start, 10)  # the child did not run its 30 s
        self.assertEqual(f.names()[-4:], ['umount', 'lock', 'remove_snapshot', 'unlock'])
        self.assertEqual(len(f.find('restic')), 1)  # b never started
        self.assertIn('storage_backup_last_run_success 0\n', f.prom())
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)  # main restores the old handler

    def test_sigterm_outside_restic_never_interrupts_lvm(self):
        f = Fake(self, {'retained': vgstate(created=['a', 'b'], lvs=['a', 'b']), 'regen': vgstate()})
        snapshot = f.snapshot

        def term_during_snapshot(vg, id, size):
            os.kill(os.getpid(), signal.SIGTERM)  # handled at once in the main thread: must only set the flag
            snapshot(vg, id, size)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        with mock.patch.object(lvm, 'snapshot', term_during_snapshot):
            self.assertEqual(self.cli(f), 1)
        self.assertEqual(len(f.find('snapshot')), 1)
        self.assertEqual(f.names()[-4:], ['umount', 'lock', 'remove_snapshot', 'unlock'])


class ReadLabelledTest(unittest.TestCase):
    def test_read_labelled(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        with mock.patch.object(metrics, 'TEXTFILE_DIR', tmp):
            self.assertEqual(metrics.read_labelled('x', 'm'), {})
            metrics.write('x', [('m', {'vg': 'retained', 'id': 'a'}, 5), ('m_other', {'vg': 'r', 'id': 'b'}, 6),
                                ('m', {'vg': 'regen', 'id': 'b'}, 7.5), ('m', {}, 1)])
            self.assertEqual(metrics.read_labelled('x', 'm'), {('retained', 'a'): '5', ('regen', 'b'): '7.5'})


if __name__ == '__main__':
    unittest.main()
