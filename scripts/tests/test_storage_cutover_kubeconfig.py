"""storage_cutover_kubeconfig.py against a fake cluster, and its place in deploy.yml (ADR 0017 D23)."""
import contextlib
import datetime
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import storage_cutover_kubeconfig as kc  # noqa: E402

NOW = datetime.datetime(2026, 11, 30, tzinfo=datetime.timezone.utc)
TOKEN = 'fixture-token-must-not-print'
IDENTITY = 'system:serviceaccount:democratic-csi:storage-cutover'


class FakeCluster:
    def __init__(self, missing=0, lifetime=datetime.timedelta(days=365), identity=IDENTITY, flaky=0, error=None):
        self.missing, self.lifetime, self.identity, self.requested = missing, lifetime, identity, None
        self.flaky, self.error = flaky, error

    def service_account_exists(self):
        if self.flaky:
            self.flaky -= 1
            raise ConnectionError('API not answering')
        self.missing -= 1
        return self.missing < 0

    def request_token(self, seconds):
        self.requested = seconds
        if self.error:
            raise self.error
        return TOKEN, NOW + self.lifetime

    def whoami(self, token):
        assert token == TOKEN
        return self.identity


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def admin(clusters=1):
    return {'apiVersion': 'v1', 'kind': 'Config',
            'clusters': [{'name': f'default{i}', 'cluster': {'server': 'https://10.9.9.99:6443',
                                                             'certificate-authority-data': 'Q0E='}}
                         for i in range(clusters)],
            'users': [{'name': 'default', 'user': {'client-key-data': 'adminkey'}}]}


class Script(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.d = Path(d.name)
        self.private = self.d / 'private'
        self.private.mkdir(mode=0o700)
        self.private.chmod(0o700)
        self.out = self.private / 'storage-cutover.kubeconfig'
        self.admin = self.d / 'admin'
        self.admin.write_text(yaml.safe_dump(admin()))

    def run_it(self, cluster, *extra):
        clock, out, err = Clock(), io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = kc.main(['--admin-kubeconfig', str(self.admin), '--out', str(self.out), *extra],
                         cluster=cluster, clock=clock, sleep=clock.sleep, now=lambda: NOW)
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.assertNotIn('adminkey', out.getvalue() + err.getvalue())
        return rc, out.getvalue(), err.getvalue(), clock

    def refused(self, cluster, *extra):
        rc, out, _, _ = self.run_it(cluster, *extra)
        self.assertNotEqual(rc, 0)
        self.assertIn('::warning::', out)
        return out

    def test_writes_a_scoped_kubeconfig_from_the_admin_one(self):
        cluster = FakeCluster()
        rc, out, _, _ = self.run_it(cluster)
        self.assertEqual(rc, 0)
        self.assertEqual(cluster.requested, 31536000)
        config = yaml.safe_load(self.out.read_text())
        self.assertEqual(config['current-context'], 'cutover')
        self.assertEqual(config['clusters'], [{'name': 'homelab', 'cluster': {
            'server': 'https://10.9.9.99:6443', 'certificate-authority-data': 'Q0E='}}])
        self.assertEqual(config['users'], [{'name': 'storage-cutover', 'user': {'token': TOKEN}}])
        self.assertEqual(config['contexts'], [{'name': 'cutover', 'context': {
            'cluster': 'homelab', 'user': 'storage-cutover'}}])
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in self.private.iterdir()), [self.out.name])
        self.assertIn('2027-11-30', out)

    def test_waits_for_argocd_to_create_the_service_account(self):
        rc, _, _, clock = self.run_it(FakeCluster(missing=3))
        self.assertEqual(rc, 0)
        self.assertEqual(clock.t, 45)

    def test_gives_up_after_the_wait_and_keeps_the_old_file(self):
        self.out.write_text('old')
        self.out.chmod(0o600)
        self.refused(FakeCluster(missing=10**6), '--wait', '60')
        self.assertEqual(self.out.read_text(), 'old')

    def test_rides_out_transient_api_errors_while_waiting(self):
        rc, _, _, clock = self.run_it(FakeCluster(flaky=2))
        self.assertEqual(rc, 0)
        self.assertEqual(clock.t, 30)

    def test_names_the_last_api_error_when_the_wait_runs_out(self):
        out = self.refused(FakeCluster(flaky=10**6), '--wait', '60')
        self.assertIn('ConnectionError', out)

    def test_api_errors_print_only_class_status_and_reason(self):
        class ApiException(Exception):
            status, reason = 500, 'Internal Server Error'

            def __str__(self):
                return f'response body echoing {TOKEN}'

        out = self.refused(FakeCluster(error=ApiException()))
        self.assertIn('ApiException 500 Internal Server Error', out)
        self.assertFalse(self.out.exists())

    def test_refuses_a_short_token(self):
        self.refused(FakeCluster(lifetime=datetime.timedelta(days=29)))
        self.assertFalse(self.out.exists())

    def test_refuses_a_token_for_another_identity(self):
        self.refused(FakeCluster(identity='system:serviceaccount:kube-system:default'))
        self.assertFalse(self.out.exists())

    def test_refuses_more_than_one_admin_cluster(self):
        self.admin.write_text(yaml.safe_dump(admin(clusters=2)))
        self.refused(FakeCluster())

    def test_refuses_a_loose_output_directory(self):
        self.private.chmod(0o750)
        self.refused(FakeCluster())
        self.assertFalse(self.out.exists())

    def test_accepts_a_setgid_owner_only_directory(self):
        self.private.chmod(0o2700)
        if self.private.stat().st_mode & 0o7777 != 0o2700:
            self.skipTest('filesystem drops setgid for this user')
        self.assertEqual(self.run_it(FakeCluster())[0], 0)

    def test_refuses_a_symlinked_output_directory(self):
        link = self.d / 'link'
        link.symlink_to(self.private)
        self.out = link / 'storage-cutover.kubeconfig'
        self.refused(FakeCluster())
        self.assertFalse((self.private / 'storage-cutover.kubeconfig').exists())

    def test_refuses_a_symlinked_output_file(self):
        target = self.d / 'elsewhere'
        target.write_text('x')
        self.out.symlink_to(target)
        self.refused(FakeCluster())
        self.assertEqual(target.read_text(), 'x')


JOB = 'storage-cutover-kubeconfig'


class Workflow(unittest.TestCase):
    def jobs(self):
        return yaml.safe_load((ROOT / '.github/workflows/deploy.yml').read_text())['jobs']

    def test_runs_in_its_own_job_after_provision_and_never_delays_the_handoff(self):
        jobs = self.jobs()
        job = jobs[JOB]
        self.assertEqual(job['needs'], 'provision')
        self.assertIs(job.get('continue-on-error'), True)
        self.assertIn('timeout-minutes', job)
        self.assertEqual(job['runs-on'], 'self-hosted')
        self.assertIn('/var/lib/homelab-maintenance:/maintenance', job['container']['volumes'])
        self.assertNotIn(JOB, str(jobs['handoff'].get('needs')))
        self.assertNotIn('storage_cutover_kubeconfig', str(jobs['provision']))

    def test_rebuilds_the_admin_kubeconfig_from_the_handoff_ciphertext_and_removes_it(self):
        steps = self.jobs()[JOB]['steps']
        names = [s.get('name') for s in steps]
        download = next(s for s in steps if str(s.get('uses', '')).startswith('actions/download-artifact'))
        self.assertEqual(download['with']['name'], 'kubeconfig-handoff')
        decrypt = next(s for s in steps if 'openssl enc -d' in s.get('run', ''))
        self.assertIn('umask 077', decrypt['run'])
        self.assertIn("grep -qx 'kind: Config'", decrypt['run'])
        refresh = next(s for s in steps if 'scripts/storage_cutover_kubeconfig.py' in s.get('run', ''))
        self.assertLess(names.index(decrypt['name']), names.index(refresh['name']))
        last = steps[-1]
        self.assertEqual(last.get('if'), 'always()')
        for f in ('~/.kube/config', 'handoff.enc'):
            self.assertIn(f, last['run'])


if __name__ == '__main__':
    unittest.main()
