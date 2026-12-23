"""Execute the workflow's lock and playbook shell steps with a harmless fixture."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import yaml
ROOT=Path(__file__).resolve().parents[2]

class DeployLockTests(unittest.TestCase):
    def test_manual_and_automatic_deploy_have_no_unlocked_path(self):
        job=yaml.safe_load((ROOT/'.github/workflows/deploy.yml').read_text())['jobs']['provision']
        self.assertIn('/var/lib/homelab-maintenance:/maintenance',job['container']['volumes'])
        steps=job['steps']
        acquire=next(x for x in steps if x.get('name')=='Acquire external maintenance ownership')
        play=next(x for x in steps if x.get('name')=='Run K3s Playbook')
        release=next(x for x in steps if x.get('name')=='Release ownership after successful configuration')
        self.assertLess(steps.index(acquire),steps.index(play));self.assertLess(steps.index(play),steps.index(release))
        self.assertNotIn('if',acquire);self.assertNotIn('if',release)
        with tempfile.TemporaryDirectory() as d:
            d=Path(d);lock=d/'lock';lock.mkdir();(lock/'runner-instance').write_text('fixture')
            executable=d/'ansible-playbook';executable.write_text('#!/bin/sh\nexit "${FIXTURE_EXIT:-0}"\n');executable.chmod(0o700)
            env=dict(os.environ,HOMELAB_RUNNER_INSTANCE='fixture',MAINTENANCE_OWNER='ansible/test/1',
                     GITHUB_ENV=str(d/'env'),PATH=str(d)+':'+os.environ['PATH'])
            def run(step):
                script=step['run'].replace('python3 maintenance-helper/scripts/maintenance_lock.py',
                    sys.executable+' '+str(ROOT/'scripts/maintenance_lock.py'))
                script=script.replace('acquire --operation','acquire --root '+str(lock)+' --operation')
                script=script.replace('maintenance_lock.py verify','maintenance_lock.py verify --root '+str(lock))
                script=script.replace('maintenance_lock.py release','maintenance_lock.py release --root '+str(lock))
                return subprocess.run(['bash','-e','-c',script],env=env,capture_output=True)
            self.assertNotEqual(run(play).returncode,0)
            self.assertEqual(run(acquire).returncode,0)
            env['MAINTENANCE_NONCE']=(d/'env').read_text().strip().split('=',1)[1]
            env['FIXTURE_EXIT']='1';self.assertNotEqual(run(play).returncode,0)
            self.assertTrue((lock/'operation.json').exists())
            env['FIXTURE_EXIT']='0';self.assertEqual(run(play).returncode,0)
            self.assertEqual(run(release).returncode,0)
            self.assertFalse((lock/'operation.json').exists())

class DeployTriggerTests(unittest.TestCase):
    def test_docs_only_push_deploys_nothing_and_pull_requests_still_validate_docs(self):
        on=lambda name:yaml.safe_load((ROOT/'.github/workflows'/name).read_text())[True]
        ignored=on('deploy.yml')['push']['paths-ignore']
        for path in ('**/*.md','docs/**'):self.assertIn(path,ignored)
        # Only docs: never a pattern that matches a playbook, role, inventory or script.
        for path in ('k3s.yml','roles/k3s_common/**','inventory/**','scripts/**','**'):self.assertNotIn(path,ignored)
        for path in ('**/*.md','docs/**'):self.assertNotIn(path,on('validate.yml')['pull_request'].get('paths-ignore',[]))

INSTALL='Install the lock tools on the runner host'
TOOLS=('lock.sh','maintenance_lock.py')

class LockToolsInstallTests(unittest.TestCase):
    """deploy.yml copies lock.sh and its helper to /var/lib/homelab-maintenance/bin on VM300 (mounted as /maintenance)."""
    def steps(self):
        return yaml.safe_load((ROOT/'.github/workflows/deploy.yml').read_text())['jobs']['provision']['steps']

    def test_install_step_sits_right_before_acquire_and_is_never_skipped(self):
        steps=self.steps();names=[x.get('name') for x in steps]
        install=names.index(INSTALL)
        # Before Acquire: a failed copy can never keep the lock. After the helper checkout: both files are main's.
        self.assertEqual(names[install+1],'Acquire external maintenance ownership')
        helper=steps[names.index('Checkout reviewed maintenance helper')]
        self.assertLess(steps.index(helper),install)
        # The whole of main, so scripts/lock.sh is in the checkout too.
        self.assertEqual(helper['with']['ref'],'main');self.assertNotIn('sparse-checkout',helper['with'])
        self.assertNotIn('if',steps[install]);self.assertNotIn('continue-on-error',steps[install])

    def test_install_step_script_in_five_cases(self):
        script=next(x for x in self.steps() if x.get('name')==INSTALL)['run']
        with tempfile.TemporaryDirectory() as d:
            d=Path(d);work=d/'work';work.mkdir()
            def run(root):
                # The job container runs a step as `sh -e`. Here the reviewed helper checkout is this checkout.
                text=script.replace('/maintenance',str(root)).replace('maintenance-helper/scripts',str(ROOT/'scripts'))
                return subprocess.run(['sh','-e','-c',text],cwd=work,capture_output=True,text=True,
                                      env=dict(os.environ,HOMELAB_RUNNER_INSTANCE='fixture'))
            def root(name,marker):
                r=d/name;r.mkdir()
                if marker:(r/'runner-instance').write_text(marker+'\n')
                return r
            good=root('good','fixture')
            for attempt in ('install','again'):
                with self.subTest(case=attempt):
                    got=run(good)
                    self.assertEqual(got.returncode,0,got.stderr)
                    self.assertEqual(sorted(os.listdir(good/'bin')),sorted(TOOLS))  # no temp file is left
                    self.assertEqual((good/'bin').stat().st_mode&0o777,0o750)
                    for f in TOOLS:
                        source=ROOT/'scripts'/f
                        self.assertEqual((good/'bin'/f).read_bytes(),source.read_bytes())
                        self.assertEqual((good/'bin'/f).stat().st_mode&0o777,source.stat().st_mode&0o750)
                        self.assertIn(f+': OK',got.stdout)
                        self.assertIn(hashlib.sha256(source.read_bytes()).hexdigest()+'  '+f,got.stdout)
            with self.subTest(case='held lock'):
                (good/'operation.json').write_text('{}\n');(good/'bin/lock.sh').write_text('old\n')
                got=run(good)
                self.assertEqual(got.returncode,0,got.stderr)
                self.assertIn('::warning::Maintenance lock is held; lock tools not installed',got.stdout)
                self.assertEqual((good/'bin/lock.sh').read_text(),'old\n')  # the tools never change under a held lock
            for name,marker in (('wrong marker','other'),('missing marker',None)):
                with self.subTest(case=name):
                    r=root(name.replace(' ','-'),marker)
                    self.assertNotEqual(run(r).returncode,0)
                    self.assertFalse((r/'bin').exists())  # the mount is checked before any write

if __name__=='__main__':unittest.main()
