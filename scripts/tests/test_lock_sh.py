"""Run scripts/lock.sh as a real process against a temp root that mirrors /var/lib/homelab-maintenance."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
INSTANCE = '0b5e1c2a-7d3f-4e8a-9c61-2f4d8e7a1b90'  # fixture, not VM300
OWNER = 'claude-code/storage-restore/2026-11-23T10:00:00Z'
OPERATION = 'storage-cutover:storage-restore'
# Wraps the real helper: refuses (99) if the nonce is in argv or python runs without -I.
ARGV_HELPER = '''import json,os,subprocess,sys;from pathlib import Path
nonce=os.environ.get("MAINTENANCE_NONCE","")
if not sys.flags.isolated or (nonce and any(nonce in a for a in sys.argv)):
    sys.exit(99)
real=str(Path(__file__).parent/"real_lock.py")
sys.exit(subprocess.run([sys.executable,"-I",real]+sys.argv[1:]).returncode)
'''


@unittest.skipIf(os.geteuid() == 0, 'as root the script ignores the test root; never run it against the real one')
class LockShTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'maintenance'
        (self.root / 'bin').mkdir(parents=True)
        (self.root / 'runner-instance').write_text(INSTANCE + '\n')
        for name in ('lock.sh', 'maintenance_lock.py'):
            shutil.copy(SCRIPTS / name, self.root / 'bin')
        self.env = {'PATH': os.environ['PATH'], 'LOCK_SH_TEST_ROOT': str(self.root)}

    def run_sh(self, *args, shell=('sh',), env=None):
        result = subprocess.run([*shell, str(self.root / 'bin/lock.sh'), *args], env=env or self.env,
                                capture_output=True, text=True, timeout=30)
        record = self.root / 'operation.json'
        if record.exists():
            nonce = json.loads(record.read_text()).get('nonce')
            if nonce:
                self.assertNotIn(nonce, result.stdout + result.stderr)
        return result

    def record(self):
        return json.loads((self.root / 'operation.json').read_text())

    def test_acquire_prints_the_runbook_line_and_keeps_no_nonce_file(self):
        got = self.run_sh('acquire', 'storage-restore', OWNER)
        self.assertEqual(got.returncode, 0, got.stderr)
        record = self.record()
        self.assertEqual(got.stdout, '%s %s %s\n' % (OPERATION, OWNER, record['created_at']))
        self.assertEqual((record['operation'], record['owner'], record['stage']), (OPERATION, OWNER, 'acquired'))
        self.assertRegex(record['nonce'], r'^[0-9a-f]{64}$')
        left = sorted(p.name for p in self.root.rglob('*') if p.is_file())
        self.assertEqual(left, ['execution.guard', 'guard', 'lock.sh', 'maintenance_lock.py', 'operation.json',
                                'runner-instance'])

    def test_second_acquire_is_refused_silently(self):
        self.run_sh('acquire', 'storage-restore', OWNER)
        before = (self.root / 'operation.json').read_bytes()
        got = self.run_sh('acquire', 'storage-fsck-x', 'claude-code/storage-fsck-x/1')
        self.assertEqual((got.returncode, got.stdout, got.stderr), (1, '', ''))
        self.assertEqual((self.root / 'operation.json').read_bytes(), before)

    def test_release_prints_released(self):
        self.run_sh('acquire', 'a:b', 'claude-code/storage-cutover-a/1')  # the D14 pair form
        self.assertEqual(self.record()['operation'], 'storage-cutover:a:b')
        got = self.run_sh('release', 'a:b', 'claude-code/storage-cutover-a/1')
        self.assertEqual((got.returncode, got.stdout), (0, 'released\n'), got.stderr)
        self.assertFalse((self.root / 'operation.json').exists())

    def test_release_needs_the_exact_owner_and_operation(self):
        self.run_sh('acquire', 'storage-restore', OWNER)
        before = (self.root / 'operation.json').read_bytes()
        for args in (('release', 'storage-restore', OWNER + '0'), ('release', 'storage-upgrade', OWNER),
                     ('release', 'storage-restore', '')):
            with self.subTest(args=args):
                got = self.run_sh(*args)
                self.assertNotEqual(got.returncode, 0)
                self.assertNotIn('released', got.stdout)
                self.assertEqual((self.root / 'operation.json').read_bytes(), before)

    def test_release_never_takes_a_ci_lock(self):
        ci = 'Starktastic-Homelab/ansible/1/1'
        for operation in ('ansible-deploy', 'terraform-storage-normal'):
            with self.subTest(operation=operation):
                record = {'created_at': '2026-11-06T01:30:00.000000+00:00', 'instance': INSTANCE, 'nonce': 'ab' * 32,
                          'operation': operation, 'owner': ci, 'schema': 1, 'stage': 'acquired'}
                (self.root / 'operation.json').write_text(json.dumps(record, sort_keys=True) + '\n')
                before = (self.root / 'operation.json').read_bytes()
                got = self.run_sh('release', operation, ci)
                self.assertNotEqual(got.returncode, 0)
                self.assertEqual((self.root / 'operation.json').read_bytes(), before)

    def test_release_without_a_record(self):
        got = self.run_sh('release', 'storage-restore', OWNER)
        self.assertNotEqual(got.returncode, 0)
        self.assertNotIn('released', got.stdout)

    def test_usage(self):
        for args in ((), ('acquire', 'x'), ('acquire', 'x', OWNER, 'y'), ('nuke', 'x', OWNER), ('acquire', '', OWNER),
                     ('acquire', '../x', OWNER), ('acquire', 'X', OWNER), ('release', 'a b', OWNER)):
            with self.subTest(args=args):
                got = self.run_sh(*args)
                self.assertEqual(got.returncode, 2, got.stderr)
                self.assertIn('usage: lock.sh acquire|release <op-suffix> <owner>', got.stderr)
                self.assertFalse((self.root / 'operation.json').exists())

    def test_xtrace_never_prints_the_nonce(self):
        got = self.run_sh('acquire', 'storage-restore', OWNER, shell=('sh', '-x'))  # run_sh asserts no nonce
        self.assertEqual(got.returncode, 0, got.stderr)
        nonce = self.record()['nonce']
        got = self.run_sh('release', 'storage-restore', OWNER, shell=('sh', '-x'))
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertNotIn(nonce, got.stdout + got.stderr)

    def test_nonce_never_in_argv_and_python_isolated(self):
        (self.root / 'bin/maintenance_lock.py').rename(self.root / 'bin/real_lock.py')
        (self.root / 'bin/maintenance_lock.py').write_text(ARGV_HELPER)
        self.assertEqual(self.run_sh('acquire', 'storage-restore', OWNER).returncode, 0)
        self.assertEqual(self.run_sh('release', 'storage-restore', OWNER).stdout, 'released\n')

    def test_not_root_without_the_test_root_refuses(self):
        got = self.run_sh('acquire', 'storage-restore', OWNER, env={'PATH': os.environ['PATH']})
        self.assertNotEqual(got.returncode, 0)
        self.assertIn('not root', got.stderr)


class LockShSourceTests(unittest.TestCase):
    def test_production_values_match_their_sources(self):
        script = (SCRIPTS / 'lock.sh').read_text()
        defaults = (REPO / 'roles/maintenance_runner/defaults/main.yml').read_text()
        root = re.search(r'^maintenance_runner_root: (\S+)$', defaults, re.M).group(1)
        self.assertIn('\nroot=%s\n' % root, script)
        self.assertEqual(script.count('LOCK_SH_TEST_'), 1)
        # D51: storage.yml adopts exactly what `lock.sh acquire storage-restore <owner>` writes.
        adopt = (REPO / '.github/workflows/storage.yml').read_text()
        self.assertIn("record.get('operation') != '%s'" % OPERATION, adopt)
        self.assertIn("re.fullmatch(r'claude-code/storage-restore/[0-9TZ:-]+', owner)", adopt)
        self.assertRegex(OWNER, r'^claude-code/storage-restore/[0-9TZ:-]+$')
        self.assertIn('--operation "storage-cutover:$2"', script)


if __name__ == '__main__':
    unittest.main()
