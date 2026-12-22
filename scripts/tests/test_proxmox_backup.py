"""Offline checks for the host-side backup: freshness refusals, dump checks, restic argv and boot-safe units."""
import fcntl
import fnmatch
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
import unittest
from urllib.parse import unquote
from xml.sax.saxutils import escape
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import filter_loader, init_plugin_loader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'roles/proxmox_backup'
NOW = 1_800_000_000
H = 3600
STATE = json.dumps({'version': 4, 'terraform_version': '1.17.3', 'serial': 7, 'lineage': 'l-1', 'outputs': {},
                    'resources': []})
STORAGE_STATE = json.dumps({'version': 4, 'terraform_version': '1.17.3', 'serial': 3, 'lineage': 'l-2', 'outputs': {},
                            'resources': []})

def script():
    spec = importlib.util.spec_from_file_location('homelab_backup', ROLE / 'files/homelab-backup.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def defaults(**values):
    variables = DataLoader().load_from_file(str(ROLE / 'defaults/main.yml'), trusted_as_template=True)
    variables.update(values)
    return variables

def render(name, **values):
    templar = Templar(loader=DataLoader(), variables=defaults(**values))
    return templar.template(trust_as_template((ROLE / 'templates' / name).read_text()))

def tasks():
    return DataLoader().load_from_file(str(ROLE / 'tasks/main.yml'), trusted_as_template=True)

def task(name):
    return next(t for t in tasks() if t['name'] == name)

def runs(name, **values):
    templar = Templar(variables=defaults(**values))
    when = task(name)['when']
    return all(templar.evaluate_expression(expr) for expr in ([when] if isinstance(when, str) else when))

def evaluate(name, expr, **values):
    """Evaluate one expression of a task the way Ansible would, with the role's filters and the task's vars."""
    init_plugin_loader()
    filter_loader.add_directory(str(ROLE / 'filter_plugins'))
    templar = Templar(variables=defaults(**dict(task(name).get('vars', {}), **values)))
    expr = trust_as_template(expr)
    return templar.template(expr) if '{{' in expr else templar.evaluate_expression(expr)

# pvesh get /cluster/backup and the TrueNAS objects as read live on 2026-11-16.
LIVE_JOB = {'compress': '0', 'enabled': 1, 'fleecing': {'enabled': 0}, 'id': 'backup-f56bebaa-4912', 'mode': 'snapshot',
            'notes-template': '{{guestname}}', 'notification-mode': 'notification-system',
            'prune-backups': {'keep-last': '3'}, 'repeat-missed': 0, 'schedule': 'sun 01:00', 'storage': 'usbbk-vz',
            'type': 'vzdump', 'vmid': '100,300', 'node': 'pve'}

def snapshot_task(id_, dataset, recursive, weeks, minute, hour):
    return {'id': id_, 'dataset': dataset, 'recursive': recursive, 'lifetime_value': weeks, 'lifetime_unit': 'WEEK',
            'naming_schema': 'auto-%Y-%m-%d_%H-%M', 'enabled': True, 'allow_empty': True, 'exclude': [],
            'schedule': {'minute': minute, 'hour': hour, 'dom': '*', 'month': '*', 'dow': '*', 'begin': '00:00',
                         'end': '23:59'}}

def truenas_live():
    snapshots = [snapshot_task(1, 'apps/pv', True, 1, '30', '3,9,15,21'),
                 snapshot_task(3, 'apps/k3s-block', False, 1, '30', '3,9,15,21'),
                 snapshot_task(4, 'main/media', False, 1, '0', '4'),
                 snapshot_task(5, 'main/immich', False, 2, '45', '3,9,15,21')]
    replication = {'name': 'apps to pve usbbk', 'direction': 'PUSH', 'transport': 'SSH',
                   'source_datasets': ['apps/k3s-block', 'apps/pv'], 'target_dataset': 'usbbk/tn', 'recursive': False,
                   'auto': True, 'enabled': True, 'retention_policy': 'CUSTOM', 'lifetime_value': 2,
                   'lifetime_unit': 'WEEK', 'readonly': 'SET', 'properties': True,
                   'properties_exclude': ['quota', 'reservation', 'refreservation'], 'encryption': False,
                   'large_block': True, 'compressed': True, 'allow_from_scratch': False,
                   'periodic_snapshot_tasks': [snapshots[1], snapshots[0]], 'exclude': [],
                   'ssh_credentials': {'name': 'pve-tnrepl', 'id': 2}}
    share = {'path': '/mnt/main/immich', 'hosts': [], 'maproot_user': None, 'maproot_group': None,
             'mapall_user': 'media', 'mapall_group': 'media', 'security': [], 'enabled': True}
    shares = [dict(share, networks=['10.9.8.0/24'], ro=False), dict(share, networks=['10.9.9.20/32'], ro=True),
              {'path': '/mnt/apps/k3s-block', 'networks': ['10.9.9.20/32'], 'ro': False, 'enabled': True},
              dict(share, path='/mnt/main/homelab-ws', networks=['10.9.9.12/32'], ro=False, mapall_user='homelab-ws',
                   mapall_group='homelab-ws'),
              dict(share, path='/mnt/main/homelab-ws', networks=['10.9.9.20/32'], ro=True, mapall_user='homelab-ws',
                   mapall_group='homelab-ws')]
    return {'replication.query': [replication], 'pool.snapshottask.query': snapshots, 'sharing.nfs.query': shares,
            'nfs.config': {'bindip': ['10.9.8.30', '10.9.9.30'], 'protocols': ['NFSV3', 'NFSV4']}}

def script_filters():
    spec = importlib.util.spec_from_file_location('proxmox_backup_filters', ROLE / 'filter_plugins/proxmox_backup.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def guest_reads(live, rc=0, exitcode=0):
    return {'results': [{'item': {'key': method}, 'rc': rc, 'stderr': 'VM 100 not running' if rc else '',
                         'stdout': '' if rc else json.dumps({'exitcode': exitcode, 'exited': 1,
                                                             'out-data': json.dumps(value) + '\n'})}
                        for method, value in live.items()]}

class FakeHost:
    """Stands in for zpool/zfs/mount/git/restic/curl; records every command in order. curl serves Garage's bucket
    terraform-state from `tfstate` (key -> body); `s3_rc` fails the listing ('listing') or one key."""
    def __init__(self, tmp, snapshot_age_s=H, pool='ONLINE', mounts='', nfs_sources=(), vzdump=False,
                 restic_rc=None, nfs_mount_rc=0, disk=True, tfstate=None, s3_rc=None, truncated=False, listing=None,
                 retained=None):
        self.calls, self.pings, self.envs = [], [], []
        self.tfstate = {'terraform.tfstate': STATE} if tfstate is None else tfstate
        self.s3_rc = s3_rc or {}
        contents = ''.join(f'<Contents><Key>{escape(key)}</Key></Contents>' for key in self.tfstate)
        self.listing = listing if listing is not None else (
            '<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f'<Name>terraform-state</Name><IsTruncated>{str(truncated).lower()}</IsTruncated>{contents}</ListBucketResult>')
        if disk:
            (tmp / 'disk').write_text('')
        self.restic_rc, self.nfs_mount_rc, self.local_snapshots = restic_rc or {}, nfs_mount_rc, []
        self.snapshot_age_s, self.pool, self.mounts = snapshot_age_s, pool, tmp / 'mounts'
        # qm list rows (vmid, name, status, config lines), None for a failing qm list; the auto-start unit's SubState.
        self.guests, self.autostart_state = [], 'dead'
        self.mounts.write_text(mounts)
        (tmp / 'healthchecks.env').write_text('HC_BACKUP=https://hc.invalid/b\nHC_HEALTH=https://hc.invalid/h\n')
        (tmp / 'excludes.txt').write_text('')
        dumps = tmp / 'dumps'
        dumps.mkdir()
        (dumps / 'pg_dumpall_1.sql.gz').write_bytes(b'x')
        if vzdump:
            (dumps / 'vzdump-1.vma').write_bytes(b'x')
        (tmp / 'sources.json').write_text(json.dumps({
            'pool': 'usbbk', 'disk': str(tmp / 'disk'), 'max_replica_age_h': 8, 'git_dir': str(tmp / 'git'),
            'repository': 'sftp:storagebox:repo', 'vzdump_glob': str(dumps / 'vzdump-*.vma'),
            'git_repos': ['https://example.invalid/apps.git'],
            'sources': [{'dataset': 'usbbk/tn/pv', 'mount': 'pv', 'raw_key': True}],
            'nfs_sources': list(nfs_sources),
            'tfstate_s3': {'endpoint': 'http://garage.invalid:3900', 'region': 'main', 'bucket': 'terraform-state'},
            'dump_rules': [{'glob': str(dumps / 'pg_dumpall_*.sql.gz'), 'max_age_h': 10**9, 'min_count': 1}],
            'retained': retained or {'enabled': False}}))

    def run(self, argv, text=True, env=None):
        self.calls.append(list(argv))
        self.envs.append(env)
        if argv[0] == 'curl':
            url = argv[-1]
            if url.endswith('?list-type=2'):
                rc, out = self.s3_rc.get('listing', 0), self.listing
            else:
                key = unquote(url.split('/terraform-state/', 1)[1])
                rc, out = self.s3_rc.get(key, 0), self.tfstate.get(key, '')
            out = b'' if rc else (out if isinstance(out, bytes) else out.encode())
            err = f'curl: ({rc}) The requested URL returned error\n'.encode() if rc else b''
            if text:  # as subprocess's text mode: a strict decode, and universal newlines
                out, err = (b.decode().replace('\r\n', '\n') for b in (out, err))
            return subprocess.CompletedProcess(argv, rc, out, err)
        if argv[:3] == ['mount', '-t', 'nfs'] and self.nfs_mount_rc:
            return subprocess.CompletedProcess(argv, self.nfs_mount_rc, '', 'mount.nfs: Connection refused\n')
        if argv[0] == 'restic' and 'snapshots' in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.local_snapshots), '')
        if argv[0] == 'restic' and 'backup' in argv:
            rc = self.restic_rc.get(argv[argv.index('--tag') + 1], 0)
            out = '' if rc else 'Files: 1 new\nAdded to the repository: 1.000 KiB (512 B stored)\nprocessed 1 files\n'
            return subprocess.CompletedProcess(argv, rc, out, 'error: lstat /x: no such file or directory\n' if rc else '')
        if argv[0] in ('mount', 'umount'):  # keep the fake /proc/mounts in step, as the kernel would
            lines = [l for l in self.mounts.read_text().splitlines(True) if l.split()[1] != argv[-1]]
            self.mounts.write_text(''.join(lines) + (f'{argv[-2]} {argv[-1]} {argv[2]} ro 0 0\n' if argv[0] == 'mount' else ''))
        if argv[:2] == ['zpool', 'list'] and self.pool == 'SUSPENDED':  # zpool list exits 0 on a suspended pool
            return subprocess.CompletedProcess(argv, 0, 'SUSPENDED\n', '')
        if argv[:2] == ['zpool', 'list']:
            ok = self.pool == 'ONLINE'
            return subprocess.CompletedProcess(argv, 0 if ok else 1, self.pool + '\n' if ok else '',
                                               '' if ok else "cannot open 'usbbk': no such pool\n")
        if argv[:2] == ['zfs', 'list']:
            return subprocess.CompletedProcess(argv, 0, f'usbbk/tn/pv@auto-x\t{NOW - self.snapshot_age_s}\n', '')
        if argv[:2] == ['zfs', 'get']:
            return subprocess.CompletedProcess(argv, 0, 'yes\n' if 'mounted' in argv else 'available\n', '')
        if argv[:2] == ['systemctl', 'show']:
            return subprocess.CompletedProcess(argv, 0, self.autostart_state + '\n', '')
        if argv[:2] == ['qm', 'list'] and self.guests is None:
            return subprocess.CompletedProcess(argv, 255, '', 'ipcc_send_rec[1] failed: Connection refused\n')
        if argv[:2] == ['qm', 'list'] and self.guests:  # the form pve printed on 2026-12-06
            rows = ''.join(f'{vmid:>10} {name:<20} {status:<10} 1024               4.00 0         \n'
                           for vmid, name, status, _ in self.guests)
            return subprocess.CompletedProcess(
                argv, 0, '      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID       \n' + rows, '')
        if argv[:2] == ['qm', 'config']:
            config = next(config for vmid, _, _, config in self.guests if str(vmid) == argv[2])
            return subprocess.CompletedProcess(argv, 0, ''.join(line + '\n' for line in config), '')
        out = 'all pools are healthy\n' if argv[:2] == ['zpool', 'status'] else ''
        return subprocess.CompletedProcess(argv, 0, out, '')

    def install(self, module, tmp):
        module.CONF = module.SECRETS = tmp
        module.MOUNT_ROOT, module.PROC_MOUNTS, module.LOCK = tmp / 'src', tmp / 'mounts', tmp / 'lock'
        module.PSTORE = tmp / 'pstore'
        module.TEXTFILE = tmp / 'textfile'  # never the host's node-exporter directory
        module.TEXTFILE.mkdir(exist_ok=True)
        module.run = self.run
        module.ping = lambda url, suffix='', body='': self.pings.append((url, suffix))
        module.time.time = lambda: NOW

    def index(self, *prefix):
        return next(i for i, c in enumerate(self.calls) if c[:len(prefix)] == list(prefix))

class SnapshotTests(unittest.TestCase):
    def test_newest_snapshot_picks_latest_auto_only(self):
        listing = ('usbbk/tn/pv@auto-2026-11-01_21-30\t100\n'
                   'usbbk/tn/pv@auto-2026-11-02_03-30\t200\n'
                   'usbbk/tn/pv@manual-later\t300\n'
                   'usbbk/tn/pv@pre-restore\t400\n'
                   'usbbk/tn/pv-old@auto-2026-11-03_03-30\t500\n'
                   'usbbk/tn/k3s-block@auto-2026-11-03_03-30\t600\n')
        self.assertEqual(script().newest_snapshot(listing, 'usbbk/tn/pv'), ('usbbk/tn/pv@auto-2026-11-02_03-30', 200))

    def test_newest_snapshot_none_raises(self):
        with self.assertRaises(LookupError):
            script().newest_snapshot('usbbk/tn/pv@manual\t100\n', 'usbbk/tn/pv')

    def test_backup_refuses_stale_replica(self):
        m = script()
        self.assertTrue(m.is_stale(NOW - 8 * H - 1, NOW, 8 * H))
        self.assertFalse(m.is_stale(NOW - 7 * H - 59 * 60, NOW, 8 * H))
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, snapshot_age_s=9 * H)
            host.install(m, tmp)
            self.assertNotEqual(m.main(['backup']), 0)
        self.assertIn(('https://hc.invalid/b', '/fail'), host.pings)
        self.assertFalse([c for c in host.calls if c[:1] in (['restic'], ['mount'])])

class DumpTests(unittest.TestCase):
    def test_dump_problems_flags_old_empty_and_missing(self):
        rules = [{'glob': '/s/pv/databases/pg-backup/pg_dumpall_*.sql.gz', 'max_age_h': 26, 'min_count': 1},
                 {'glob': '/s/immich/backups/*', 'max_age_h': 26, 'min_count': 1},
                 {'glob': '/s/pv/cert-backup/cert-backup/*.yaml', 'max_age_h': 26, 'min_count': 1},
                 {'glob': '/usbbk/vz/dump/vzdump-qemu-300-*.vma', 'max_age_h': 192, 'min_count': 1}]
        entries = [('/s/pv/databases/pg-backup/pg_dumpall_2026-11-02.sql.gz', 0, NOW - H),
                   ('/s/immich/backups/immich-db-backup-1.sql.gz', 10, NOW - 27 * H),
                   ('/usbbk/vz/dump/vzdump-qemu-300-2026_10_20-01_00_00.vma', 10, NOW - 193 * H)]
        problems = script().dump_problems(entries, NOW, rules)
        self.assertEqual(len(problems), 4, problems)
        for needle in ('pg_dumpall_2026-11-02', 'immich/backups', 'cert-backup', 'vzdump-qemu-300'):
            self.assertEqual(sum(needle in p for p in problems), 1, (needle, problems))
        fresh = [('/s/pv/cert-backup/cert-backup/a--b.yaml', 5, NOW - H)]
        self.assertEqual(script().dump_problems(fresh, NOW, rules[2:3]), [])

    def test_retained_image_dump_rule(self):
        # The storage VM's retained image (ADR 0017): MMP rewrites it every 5 s, so an old mtime is a stale replica.
        path = '/srv/backup-src/k3s-block/images/9998/vm-9998-disk-0.raw'
        rule = next(r for r in defaults()['proxmox_backup_dump_rules'] if r['glob'] == path)
        self.assertEqual(rule, {'glob': path, 'max_age_h': 26, 'min_count': 1})
        old = script().dump_problems([(path, 10, NOW - (rule['max_age_h'] + 1) * H)], NOW, [rule])
        self.assertEqual(len(old), 1, old)
        self.assertTrue(old[0].startswith('stale:'), old)
        self.assertEqual(script().dump_problems([(path, 10, NOW - H)], NOW, [rule]), [])
        missing = script().dump_problems([], NOW, [rule])
        self.assertEqual(len(missing), 1, missing)
        self.assertTrue(missing[0].startswith('missing:'), missing)

RETAINED = {'enabled': True, 'copy': False, 'repo': '/usbbk/rest/storage-01/retained', 'rest_user': 'restic-rest',
            'inventory_git': '/usbbk/git/apps.git', 'inventory_path': 'infrastructure/base-configs/files/retained-volumes.json'}

def iso(age_h):
    return time.strftime('%Y-%m-%dT%H:%M:%S.123456789+00:00', time.gmtime(NOW - age_h * H))

def snap(path, age_h, host='storage-01'):
    return {'hostname': host, 'paths': [path], 'time': iso(age_h)}

class RetainedTests(unittest.TestCase):
    INVENTORY = [{'id': 'karakeep-data', 'class': 'retained'}, {'id': 'tempo', 'class': 'regenerable'}]

    def test_retained_freshness_ok(self):
        snaps = [snap('/srv/bk/retained/karakeep-data', 1), snap('/srv/bk/regen/tempo', 7)]
        self.assertEqual(script().retained_freshness(self.INVENTORY, snaps, NOW), [])

    def test_retained_freshness_stale(self):
        snaps = [snap('/srv/bk/retained/karakeep-data', 9), snap('/srv/bk/retained/karakeep-data', 20),
                 snap('/srv/bk/regen/tempo', 1)]
        problems = script().retained_freshness(self.INVENTORY, snaps, NOW)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn('karakeep-data', problems[0])

    def test_retained_freshness_missing(self):
        problems = script().retained_freshness(self.INVENTORY, [snap('/srv/bk/regen/tempo', 1)], NOW)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn('karakeep-data', problems[0])
        # another host's snapshot of the same path does not count
        other = [snap('/srv/bk/retained/karakeep-data', 1, host='pve'), snap('/srv/bk/regen/tempo', 1)]
        self.assertEqual(len(script().retained_freshness(self.INVENTORY, other, NOW)), 1)

    def test_retained_freshness_regen_path(self):
        # class regenerable lives under /srv/bk/regen; the retained path does not satisfy it
        wrong = [snap('/srv/bk/retained/tempo', 1), snap('/srv/bk/retained/karakeep-data', 1)]
        problems = script().retained_freshness(self.INVENTORY, wrong, NOW)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn('/srv/bk/regen/tempo', problems[0])

    def test_health_reports_stale_local_snapshots_only_when_enabled(self):
        m = script()
        for retained, expected in [(RETAINED, 1), (None, 0)]:
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                host = FakeHost(tmp, retained=retained)
                host.local_snapshots = [snap('/srv/bk/retained/karakeep-data', 9), snap('/srv/bk/regen/tempo', 1)]
                orig = host.run

                def run(argv, text=True, env=None, orig=orig, host=host):
                    if argv[0] == 'git':
                        host.calls.append(list(argv))
                        return subprocess.CompletedProcess(argv, 0, json.dumps(RetainedTests.INVENTORY), '')
                    return orig(argv, text=text, env=env)
                host.run = run
                host.install(m, tmp)
                self.assertEqual(m.main(['health']), 1 if expected else 0, m.LOG)
            snapshot_calls = [c for c in host.calls if c[:1] == ['restic']]
            self.assertEqual(len(snapshot_calls), expected)
            if expected:  # read-only: must not leave a root-owned lock in the rest-server's repo
                self.assertIn('--no-lock', snapshot_calls[0])
                self.assertEqual(snapshot_calls[0][snapshot_calls[0].index('--host') + 1], 'storage-01')
                git = next(c for c in host.calls if c[:1] == ['git'])
                self.assertEqual(git, ['git', '--git-dir', RETAINED['inventory_git'], 'show',
                                       'main:' + RETAINED['inventory_path']])
                self.assertEqual(len([p for p in m.LOG if p.startswith('PROBLEM')]), 1)

    def test_restic_local_env_isolated(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, retained=RETAINED)
            host.install(m, tmp)
            cfg = json.loads((tmp / 'sources.json').read_text())
            m.restic(cfg, 'snapshots', repo='local')
            m.restic(cfg, 'snapshots')
        local, env = host.calls[0], host.envs[0]
        self.assertEqual(env['RESTIC_REPOSITORY'], RETAINED['repo'])
        self.assertTrue(env['RESTIC_PASSWORD_FILE'].endswith('retained.pass'))
        self.assertEqual(env['RESTIC_CACHE_DIR'], '/usbbk/cache')
        self.assertFalse([a for a in local if 'sftp' in a])
        env = host.envs[1]  # the off-site call after it
        self.assertEqual(env['RESTIC_REPOSITORY'], 'sftp:storagebox:repo')
        self.assertTrue(env['RESTIC_PASSWORD_FILE'].endswith('restic.pass'))
        self.assertTrue([a for a in host.calls[1] if 'sftp.command' in a])
        self.assertNotIn('retained.pass', ' '.join(host.calls[1]) + json.dumps(env))
        self.assertNotIn('RESTIC_REPOSITORY', os.environ)

    def test_local_repo_ownership_restored(self):
        m = script()
        for failing in (False, True):
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                host = FakeHost(tmp, retained=RETAINED)
                host.install(m, tmp)
                cfg = json.loads((tmp / 'sources.json').read_text())
                orig = host.run

                def run(argv, text=True, env=None, orig=orig, failing=failing, host=host):
                    if argv[0] == 'restic':
                        host.calls.append(list(argv))
                        return subprocess.CompletedProcess(argv, 1 if failing else 0, '', 'boom')
                    return orig(argv, text=text, env=env)
                m.run = run
                for sub in ('forget', 'prune', 'check', 'copy'):
                    host.calls.clear()
                    try:
                        m.restic(cfg, sub, repo='local')
                    except RuntimeError:
                        self.assertTrue(failing)
                    self.assertEqual(host.calls[-1], ['chown', '-R', 'restic-rest:', RETAINED['repo']], (sub, failing))
                host.calls.clear()  # read-only listings need none
                try:
                    m.restic(cfg, 'snapshots', '--no-lock', repo='local')
                except RuntimeError:
                    pass
                self.assertEqual([c[0] for c in host.calls], ['restic'])

    def test_maint_local_forget(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, retained=RETAINED)
            host.install(m, tmp)
            self.assertEqual(m.main(['maint']), 0, m.LOG)
        local = [c for c, e in zip(host.calls, host.envs) if c[0] == 'restic' and e['RESTIC_REPOSITORY'] == RETAINED['repo']]
        self.assertEqual([c[1] for c in local], ['unlock', 'forget', 'prune', 'check'])
        local = local[1:]
        forget = local[0]
        self.assertEqual(forget[forget.index('--host'):][:2], ['--host', 'storage-01'])
        self.assertEqual(forget[forget.index('--group-by') + 1], 'host,paths')
        self.assertEqual(forget[forget.index('--keep-within') + 1], '14d')
        self.assertEqual(local[2][local[2].index('--read-data-subset') + 1], '5%')
        for c in local:
            self.assertEqual(c[c.index('--retry-lock') + 1], '30m')

    def test_maint_unlocks_local_before_forget(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, retained=RETAINED)
            host.install(m, tmp)
            self.assertEqual(m.main(['maint']), 0, m.LOG)
        unlock = next(i for i, (c, e) in enumerate(zip(host.calls, host.envs))
                      if c[:2] == ['restic', 'unlock'] and e['RESTIC_REPOSITORY'] == RETAINED['repo'])
        self.assertEqual(host.calls[unlock + 1], ['chown', '-R', 'restic-rest:', RETAINED['repo']])
        self.assertEqual(host.calls[unlock + 2][:2], ['restic', 'forget'])
        self.assertNotIn('--remove-all', host.calls[unlock])

    def test_chown_failure_is_a_problem(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, retained=RETAINED)
            host.install(m, tmp)
            orig = host.run
            m.run = lambda argv, text=True, env=None: (subprocess.CompletedProcess(argv, 1, '', 'no such user')
                                            if argv[0] == 'chown' else orig(argv, text=text, env=env))
            self.assertEqual(m.main(['maint']), 1)
        self.assertTrue([p for p in m.LOG if p.startswith('PROBLEM: chown of')], m.LOG)

    def test_health_restores_local_ownership(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, retained=RETAINED)
            host.local_snapshots = [snap('/srv/bk/retained/karakeep-data', 1), snap('/srv/bk/regen/tempo', 1)]
            host.install(m, tmp)
            inventory = json.dumps(RetainedTests.INVENTORY)
            m.run = lambda argv, text=True, env=None: (subprocess.CompletedProcess(argv, 0, inventory, '')
                                                       if argv[0] == 'git' else host.run(argv, text=text, env=env))
            self.assertEqual(m.main(['health']), 0, m.LOG)
        self.assertIn(['chown', '-R', 'restic-rest:', RETAINED['repo']], host.calls)

    def test_health_skips_chown_while_backup_holds_lock(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, retained=RETAINED)
            host.local_snapshots = [snap('/srv/bk/retained/karakeep-data', 1), snap('/srv/bk/regen/tempo', 1)]
            host.install(m, tmp)
            inventory = json.dumps(RetainedTests.INVENTORY)
            m.run = lambda argv, text=True, env=None: (subprocess.CompletedProcess(argv, 0, inventory, '')
                                                       if argv[0] == 'git' else host.run(argv, text=text, env=env))
            with open(m.LOCK, 'w') as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                self.assertEqual(m.main(['health']), 0, m.LOG)
        self.assertFalse([c for c in host.calls if c[0] == 'chown'])
        self.assertIn('local repository busy: ownership check skipped', m.LOG)

    def test_missing_retained_key_means_disabled(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp)
            host.install(m, tmp)
            cfg = json.loads((tmp / 'sources.json').read_text())
            del cfg['retained']
            (tmp / 'sources.json').write_text(json.dumps(cfg))
            for mode in ('maint', 'health'):
                self.assertEqual(m.main([mode]), 0, m.LOG)
        self.assertFalse([c for c in host.calls if c[0] == 'chown'])

    def test_maint_skips_local_when_disabled(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp)
            host.install(m, tmp)
            self.assertEqual(m.main(['maint']), 0, m.LOG)
        self.assertFalse([c for c in host.calls if c[0] == 'chown'])

    def test_sources_json_retained_defaults_off(self):
        retained = json.loads(render('sources.json.j2'))['retained']
        self.assertEqual(retained, dict(RETAINED, enabled=False))
        self.assertIs(defaults()['proxmox_backup_retained_copy'], False)

    def test_secrets_checked_only_when_enabled(self):
        self.assertEqual(defaults()['proxmox_backup_retained_secrets'], ['retained.pass', 'retained-rest.pass',
                         'retained-rest.htpasswd', 'retained-rest.crt', 'retained-rest.key'])
        self.assertFalse(runs('Inspect retained backup secrets'))
        self.assertTrue(runs('Inspect retained backup secrets', proxmox_backup_retained_enabled=True))
        self.assertFalse(runs('Install the rest-server release binary'))
        self.assertTrue(runs('Install the rest-server release binary', proxmox_backup_retained_enabled=True))

    def run_copy(self, command, retained, snapshots=(), copy_rc=0):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, retained=retained)
            host.local_snapshots = list(snapshots)
            host.install(m, tmp)
            orig = host.run

            def run(argv, text=True, env=None):
                if argv[0] == 'restic' and 'copy' in argv and copy_rc:
                    host.calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, copy_rc, '', 'boom')
                return orig(argv, text=text, env=env)
            m.run = run
            code = m.main([command])
        return host, m, code

    def test_backup_copies_newest_per_volume(self):
        snaps = [snap('/srv/bk/retained/a', 30), snap('/srv/bk/retained/a', 6), snap('/srv/bk/retained/b', 5)]
        host, m, code = self.run_copy('backup', dict(RETAINED, copy=True), snaps)
        self.assertEqual(code, 0, m.LOG)
        listing = next(c for c in host.calls if c[0] == 'restic' and 'snapshots' in c)
        self.assertIn('--no-lock', listing)
        self.assertEqual(listing[listing.index('--tag') + 1], 'retained')
        copies = [c for c in host.calls if c[0] == 'restic' and 'copy' in c]
        self.assertEqual([c[c.index('--path') + 1] for c in copies], ['/srv/bk/retained/a', '/srv/bk/retained/b'])
        for c in copies:
            self.assertEqual(c[c.index('copy') + 1:c.index('--path')],
                             ['--from-repo', RETAINED['repo'], '--from-password-file', f'{m.SECRETS}/retained.pass',
                              '--host', 'storage-01', '--tag', 'retained'])
            self.assertEqual(c[-1], 'latest')
        last_upload = max(i for i, c in enumerate(host.calls) if c[:1] == ['restic'] and 'backup' in c)
        self.assertLess(last_upload, next(i for i, c in enumerate(host.calls) if 'copy' in c))
        last_copy = max(i for i, c in enumerate(host.calls) if 'copy' in c)
        self.assertEqual(host.calls[last_copy + 1], ['chown', '-R', 'restic-rest:', RETAINED['repo']])

    def test_copy_error_is_a_problem_and_later_paths_still_copy(self):
        snaps = [snap('/srv/bk/retained/a', 1), snap('/srv/bk/retained/b', 1)]
        host, m, code = self.run_copy('backup', dict(RETAINED, copy=True), snaps, copy_rc=1)
        self.assertEqual(code, 1)
        self.assertEqual(len([c for c in host.calls if 'copy' in c]), 2)
        self.assertEqual(len([l for l in m.LOG if l.startswith('PROBLEM: retained copy of /srv/bk/retained/')]), 2)

    def test_maint_offsite_forget_storage01(self):
        host, m, code = self.run_copy('maint', dict(RETAINED, copy=True))
        self.assertEqual(code, 0, m.LOG)
        restics = [c for c, e in zip(host.calls, host.envs)
                   if c[0] == 'restic' and e['RESTIC_REPOSITORY'] == 'sftp:storagebox:repo']
        forget = next(c for c in restics if 'forget' in c and 'storage-01' in c)
        self.assertEqual(forget[forget.index('forget') + 1:],
                         ['--host', 'storage-01', '--tag', 'retained', '--group-by', 'host,paths',
                          '--keep-daily', '14', '--keep-weekly', '8', '--keep-monthly', '12'])
        self.assertLess(restics.index(forget), next(i for i, c in enumerate(restics) if 'prune' in c))

    def test_no_copy_when_disabled(self):
        for retained in ({'enabled': False}, RETAINED, dict(RETAINED, enabled=False, copy=True)):
            for command in ('backup', 'maint'):
                host, m, code = self.run_copy(command, retained)
                self.assertEqual(code, 0, m.LOG)
                self.assertFalse([c for c in host.calls if 'copy' in c or ('retained' in c and 'forget' in c
                                  and 'sftp' in str(c))], (retained, command))

    def test_rest_server_unit_deploys_only_when_enabled(self):
        self.assertFalse(runs('Deploy the rest-server unit'))
        self.assertTrue(runs('Deploy the rest-server unit', proxmox_backup_retained_enabled=True))

    def test_rest_server_unit(self):
        unit = render('restic-rest-server.service.j2')
        for needle in ('--append-only', '--private-repos', '--tls', '--path /usbbk/rest', '--listen 10.9.9.20:8000',
                       'IPAddressDeny=any', 'IPAddressAllow=10.9.9.40/32', 'RequiresMountsFor=/usbbk',
                       'User=restic-rest', 'Requires=usbbk-import.service', 'ConditionPathIsMountPoint=/usbbk'):
            self.assertIn(needle, unit)
        self.assertIn('usbbk-import.service', next(l for l in unit.splitlines() if l.startswith('After=')))

    def test_rest_server_setup_precedes_unit_and_pool_is_guarded(self):
        names = [t['name'] for t in tasks()]
        unit = names.index('Deploy the rest-server unit')
        for before in ('Create the rest-server user', 'Create the retained repository root',
                       'Install the rest-server release binary', 'Point rest-server at the pinned release'):
            self.assertLess(names.index(before), unit, before)
        self.assertLess(unit, names.index('Apply rest-server unit changes'))
        self.assertLess(names.index('Apply rest-server unit changes'), names.index('Enable the rest-server'))
        self.assertLess(names.index('Require the backup pool to be mounted'),
                        names.index('Create the retained repository root'))
        self.assertEqual(task('Require the backup pool to be mounted')['ansible.builtin.command']['argv'],
                         ['mountpoint', '-q', '/{{ proxmox_backup_pool }}'])
        self.assertFalse(runs('Require the backup pool to be mounted'))
        self.assertTrue(runs('Require the backup pool to be mounted', proxmox_backup_retained_enabled=True))

class ResticTests(unittest.TestCase):
    def test_restic_argv_has_excludes_tag_and_one_snapshot(self):
        paths = ['/srv/backup-src', '/etc', '/usbbk/git', '/root']
        argv = script().restic_backup_argv(paths, '/etc/homelab-backup.d/excludes.txt', 'daily')
        self.assertEqual(argv.count('backup'), 1)
        self.assertEqual(argv[-len(paths):], paths)
        for flag, value in [('--exclude-file', '/etc/homelab-backup.d/excludes.txt'), ('--tag', 'daily'),
                            ('--host', 'pve'), ('--exclude', '/etc/homelab-backup')]:
            self.assertEqual(argv[argv.index(flag) + 1], value)

    def test_stale_mounts_are_cleaned_before_backup(self):
        mounts = ('usbbk/tn/pv@auto-1 /srv/backup-src/pv zfs ro 0 0\n'
                  'rpool/ROOT/pve-1 / zfs rw 0 0\n'
                  'tmpfs /srv/backup-src-other tmpfs rw 0 0\n'
                  'usbbk/tn/k3s-block@auto-1 /srv/backup-src/k3s-block zfs ro 0 0\n')
        m = script()
        self.assertEqual(sorted(m.stale_mounts(mounts)), ['/srv/backup-src/k3s-block', '/srv/backup-src/pv'])
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, mounts=f'usbbk/tn/pv@auto-0 {tmp}/src/pv zfs ro 0 0\n')
            host.install(m, tmp)
            self.assertEqual(m.main(['backup']), 0, m.LOG)
            # tnrepl has a shell on this host; mounted snapshots must stay root-only.
            self.assertEqual((tmp / 'src').stat().st_mode & 0o777, 0o700)
        self.assertLess(host.index('umount', f'{tmp}/src/pv'), host.index('mount'))
        self.assertEqual(len([c for c in host.calls if c[:1] == ['restic'] and 'backup' in c]), 1)
        self.assertGreater(len(host.calls) - 1, host.index('mount'))
        self.assertEqual(host.calls[-1][:1], ['umount'])
        self.assertIn(('https://hc.invalid/b', ''), host.pings)

    def test_both_weekly_vzdumps_are_checked(self):
        rules = json.loads(render('sources.json.j2'))['dump_rules']
        for vm in (100, 300):  # VM100 (TrueNAS boot disk) stays local, but a missing dump must still alert
            self.assertIn({'glob': f'/usbbk/vz/dump/vzdump-qemu-{vm}-*.vma', 'max_age_h': 192, 'min_count': 1}, rules)

    def test_nfs_shares_upload_last_in_their_own_snapshot_and_a_broken_share_blocks_nothing(self):
        share = {'share': '10.9.9.30:/mnt/main/immich', 'mount': 'immich', 'marker': 'upload/.immich'}
        rendered = json.loads(render('sources.json.j2'))  # Immich has lived in main/immich since 2026-11-06
        # The Pi workstation's restic repository (main/homelab-ws, 2026-12-15): pve carries it off-site.
        pi = {'share': '10.9.9.30:/mnt/main/homelab-ws', 'mount': 'homelab-ws', 'marker': 'config'}
        self.assertEqual(rendered['nfs_sources'], [share, pi])
        # The Pi writes last-ok only after a clean backup, prune and check; a new snapshot alone proves less.
        self.assertIn({'glob': '/srv/backup-src/homelab-ws/last-ok', 'max_age_h': 25, 'min_count': 1},
                      rendered['dump_rules'])
        self.assertFalse([r for r in rendered['dump_rules'] if 'homelab-ws/snapshots' in r['glob']])
        self.assertIn({'glob': '/srv/backup-src/immich/backups/immich-db-backup-*.sql.gz', 'max_age_h': 26, 'min_count': 1},
                      rendered['dump_rules'])
        self.assertEqual(json.loads(render('sources.json.j2', proxmox_backup_nfs_sources=[]))['nfs_sources'], [])
        m = script()
        for case in ('populated', 'empty', 'unmountable'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                host = FakeHost(tmp, nfs_sources=[share], vzdump=True, nfs_mount_rc=32 if case == 'unmountable' else 0)
                host.install(m, tmp)
                if case == 'populated':  # mount is stubbed, so the marker stands in for the share's contents
                    (tmp / 'src/immich/upload').mkdir(parents=True)
                    (tmp / 'src/immich/upload/.immich').touch()
                else:  # a share problem must not swallow the run's other problems
                    (tmp / 'dumps/pg_dumpall_1.sql.gz').write_bytes(b'')
                code = m.main(['backup'])
                mount = host.calls[host.index('mount', '-t', 'nfs')]
                self.assertEqual(mount[-2:], ['10.9.9.30:/mnt/main/immich', f'{tmp}/src/immich'])
                self.assertTrue({'ro', 'soft'} <= set(mount[mount.index('-o') + 1].split(',')), mount)
                uploads = [(i, c[c.index('--tag') + 1]) for i, c in enumerate(host.calls) if c[:1] == ['restic'] and 'backup' in c]
                # The replicas go first: a slow or broken share must not hold them back.
                self.assertEqual([t for _, t in uploads], ['daily', 'vzdump'] + (['nfs'] if case == 'populated' else []))
                self.assertLess(uploads[1][0], host.index('mount', '-t', 'nfs'))
                self.assertEqual(code != 0, case != 'populated', m.LOG)
                self.assertIn(('https://hc.invalid/b', '' if case == 'populated' else '/fail'), host.pings)
                problems = [l for l in m.LOG if l.startswith('PROBLEM: ')]
                if case != 'populated':
                    self.assertTrue(any('empty:' in p for p in problems), problems)
                    self.assertTrue(any(('upload/.immich' if case == 'empty' else 'exited 32') in p for p in problems), problems)
                self.assertEqual(host.mounts.read_text(), '', 'every mount must be unmounted')

    def test_incomplete_snapshot_is_reported_and_the_run_carries_on(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, vzdump=True, restic_rc={'daily': 3})
            host.install(m, tmp)
            (tmp / 'dumps/pg_dumpall_1.sql.gz').write_bytes(b'')  # its problem must survive the restic one
            self.assertNotEqual(m.main(['backup']), 0)
        problems = [l for l in m.LOG if l.startswith('PROBLEM: ')]
        self.assertTrue(any('daily' in p and 'incomplete' in p for p in problems), problems)
        self.assertTrue(any('empty:' in p for p in problems), problems)
        self.assertIn('vzdump', [c[c.index('--tag') + 1] for c in host.calls if c[:1] == ['restic'] and 'backup' in c])
        self.assertIn(('https://hc.invalid/b', '/fail'), host.pings)
        with tempfile.TemporaryDirectory() as d:  # any other restic failure still stops the run
            tmp = Path(d)
            host = FakeHost(tmp, vzdump=True, restic_rc={'daily': 1})
            host.install(m, tmp)
            self.assertNotEqual(m.main(['backup']), 0)
        self.assertEqual(len([c for c in host.calls if c[:1] == ['restic'] and 'backup' in c]), 1)

    def test_maint_keeps_nfs_snapshots_on_the_daily_schedule(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp)
            host.install(m, tmp)
            self.assertEqual(m.main(['maint']), 0, m.LOG)
        forgets = {c[c.index('--tag') + 1]: c[c.index('--tag') + 2:] for c in host.calls if 'forget' in c}
        keep = ['--keep-daily', '14', '--keep-weekly', '8', '--keep-monthly', '12']
        # Two: a Sunday upload that hits restic exit 3 writes a vzdump snapshot without the dump in it.
        self.assertEqual(forgets, {'daily': keep, 'nfs': keep, 'vzdump': ['--keep-last', '2']})

    def test_stale_repository_locks_are_cleared_before_restic_runs(self):
        # 2026-11-15: a run killed by the 11-10 crash left a lock that made the first maint fail on `forget`.
        for mode in ('backup', 'maint'):
            m = script()
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                host = FakeHost(tmp)
                host.install(m, tmp)
                self.assertEqual(m.main([mode]), 0, m.LOG)
            restic_calls = [c for c in host.calls if c[:1] == ['restic']]
            self.assertIn('unlock', restic_calls[0], mode)
            self.assertNotIn('--remove-all', restic_calls[0], mode)

    def test_each_upload_logs_what_it_added(self):
        m = script()  # the weekly vzdump increment is read from these lines (plan Task 5 Step 4)
        share = {'share': '10.9.9.30:/mnt/main/immich', 'mount': 'immich', 'marker': 'upload/.immich'}
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, nfs_sources=[share], vzdump=True)
            host.install(m, tmp)
            (tmp / 'src/immich/upload').mkdir(parents=True)
            (tmp / 'src/immich/upload/.immich').touch()
            self.assertEqual(m.main(['backup']), 0, m.LOG)
        added = [l for l in m.LOG if 'Added to the repository' in l]
        self.assertEqual(added, [f'{t}: Added to the repository: 1.000 KiB (512 B stored)' for t in ('daily', 'vzdump', 'nfs')])
        self.assertFalse([l for l in m.LOG if l.startswith(('Files:', 'processed'))], 'only the summary line is logged')

    def test_excludes_cover_regenerable_images(self):
        # restic skips blank and '#' lines in an exclude file.
        lines = [l for l in render('excludes.txt.j2').splitlines() if l.strip() and not l.startswith('#')]
        images = ['/srv/backup-src/k3s-block/images/9998/vm-9998-disk-1.raw']  # the storage VM regen disk only
        # /etc/homelab-dispatch holds the dispatch token (roles/proxmox_workflow_dispatch), restorable from the vault.
        self.assertEqual(sorted(lines), sorted(images + ['/srv/backup-src/immich/thumbs',
                                                         '/srv/backup-src/immich/encoded-video', '/etc/homelab-dispatch']))

    def test_retained_image_is_backed_up(self):
        # The storage VM's regen disk (ADR 0017) is excluded beside it, so no line may match, contain or glob it.
        retained = '/srv/backup-src/k3s-block/images/9998/vm-9998-disk-0.raw'
        lines = [l for l in render('excludes.txt.j2').splitlines() if l.strip() and not l.startswith('#')]
        for line in lines:
            self.assertFalse(retained == line or retained.startswith(line.rstrip('/') + '/')
                             or fnmatch.fnmatch(retained, line), line)

class TfstateTests(unittest.TestCase):
    """The Terraform state in Garage on VM300 goes off-site daily with the replicas (design 2026-12-10)."""
    @staticmethod
    def backup(tmp, **host_args):
        m = script()
        host = FakeHost(tmp, **host_args)
        host.install(m, tmp)
        return m, host, m.main(['backup'])

    @staticmethod
    def daily(host):
        return next((c for c in host.calls if c[:1] == ['restic'] and 'backup' in c and c[c.index('--tag') + 1] == 'daily'),
                    None)

    @staticmethod
    def problems(m):
        return [line for line in m.LOG if line.startswith('PROBLEM: ')]

    def test_state_is_staged_root_only_before_the_daily_upload(self):
        states = {'terraform.tfstate': STATE, 'storage/terraform.tfstate': STORAGE_STATE, 'plans/k3s.tfplan': 'plan'}
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            m, host, code = self.backup(tmp, tfstate=states)
            self.assertEqual(code, 0, m.LOG)
            staged = tmp / 'src/tfstate'
            self.assertEqual((staged / 'terraform.tfstate').read_text(), STATE)
            self.assertEqual((staged / 'storage/terraform.tfstate').read_text(), STORAGE_STATE)
            self.assertEqual(list(staged.rglob('*.tfplan')), [])
            self.assertEqual(list(staged.rglob('.*.tmp')), [], 'no temp file is left behind')
            # tnrepl has a shell on this host, and state can hold secrets.
            self.assertEqual(staged.stat().st_mode & 0o777, 0o700)
            for name in ('terraform.tfstate', 'storage/terraform.tfstate'):
                self.assertEqual((staged / name).stat().st_mode & 0o777, 0o600, name)
        curls = [i for i, c in enumerate(host.calls) if c[:1] == ['curl']]
        self.assertEqual(len(curls), 3, 'one listing and the two states; the plan file is never fetched')
        self.assertLess(curls[-1], host.calls.index(self.daily(host)))
        # Inside /srv/backup-src, so the daily path set (and restic's parent snapshot) stays the same.
        self.assertEqual(self.daily(host)[-4:], [str(tmp / 'src'), '/etc', str(tmp / 'git'), '/root'])

    def test_a_bad_download_keeps_the_last_good_copy_and_fails_the_run(self):
        bad = {'rc 22': dict(s3_rc={'terraform.tfstate': 22}),
               'not json': dict(tfstate={'terraform.tfstate': 'garbage-body-7f3a'}),
               'no lineage': dict(tfstate={'terraform.tfstate': json.dumps({'version': 4, 'serial': 8, 'x': 'hunter2'})}),
               'version 3': dict(tfstate={'terraform.tfstate': json.dumps({'version': 3, 'serial': 8, 'lineage': 'l-9'})})}
        for case, host_args in bad.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                (tmp / 'src/tfstate').mkdir(parents=True)
                (tmp / 'src/tfstate/terraform.tfstate').write_text(STATE)
                m, host, code = self.backup(tmp, **host_args)
                self.assertEqual((tmp / 'src/tfstate/terraform.tfstate').read_text(), STATE)
                self.assertNotEqual(code, 0)
                self.assertIn(('https://hc.invalid/b', '/fail'), host.pings)
                self.assertTrue(any('terraform.tfstate' in p for p in self.problems(m)), self.problems(m))
                self.assertIsNotNone(self.daily(host), 'yesterday\'s copy still goes off-site')
                # The log goes to healthchecks.io: it names the key and the reason, never any of the state.
                for secret in ('garbage-body-7f3a', 'hunter2', 'l-9', 'l-1'):
                    self.assertFalse([line for line in m.LOG if secret in line], secret)

    def test_unreachable_garage_empty_or_truncated_listing_is_a_problem_not_a_stop(self):
        cases = {'unreachable': dict(s3_rc={'listing': 7}), 'no state keys': dict(tfstate={'plans/k3s.tfplan': 'plan'}),
                 'truncated': dict(truncated=True), 'empty body': dict(listing=''), 'html': dict(listing='<html>'),
                 # a listing that never says it is complete is treated as incomplete
                 'no truncation flag': dict(listing='<ListBucketResult><Contents><Key>terraform.tfstate</Key></Contents>'
                                                    '</ListBucketResult>')}
        for case, host_args in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                m, host, code = self.backup(Path(d), **host_args)
                self.assertNotEqual(code, 0)
                self.assertTrue(any(p.startswith('PROBLEM: terraform state:') for p in self.problems(m)), self.problems(m))
                self.assertIsNotNone(self.daily(host))

    def test_a_failed_write_leaves_no_temp_file(self):
        # A temp file left beside the staged copy would ride along in the next daily snapshot.
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / 'src/tfstate/terraform.tfstate').mkdir(parents=True)  # a dir/file clash makes the replace fail
            (tmp / 'src/tfstate/terraform.tfstate/old').write_text('x')
            m, host, code = self.backup(tmp)
            self.assertNotEqual(code, 0)
            self.assertTrue(any("'terraform.tfstate'" in p for p in self.problems(m)), self.problems(m))
            self.assertEqual(list((tmp / 'src/tfstate').glob('.*.tmp')), [])
            self.assertIsNotNone(self.daily(host))

    def test_keys_that_escape_the_staging_dir_are_refused(self):
        # The bucket is written from the CI box; its key names must not choose where root writes on pve.
        bad = ['../evil.tfstate', '/abs.tfstate', 'a/../../b.tfstate']
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            m, host, code = self.backup(tmp, tfstate=dict({key: STATE for key in bad}, **{'terraform.tfstate': STATE}))
            self.assertNotEqual(code, 0)
            for key in bad:
                self.assertEqual(sum(key in p for p in self.problems(m)), 1, (key, self.problems(m)))
            self.assertEqual((tmp / 'src/tfstate/terraform.tfstate').read_text(), STATE)
            self.assertEqual([p for p in tmp.rglob('*') if p.name in ('evil.tfstate', 'abs.tfstate', 'b.tfstate')], [])
        fetched = [c[-1] for c in host.calls if c[:1] == ['curl'] and not c[-1].endswith('?list-type=2')]
        self.assertEqual(fetched, ['http://garage.invalid:3900/terraform-state/terraform.tfstate'])

    def test_curl_reads_the_key_from_a_file_and_is_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            m, host, code = self.backup(tmp, tfstate={'terraform.tfstate': STATE, 'storage/terraform.tfstate': STORAGE_STATE})
            self.assertEqual(code, 0, m.LOG)
        curls = [c for c in host.calls if c[:1] == ['curl']]
        self.assertEqual(len(curls), 3)
        for argv in curls:
            # tnrepl has a shell on pve: the key stays in a root-only file, never in argv (or the logged command).
            self.assertEqual(argv[argv.index('-K') + 1], str(tmp / 'garage.curlrc'))
            self.assertFalse({'-u', '--user'} & set(argv), argv)
            self.assertEqual(argv[argv.index('--aws-sigv4') + 1], 'aws:amz:main:s3')
            self.assertEqual(argv[1], '-q', argv)  # curl reads root's ~/.curlrc unless -q comes first
            self.assertTrue(argv[2].startswith('-') and 'f' in argv[2], argv)  # an HTTP error is a failure
            self.assertIn('--max-time', argv)  # VM300 down must not hold the run
            self.assertIn('--max-filesize', argv)
            self.assertTrue(argv[-1].startswith('http://garage.invalid:3900/terraform-state'), argv)
        self.assertIn('http://garage.invalid:3900/terraform-state/storage/terraform.tfstate', [c[-1] for c in curls])

    def test_state_is_staged_byte_for_byte(self):
        # The restore drill compares sha256 with the bucket: no decoding, no newline translation.
        body = STATE.replace('"outputs": {}', '"outputs": {"note": "caf\u00e9"}').encode() + b'\r\n'
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            m, host, code = self.backup(tmp, tfstate={'terraform.tfstate': body})
            self.assertEqual(code, 0, m.LOG)
            self.assertEqual((tmp / 'src/tfstate/terraform.tfstate').read_bytes(), body)

    def test_a_hostile_body_or_old_config_never_stops_the_uploads(self):
        # Review finding 1: the bucket is written from the CI box, so nothing in it may skip the off-site uploads.
        nested = '[' * 100_000 + ']' * 100_000
        cases = {'deep json': dict(tfstate={'a.tfstate': nested, 'terraform.tfstate': STATE}),
                 'not utf-8': dict(tfstate={'a.tfstate': b'{"version": 4, "x": "\xff"}', 'terraform.tfstate': STATE}),
                 'old sources.json': dict()}
        for case, host_args in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                m, host = script(), FakeHost(tmp, vzdump=True, **host_args)
                host.install(m, tmp)
                if case == 'old sources.json':  # the role installs the script before the config
                    cfg = json.loads((tmp / 'sources.json').read_text())
                    del cfg['tfstate_s3']
                    (tmp / 'sources.json').write_text(json.dumps(cfg))
                self.assertNotEqual(m.main(['backup']), 0)
                self.assertTrue(any(p.startswith('PROBLEM: terraform state:') for p in self.problems(m)), self.problems(m))
                tags = [c[c.index('--tag') + 1] for c in host.calls if c[:1] == ['restic'] and 'backup' in c]
                self.assertEqual(tags, ['daily', 'vzdump'], m.LOG)
                if case != 'old sources.json':  # one bad key doesn't hold back the others
                    self.assertEqual((tmp / 'src/tfstate/terraform.tfstate').read_text(), STATE)

    def test_the_bucket_cannot_fill_the_host(self):
        # Review finding 2: the CI box holds the bucket's write key; root on pve must not stage unbounded data.
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            m, host, code = self.backup(tmp, tfstate={f's{i:02}.tfstate': STATE for i in range(17)})
            self.assertNotEqual(code, 0)
            self.assertTrue(any('17' in p and 'nothing copied' in p for p in self.problems(m)), self.problems(m))
            self.assertEqual([c for c in host.calls if c[:1] == ['curl']][1:], [], 'only the listing')
        with tempfile.TemporaryDirectory() as d:  # names rotated over the days still count
            tmp = Path(d)
            (tmp / 'src/tfstate').mkdir(parents=True)
            for i in range(15):
                (tmp / f'src/tfstate/old{i:02}.tfstate').write_text(STATE)
            m, host, code = self.backup(tmp, tfstate={'terraform.tfstate': STATE, 'new.tfstate': STATE})
            self.assertNotEqual(code, 0)
            staged = sorted(p.name for p in (tmp / 'src/tfstate').glob('*.tfstate'))
            self.assertEqual(len(staged), 16, staged)
            self.assertTrue(any("'new.tfstate'" in p and 'already holds 16' in p for p in self.problems(m)), self.problems(m))
        argv = [c for c in host.calls if c[:1] == ['curl']][0]
        self.assertEqual(argv[argv.index('--max-filesize') + 1], '16M')

    def test_key_names_cannot_forge_alert_lines(self):
        # Review finding 4: the last 50 log lines go to healthchecks.io and on to Ben's mail.
        forged = 'x\nAdded to the repository: 0 B (all fine).tfstate'
        with tempfile.TemporaryDirectory() as d:
            m, host, code = self.backup(Path(d), tfstate={forged: 'garbage-body-7f3a', 'terraform.tfstate': STATE})
            self.assertNotEqual(code, 0)
        body = '\n'.join(m.LOG).splitlines()
        self.assertFalse([line for line in body if line.startswith('Added to the repository')], body)

    def test_role_wires_the_state_copy(self):
        # Read live 2026-12-10: Garage on VM300 (10.9.9.10, same /24 as pve), [s3_api] s3_region = "main".
        s3 = {'endpoint': 'http://10.9.9.10:3900', 'region': 'main', 'bucket': 'terraform-state'}
        self.assertEqual(defaults()['proxmox_backup_tfstate_s3'], s3)
        self.assertEqual(json.loads(render('sources.json.j2'))['tfstate_s3'], s3)
        self.assertIn('garage.curlrc', defaults()['proxmox_backup_secrets'])
        self.assertIn('curl', task('Install restic, git, curl and the NFS client')['ansible.builtin.apt']['name'])

class HostSafetyTests(unittest.TestCase):
    def test_import_unit_never_blocks_boot(self):
        unit = render('usbbk-import.service.j2', proxmox_backup_usb_disk_id='usb-Example_Disk_123-0:0')
        for key in ('Before=', 'RequiredBy=', 'Requires=', 'DefaultDependencies=no'):
            self.assertNotIn(key, unit)
        self.assertIn('WantedBy=multi-user.target', unit)
        self.assertIn('ConditionPathExists=/dev/disk/by-id/usb-Example_Disk_123-0:0', unit)
        self.assertRegex(unit, r'TimeoutStartSec=\d+')
        # cachefile is per import: without none, zfs-import-cache would import the disk early in boot.
        self.assertIn('zpool import -N -o cachefile=none -d /dev/disk/by-id usbbk', unit)
        self.assertRegex(unit, r'After=.*pve-guests\.service')
        name = 'Keep the backup pool out of the boot-time import cache'
        self.assertEqual(task(name)['ansible.builtin.command']['argv'], ['zpool', 'set', 'cachefile=none', '{{ proxmox_backup_pool }}'])
        disk = dict(proxmox_backup_usb_disk_id='usb-Example_Disk_123-0:0')
        for registered, expected in [({'rc': 0, 'stdout': '-'}, True), ({'rc': 0, 'stdout': '/etc/zfs/zpool.cache'}, True),
                                     ({'rc': 0, 'stdout': 'none'}, False), ({'rc': 1, 'stdout': ''}, False)]:
            with self.subTest(registered=registered):
                self.assertEqual(runs(name, proxmox_backup_cachefile=registered, **disk), expected)

    def test_role_checks_before_changing_and_imports_before_using_the_pool(self):
        names = [t['name'] for t in tasks()]
        changes = [i for i, t in enumerate(tasks()) if {'ansible.builtin.template', 'ansible.builtin.copy',
                   'ansible.builtin.file', 'ansible.builtin.apt', 'ansible.builtin.user'} & set(t)]
        for check in ('Require the backup disk and Storage Box settings', 'Inspect backup secrets',
                      'Refuse missing or loose backup secrets'):
            self.assertLess(names.index(check), min(changes), check)
        imported = names.index('Import the backup pool now and at boot')
        for later in ('Keep the backup pool out of the boot-time import cache', 'Restrict the backup pool to root',
                      'Read ZFS delegations on the replication target'):
            self.assertGreater(names.index(later), imported, later)
        restrict = task('Restrict the backup pool to root')['ansible.builtin.file']
        self.assertEqual((restrict['path'], restrict['mode']), ('/{{ proxmox_backup_pool }}', '0700'))

    def test_secret_asserts_require_0600_regular_files(self):
        that = task('Refuse missing or loose backup secrets')['ansible.builtin.assert']['that']
        good = dict(exists=True, isreg=True, islnk=False, mode='0600', uid=0)
        def allowed(**stat):
            templar = Templar(variables=defaults(item={'stat': dict(good, **stat)}))
            return all(templar.evaluate_expression(expr) for expr in that)
        self.assertTrue(allowed())
        for bad in [dict(exists=False), dict(isreg=False), dict(islnk=True), dict(mode='0644'), dict(mode='0640'), dict(uid=1000)]:
            with self.subTest(**bad):
                self.assertFalse(allowed(**bad))

    def test_health_fails_when_pool_missing(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, pool='')
            host.install(m, tmp)
            self.assertNotEqual(m.main(['health']), 0)
        self.assertIn(('https://hc.invalid/h', '/fail'), host.pings)
        self.assertNotIn(('https://hc.invalid/h', ''), host.pings)

    def test_health_stops_at_the_first_pool_problem(self):
        # On a suspended pool, zfs list and the pool-wide zpool status can block for good; report and stop.
        m = script()
        for kind in [dict(pool=''), dict(pool='SUSPENDED'), dict(disk=False)]:
            with self.subTest(**kind), tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                host = FakeHost(tmp, **kind)
                host.install(m, tmp)
                self.assertNotEqual(m.main(['health']), 0)
                self.assertIn(('https://hc.invalid/h', '/fail'), host.pings)
                self.assertFalse([c for c in host.calls if c[:2] in (['zfs', 'list'], ['zpool', 'status'])], host.calls)

    def test_health_on_a_healthy_pool_still_checks_replicas_and_all_pools(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, snapshot_age_s=9 * H)
            host.install(m, tmp)
            self.assertNotEqual(m.main(['health']), 0)
            self.assertTrue(any('replication is behind' in line for line in m.LOG), m.LOG)
            host.index('zpool', 'status', '-x')
            host.index('zfs', 'list')

    def test_an_unplugged_disk_fails_health_while_the_pool_still_reads_online(self):
        # An idle pool can stay ONLINE after the cable is pulled, until some I/O touches it.
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, disk=False)  # the fake zpool list still answers ONLINE
            host.install(m, tmp)
            self.assertNotEqual(m.main(['health']), 0)
            self.assertTrue(any(str(tmp / 'disk') in line and 'missing' in line for line in m.LOG), m.LOG)
            self.assertNotEqual(m.main(['backup']), 0)
            self.assertFalse([c for c in host.calls if c[0] in ('restic', 'mount', 'git')])
        self.assertEqual(json.loads(render('sources.json.j2', proxmox_backup_usb_disk_id='usb-Example_Disk_123-0:0'))['disk'],
                         '/dev/disk/by-id/usb-Example_Disk_123-0:0')

    def test_a_hung_health_run_is_stopped_before_the_next_one(self):
        # A blocked health run would otherwise hold off every hourly run for 23 h.
        drop_in = task('Bound the health check run')['ansible.builtin.copy']
        self.assertEqual(drop_in['dest'], '/etc/systemd/system/homelab-backup@health.service.d/timeout.conf')
        self.assertIn('[Service]\nTimeoutStartSec=10min\n', drop_in['content'])
        self.assertEqual(task('Bound the health check run')['notify'], 'Reload systemd')
        names = [t['name'] for t in tasks()]
        directory = task('Create the health check drop-in directory')['ansible.builtin.file']
        self.assertEqual((directory['path'], directory['state']), (str(Path(drop_in['dest']).parent), 'directory'))
        self.assertLess(names.index('Create the health check drop-in directory'), names.index('Bound the health check run'))

    def test_a_kernel_crash_record_stops_backups_until_it_is_moved_away(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp)
            host.install(m, tmp)
            record = tmp / 'pstore/1794277905'
            (record / '001').mkdir(parents=True)
            os.utime(record, (NOW - H, NOW - H))  # systemd-pstore archived it at boot, an hour ago
            self.assertNotEqual(m.main(['backup']), 0)
            self.assertTrue(any('1794277905' in line for line in m.LOG), m.LOG)
            self.assertNotEqual(m.main(['maint']), 0)
            self.assertNotEqual(m.main(['health']), 0)
            self.assertIn(('https://hc.invalid/b', '/fail'), host.pings)
            self.assertIn(('https://hc.invalid/h', '/fail'), host.pings)
            # Hours later health is back up, so it can alert on new problems, but backups still refuse.
            os.utime(record, (NOW - 4 * H, NOW - 4 * H))
            self.assertEqual(m.main(['health']), 0, m.LOG)
            self.assertNotEqual(m.main(['backup']), 0)
            self.assertFalse([c for c in host.calls if c[0] in ('restic', 'mount', 'git')])
            shutil.rmtree(record)
            self.assertEqual(m.main(['backup']), 0, m.LOG)

    def test_vzdump_storage_registers_only_when_mounted(self):
        # pvesm add activates the storage at once and fails while is_mountpoint's path is not mounted.
        name = 'Register the backup pool as vzdump storage'
        absent, present = {'stdout': '[{"storage": "local"}]'}, {'stdout': '[{"storage": "usbbk-vz"}]'}
        for mounted, definitions, expected in [({'rc': 0}, absent, True), ({'rc': 1}, absent, False),
                                               ({'rc': 0}, present, False)]:
            with self.subTest(mounted=mounted, definitions=definitions):
                self.assertEqual(runs(name, proxmox_backup_vz_mounted=mounted,
                                      proxmox_backup_storage_definitions=definitions), expected)
        check = task('Check that the vzdump dataset is mounted')['ansible.builtin.command']['argv']
        self.assertEqual(check, ['findmnt', '--noheadings', '--mountpoint', '/{{ proxmox_backup_pool }}/vz'])

    def test_a_hung_run_is_stopped_before_the_next_one_is_due(self):
        # Over NFSv4 a hung-but-connected server never times out a soft read; the unit has to bound the run.
        self.assertIn('TimeoutStartSec=23h', render('homelab-backup@.service.j2'))

    def test_ping_never_raises_or_logs_the_url(self):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / 'healthchecks.env'
            env.write_text('HC_BACKUP="https://hc.invalid/one"\nHC_MAINT=\'https://hc.invalid/two\'\n')
            self.assertEqual(m.read_env(env), {'HC_BACKUP': 'https://hc.invalid/one', 'HC_MAINT': 'https://hc.invalid/two'})
        # A URL without a scheme raises ValueError, whose message carries the whole secret URL.
        m.ping('hc.invalid/secret-uuid', '/start')
        self.assertTrue(m.LOG)
        self.assertNotIn('secret-uuid', '\n'.join(m.LOG))

    def test_playbook_targets_proxmox_hosts_and_k3s_excludes_it(self):
        plays = yaml.safe_load((ROOT / 'proxmox-backup.yml').read_text())
        self.assertEqual([(p['hosts'], [r['role'] for r in p['roles']]) for p in plays],
                         [('proxmox_hosts', ['proxmox_backup'])])
        self.assertNotIn('proxmox_backup', (ROOT / 'k3s.yml').read_text())
        ignored = yaml.safe_load((ROOT / '.github/workflows/deploy.yml').read_text())[True]['push']['paths-ignore']
        for path in ('roles/proxmox_backup/**', 'proxmox-backup.yml', '.github/workflows/proxmox-backup.yml',
                     'scripts/tests/test_proxmox_backup.py'):
            self.assertIn(path, ignored)
        own = yaml.safe_load((ROOT / '.github/workflows/proxmox-backup.yml').read_text())[True]['push']['paths']
        self.assertEqual(sorted(own), ['proxmox-backup.yml', 'roles/proxmox_backup/**'])

class HostSettingsTests(unittest.TestCase):
    CHANGE = 'Create or update the vzdump job'

    def vzdump_change(self, jobs):
        return evaluate(self.CHANGE, 'proxmox_backup_vzdump_change', proxmox_backup_vzdump_jobs={'stdout': json.dumps(jobs)})

    def test_live_vzdump_job_needs_no_change(self):
        self.assertEqual(self.vzdump_change([LIVE_JOB]), [])
        self.assertFalse(evaluate(self.CHANGE, task(self.CHANGE)['when'],
                                  proxmox_backup_vzdump_jobs={'stdout': json.dumps([LIVE_JOB])}))
        self.assertEqual(task(self.CHANGE)['ansible.builtin.command']['argv'], '{{ proxmox_backup_vzdump_change }}')

    def test_drifted_vzdump_job_sets_only_the_drifted_options(self):
        drifted = dict(LIVE_JOB, schedule='sat 01:00', **{'prune-backups': {'keep-last': '2'}})
        drifted.pop('enabled')
        self.assertEqual(self.vzdump_change([{'id': 'other'}, drifted]),
                         ['pvesh', 'set', '/cluster/backup/backup-f56bebaa-4912', '--schedule', 'sun 01:00',
                          '--prune-backups', 'keep-last=3'])

    def test_vzdump_job_disabled_by_hand_stays_disabled(self):
        self.assertEqual(self.vzdump_change([dict(LIVE_JOB, enabled=0)]), [])

    def test_prune_backups_compares_sorted_pairs(self):
        job = defaults()['proxmox_backup_vzdump_job']
        job = dict(job, options=dict(job['options'], **{'prune-backups': 'keep-weekly=2,keep-last=3'}))
        live = dict(LIVE_JOB, **{'prune-backups': {'keep-last': '3', 'keep-weekly': '2'}})
        change = evaluate(self.CHANGE, 'proxmox_backup_vzdump_change', proxmox_backup_vzdump_job=job,
                          proxmox_backup_vzdump_jobs={'stdout': json.dumps([live])})
        self.assertEqual(change, [])

    def test_absent_vzdump_job_refuses_to_duplicate_another_job(self):
        for other in ({'id': 'backup-old', 'type': 'vzdump', 'vmid': '300'},
                      {'id': 'backup-all', 'type': 'vzdump', 'all': 1},
                      {'id': 'backup-pool', 'type': 'vzdump', 'pool': 'k3s'}):
            with self.subTest(other=other['id']):
                with self.assertRaisesRegex(Exception, f"absent but .*{other['id']}"):
                    self.vzdump_change([other])
        self.assertEqual(self.vzdump_change([{'id': 'backup-k3s', 'type': 'vzdump', 'vmid': '201,202'}])[:2],
                         ['pvesh', 'create'])

    def test_absent_vzdump_job_is_created_with_a_literal_notes_template(self):
        argv = self.vzdump_change([])
        self.assertEqual(argv[:5], ['pvesh', 'create', '/cluster/backup', '--id', 'backup-f56bebaa-4912'])
        options = dict(zip(argv[5::2], argv[6::2]))
        self.assertEqual(options, {'--schedule': 'sun 01:00', '--vmid': '100,300', '--storage': 'usbbk-vz',
                                   '--mode': 'snapshot', '--compress': '0', '--prune-backups': 'keep-last=3',
                                   '--enabled': '1', '--notification-mode': 'notification-system',
                                   '--notes-template': '{{guestname}}'})

    def test_a_job_created_while_the_role_is_off_starts_disabled(self):
        argv = evaluate(self.CHANGE, 'proxmox_backup_vzdump_change', proxmox_backup_enabled=False,
                        proxmox_backup_vzdump_jobs={'stdout': '[]'})
        self.assertEqual(dict(zip(argv[5::2], argv[6::2]))['--enabled'], '0')

    def test_quota_is_set_only_when_it_differs(self):
        name = 'Cap the local storage dataset'
        for live, expected in [('161061273600\n', False), ('107374182400\n', True), ('0\n', True)]:
            with self.subTest(live=live):
                self.assertEqual(runs(name, proxmox_backup_vz_quota_live={'stdout': live}), expected)
        self.assertEqual(task(name)['ansible.builtin.command']['argv'],
                         ['zfs', 'set', 'quota={{ proxmox_backup_vz_quota }}', '{{ proxmox_backup_vz_dataset }}'])

    def test_reads_run_in_check_mode(self):
        for name in ('Read the local storage quota', 'Read the vzdump jobs',
                     'Read the TrueNAS backup settings through the VM 100 guest agent'):
            with self.subTest(name=name):
                self.assertIs(task(name)['check_mode'], False)
                self.assertIs(task(name)['changed_when'], False)

    def truenas_drift(self, reads):
        return evaluate('Refuse TrueNAS backup settings drift', 'proxmox_backup_truenas_drift',
                        proxmox_backup_truenas_reads=reads)

    def test_truenas_check_passes_on_the_live_settings(self):
        self.assertEqual(self.truenas_drift(guest_reads(truenas_live())), [])

    def test_truenas_homelab_ws_share_turned_rw_or_widened_is_drift(self):
        live = truenas_live()
        live['sharing.nfs.query'][4]['ro'] = False
        live['sharing.nfs.query'].append(dict(live['sharing.nfs.query'][3], networks=['10.9.9.0/24']))
        self.assertEqual(self.truenas_drift(guest_reads(live)), [
            'sharing.nfs.query path=/mnt/main/homelab-ws: expected 2 matching, found 3',
            "sharing.nfs.query path=/mnt/main/homelab-ws networks=['10.9.9.20/32']: ro expected True, actual False"])

    def test_truenas_drift_names_object_field_expected_and_actual(self):
        live = truenas_live()
        live['replication.query'][0]['lifetime_value'] = 1
        live['sharing.nfs.query'][1]['ro'] = False
        live['pool.snapshottask.query'][3]['schedule']['hour'] = '3'
        live['nfs.config']['bindip'] = ['10.9.8.30']
        problems = self.truenas_drift(guest_reads(live))
        self.assertEqual(problems, [
            'replication.query name=apps to pve usbbk: lifetime_value expected 2, actual 1',
            'pool.snapshottask.query dataset=main/immich: schedule.hour expected 3,9,15,21, actual 3',
            "sharing.nfs.query path=/mnt/main/immich networks=['10.9.9.20/32']: ro expected True, actual False",
            "nfs.config: bindip expected to contain 10.9.9.30, actual ['10.9.8.30']"])
        self.assertIn('TrueNAS UI', task('Refuse TrueNAS backup settings drift')['ansible.builtin.fail']['msg'])

    def test_truenas_missing_object_or_failed_guest_exec_is_drift(self):
        live = truenas_live()
        live['pool.snapshottask.query'].pop()
        self.assertIn('pool.snapshottask.query dataset=main/immich: expected 1 matching, found 0',
                      self.truenas_drift(guest_reads(live)))
        stopped = self.truenas_drift(guest_reads(truenas_live(), rc=2))
        self.assertEqual(len(stopped), 4)
        self.assertTrue(all('rc 2' in p and 'VM 100 not running' in p for p in stopped), stopped)
        self.assertTrue(all('midclt exited 1' in p for p in self.truenas_drift(guest_reads(truenas_live(), exitcode=1))))

    def test_truenas_queries_select_fields_and_never_the_ssh_credentials(self):
        name = 'Read the TrueNAS backup settings through the VM 100 guest agent'
        self.assertIs(task(name)['no_log'], True)
        expected = defaults()['proxmox_backup_truenas_expected']
        for method, entries in expected.items():
            argv = evaluate(name, task(name)['ansible.builtin.command']['argv'], item={'key': method, 'value': entries})
            self.assertEqual(argv[:7] + argv[7:10], ['qm', 'guest', 'exec', '100', '--timeout', '60', '--',
                                                      'midclt', 'call', method])
            if method == 'nfs.config':
                self.assertEqual(len(argv), 10)
                continue
            self.assertEqual(argv[10], '[]')
            select = json.loads(argv[11])['select']
            self.assertNotIn('ssh_credentials', select)
            self.assertTrue({'name', 'lifetime_value', 'dataset', 'path', 'networks', 'ro'} & set(select))
            if method == 'replication.query':
                self.assertIn('ssh_credentials.name', select)

    def test_truenas_check_is_skipped_by_the_kill_switch(self):
        for name in ('Read the TrueNAS backup settings through the VM 100 guest agent',
                     'Refuse TrueNAS backup settings drift'):
            with self.subTest(name=name):
                # The drift expression is never evaluated, so a down TrueNAS cannot block the kill-switch deploy.
                self.assertFalse(runs(name, proxmox_backup_enabled=False, proxmox_backup_truenas_reads=None))

    def test_truenas_read_and_workflow_have_timeouts(self):
        self.assertEqual(task('Read the TrueNAS backup settings through the VM 100 guest agent')['timeout'], 120)
        workflow = yaml.safe_load((ROOT / '.github/workflows/proxmox-backup.yml').read_text())
        self.assertEqual(workflow['jobs']['deploy-proxmox-backup']['timeout-minutes'], 30)

    def test_truenas_call_allows_only_reads_and_ascii(self):
        call = script_filters().truenas_call
        self.assertEqual(call('nfs.config', {}), ['midclt', 'call', 'nfs.config'])
        for method in ('nfs.update', 'pool.dataset.delete', 'replication.run', 'nfs.config.update'):
            with self.subTest(method=method), self.assertRaisesRegex(ValueError, 'only'):
                call(method, [])
        with self.assertRaisesRegex(ValueError, 'ASCII'):
            call('sh\u00e4ring.nfs.query', [{'match': {'path': '/x'}, 'fields': {}}])
        with self.assertRaisesRegex(ValueError, 'ssh_credentials'):
            call('replication.query', [{'match': {'name': 'x'}, 'fields': {'ssh_credentials': {'name': 'x'}}}])
        with self.assertRaisesRegex(ValueError, 'ssh_credentials'):
            call('replication.query', [{'match': {'name': 'x'}, 'fields': {'ssh_credentials.attributes': {}}}])

    def test_truenas_wrong_shape_is_drift_not_a_crash(self):
        live = truenas_live()
        live['sharing.nfs.query'] = {'path': '/mnt/main/immich'}
        live['nfs.config'] = ['10.9.8.30']
        live['pool.snapshottask.query'] = ['apps/pv']
        problems = self.truenas_drift(guest_reads(live))
        self.assertEqual(len(problems), 3, problems)
        self.assertIn('pool.snapshottask.query: AttributeError', problems[0])
        self.assertIn('sharing.nfs.query: ValueError: expected a JSON list, got dict', problems[1])
        self.assertIn('nfs.config: ValueError: expected a JSON dict, got list', problems[2])

    def test_truenas_full_schedule_hosts_and_extra_share_are_drift(self):
        live = truenas_live()
        live['pool.snapshottask.query'][0]['schedule']['dow'] = '1'
        live['sharing.nfs.query'][0]['hosts'] = ['10.9.8.50']
        live['sharing.nfs.query'][1]['maproot_user'] = 'root'
        live['replication.query'][0]['ssh_credentials']['name'] = 'other'
        live['sharing.nfs.query'].append(dict(live['sharing.nfs.query'][1], networks=['10.9.9.0/24']))
        self.assertEqual(self.truenas_drift(guest_reads(live)), [
            'replication.query name=apps to pve usbbk: ssh_credentials.name expected pve-tnrepl, actual other',
            'pool.snapshottask.query dataset=apps/pv: schedule.dow expected *, actual 1',
            'sharing.nfs.query path=/mnt/main/immich: expected 2 matching, found 3',
            "sharing.nfs.query path=/mnt/main/immich networks=['10.9.8.0/24']: hosts expected [], actual ['10.9.8.50']",
            "sharing.nfs.query path=/mnt/main/immich networks=['10.9.9.20/32']: maproot_user expected None, actual root"])

    def test_truenas_null_and_missing_differ(self):
        live = truenas_live()
        del live['sharing.nfs.query'][0]['maproot_group']
        live['sharing.nfs.query'][1]['mapall_user'] = None
        self.assertEqual(self.truenas_drift(guest_reads(live)), [
            "sharing.nfs.query path=/mnt/main/immich networks=['10.9.8.0/24']: maproot_group expected None, "
            'actual <missing>',
            "sharing.nfs.query path=/mnt/main/immich networks=['10.9.9.20/32']: mapall_user expected media, "
            'actual None'])

class MetricsTests(unittest.TestCase):
    """Textfile metrics for the apps pve alerts: crash records and the last success per mode."""
    def setUp(self):
        self.m = script()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.m.TEXTFILE, self.m.PSTORE = self.tmp / 'textfile', self.tmp / 'pstore'
        self.m.TEXTFILE.mkdir()
        self.m.LOG.clear()

    def read(self, name):
        return (self.m.TEXTFILE / name).read_text()

    def test_success_writes_mode_timestamp(self):
        self.m.write_metrics('backup', [], NOW)
        text = self.read('homelab-backup-backup.prom')
        self.assertIn('homelab_backup_last_success_timestamp_seconds{mode="backup"} 1800000000\n', text)
        self.assertIn('# HELP homelab_backup_last_success_timestamp_seconds ', text)
        self.assertIn('# TYPE homelab_backup_last_success_timestamp_seconds gauge\n', text)

    def test_failed_run_keeps_old_success_file(self):
        self.m.write_metrics('backup', [], NOW)
        before = self.read('homelab-backup-backup.prom')
        self.m.write_metrics('backup', ['Refused: x'], NOW + H)
        self.assertEqual(self.read('homelab-backup-backup.prom'), before)

    def test_crash_count_ignores_age(self):
        self.m.write_metrics('health', [], NOW)
        self.assertIn('homelab_backup_crash_records 0\n', self.read('homelab-backup-crash.prom'))
        for name, age in (('1797468000', 30 * 24 * H), ('1797468002', 0)):
            (self.m.PSTORE / name).mkdir(parents=True)
            os.utime(self.m.PSTORE / name, (NOW - age, NOW - age))
        self.m.write_metrics('health', ['kernel crash record'], NOW)
        text = self.read('homelab-backup-crash.prom')
        self.assertIn('# TYPE homelab_backup_crash_records gauge\n', text)
        self.assertIn('homelab_backup_crash_records 2\n', text)
        self.m.write_metrics('backup', [], NOW)
        self.assertIn('homelab_backup_crash_records 2\n', self.read('homelab-backup-crash.prom'))

    def test_metrics_write_is_atomic(self):
        self.m.write_metrics('maint', [], NOW)
        self.m.write_metrics('maint', ['x'], NOW)
        self.assertEqual(sorted(p.name for p in self.m.TEXTFILE.iterdir()),
                         ['homelab-backup-crash.prom', 'homelab-backup-maint.prom'])
        self.assertEqual({oct(p.stat().st_mode & 0o777) for p in self.m.TEXTFILE.iterdir()}, {'0o644'})

    def test_unreadable_pstore_is_logged_not_raised(self):
        # The spec: a metrics failure never stops the run (an escape here would skip the healthchecks.io ping).
        self.m.PSTORE.mkdir()
        os.chmod(self.m.PSTORE, 0)
        self.addCleanup(os.chmod, self.m.PSTORE, 0o755)
        self.m.write_metrics('health', [], NOW)
        self.assertIn('metrics write failed: PermissionError', self.m.LOG)

    def test_metrics_dir_missing_is_logged_not_a_problem(self):
        host = FakeHost(self.tmp)
        host.install(self.m, self.tmp)
        self.m.TEXTFILE = self.tmp / 'no-exporter'
        self.m.health = lambda cfg: []
        self.assertEqual(self.m.main(['health']), 0, self.m.LOG)
        self.assertIn('metrics write failed: FileNotFoundError', self.m.LOG)
        self.assertFalse(self.m.TEXTFILE.exists())

    def test_main_calls_write_metrics_after_chown_problems(self):
        host = FakeHost(self.tmp)
        host.install(self.m, self.tmp)
        def health(cfg):
            self.m.CHOWN_PROBLEMS.append('chown of /x failed (1): denied')
            return []
        self.m.health = health
        self.assertEqual(self.m.main(['health']), 1)
        self.assertFalse((self.m.TEXTFILE / 'homelab-backup-health.prom').exists())
        self.assertIn('homelab_backup_crash_records 0\n', self.read('homelab-backup-crash.prom'))
        self.m.health = lambda cfg: []
        self.assertEqual(self.m.main(['health']), 0, self.m.LOG)
        self.assertIn('{mode="health"} 1800000000', self.read('homelab-backup-health.prom'))


class GuestHealthTests(unittest.TestCase):
    GUESTS = [(100, 'truenas', 'running', ['onboot: 1']),
              (101, 'storage-01', 'stopped', ['name: storage-01', 'onboot: 1', 'startup: order=2,up=30']),
              (200, 'kube-master-01', 'stopped', ['onboot: 1', 'lock: backup']),
              (300, 'runner', 'stopped', ['name: runner']),
              (900, 'packer-base-debian-13.8.0-20261129130930', 'stopped', ['onboot: 1', 'template: 1'])]

    def health(self, guests, autostart_state='dead', **kind):
        m = script()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            host = FakeHost(tmp, **kind)
            host.guests, host.autostart_state = guests, autostart_state
            host.install(m, tmp)
            return m.main(['health']), [line[9:] for line in m.LOG if line.startswith('PROBLEM: ')], host, list(m.LOG)

    def test_a_stopped_onboot_guest_is_a_problem_and_a_locked_one_too(self):
        rc, problems, host, _ = self.health(self.GUESTS)
        self.assertEqual(rc, 1)
        self.assertEqual(problems, ['guest 101 (storage-01) has onboot set and is stopped',
                                    'guest 200 (kube-master-01) has onboot set and is stopped'])
        self.assertIn(('https://hc.invalid/h', '/fail'), host.pings)
        # One config read per guest that is not running; never one for a running guest.
        self.assertEqual([c[2] for c in host.calls if c[:2] == ['qm', 'config']], ['101', '200', '300', '900'])

    def test_stopped_guests_without_onboot_and_templates_are_quiet(self):
        rc, problems, host, _ = self.health([g for g in self.GUESTS if g[0] in (100, 300, 900)])
        self.assertEqual((rc, problems), (0, []))
        self.assertIn(('https://hc.invalid/h', ''), host.pings)

    def test_the_guest_check_waits_while_the_boot_time_auto_start_still_runs(self):
        rc, problems, host, log = self.health(self.GUESTS, autostart_state='running')
        self.assertEqual((rc, problems), (0, []))
        self.assertIn('guest auto-start still waiting: guest check skipped', log)
        self.assertEqual(host.calls[0], ['systemctl', 'show', '-p', 'SubState', '--value',
                                         'homelab-guest-autostart.service'])
        self.assertFalse([c for c in host.calls if c[0] == 'qm'])
        for state in ('exited', 'failed', 'dead'):  # the unit is done, or never ran: the check is on
            with self.subTest(state=state):
                self.assertEqual(self.health(self.GUESTS, autostart_state=state)[0], 1)

    def test_a_failed_guest_list_is_a_problem(self):
        rc, problems, _, _ = self.health(None)
        self.assertEqual(rc, 1)
        self.assertEqual(problems, ['guest check failed: ipcc_send_rec[1] failed: Connection refused'])

    def test_a_stopped_guest_is_still_reported_when_the_backup_pool_is_down(self):
        rc, problems, host, _ = self.health(self.GUESTS, pool='')
        self.assertEqual(rc, 1)
        self.assertEqual(problems[:2], ['guest 101 (storage-01) has onboot set and is stopped',
                                        'guest 200 (kube-master-01) has onboot set and is stopped'])
        self.assertEqual(len(problems), 3)  # and the pool problem after them
        self.assertFalse([c for c in host.calls if c[:2] in (['zfs', 'list'], ['zpool', 'status'])], host.calls)


if __name__ == '__main__':
    unittest.main()
