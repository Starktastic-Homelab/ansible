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

class StorageFirstTests(unittest.TestCase):
    """A storage VM with no good run yet is prepared after the cluster is up and before any app starts."""
    CLUSTER,ASK,PREPARE,APPS=('Run K3s Playbook','Check whether the storage VM needs its first run',
                              'Prepare a new storage VM before any app starts','Bootstrap the cluster')

    def setUp(self):
        self.steps=yaml.safe_load((ROOT/'.github/workflows/deploy.yml').read_text())['jobs']['provision']['steps']
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.d=Path(tmp.name)
        self.lock=self.d/'lock';self.lock.mkdir();(self.lock/'runner-instance').write_text('fixture')
        # Records the playbook and its arguments; FIXTURE_ANSWER is what storage-pending.yml writes, FIXTURE_FAIL a playbook.
        fake=self.d/'ansible-playbook'
        fake.write_text('#!/bin/sh\necho "$*" >> "$CALLS"\ncase "$*" in *storage-pending.yml*) '
                        'if [ -n "$FIXTURE_ANSWER" ]; then echo "$FIXTURE_ANSWER" >> "$GITHUB_OUTPUT"; fi;; esac\n'
                        'if [ -n "$FIXTURE_FAIL" ]; then case "$*" in *" $FIXTURE_FAIL"*) exit 1;; esac; fi\n')
        fake.chmod(0o700)
        (self.d/'sshpass').write_text('#!/bin/sh\n');(self.d/'sshpass').chmod(0o700)
        self.calls=self.d/'calls';self.calls.touch()
        self.env=dict(os.environ,HOMELAB_RUNNER_INSTANCE='fixture',MAINTENANCE_OWNER='ansible/test/1',CALLS=str(self.calls),
                      GITHUB_ENV=str(self.d/'env'),PATH=str(self.d)+':'+os.environ['PATH'],FIXTURE_ANSWER='',FIXTURE_FAIL='')

    def deploy(self,answer,fail=''):
        """Runs the steps from Acquire to Release as Actions does; returns the names of the steps that ran, the last one failed or not."""
        self.env.update(FIXTURE_ANSWER=answer,FIXTURE_FAIL=fail);outputs={};ran=[];self.output=''
        names=[s.get('name') for s in self.steps]
        for step in self.steps[names.index('Acquire external maintenance ownership'):
                               names.index('Release ownership after successful configuration')+1]:
            if 'if' in step:
                self.assertEqual(step['if'],"steps.storage.outputs.storage_pending == 'true'")
                if outputs.get('storage',{}).get('storage_pending')!='true':continue
            script=step['run'].replace('maintenance-helper/scripts/maintenance_lock.py',str(ROOT/'scripts/maintenance_lock.py'))
            for command in ('acquire','verify','release'):
                script=script.replace('maintenance_lock.py '+command,f'maintenance_lock.py {command} --root {self.lock}')
            output=self.d/'output';output.write_text('')
            got=subprocess.run(['bash','-e','-c',script],env=dict(self.env,GITHUB_OUTPUT=str(output)),capture_output=True,text=True,cwd=self.d)
            outputs[step.get('id')]=dict(l.split('=',1) for l in output.read_text().splitlines())
            if 'acquire' in script:self.env['MAINTENANCE_NONCE']=(self.d/'env').read_text().strip().split('=',1)[1]
            ran.append(step['name']);self.output+=got.stdout
            if got.returncode:return ran,False
        return ran,True

    def playbooks(self):
        return [' '.join(w for w in line.split()[line.split().index('--vault-password-file')+2:]
                         if w not in ('--private-key','private_key.pem')) for line in self.calls.read_text().splitlines()]

    def held(self):return (self.lock/'operation.json').exists()

    def test_storage_vm_in_service(self):
        ran,ok=self.deploy('storage_pending=false')
        self.assertTrue(ok);self.assertNotIn(self.PREPARE,ran);self.assertFalse(self.held())
        self.assertEqual(self.playbooks(),['k3s.yml --skip-tags bootstrap','storage-pending.yml','k3s.yml --tags bootstrap'])

    def test_new_storage_vm(self):
        ran,ok=self.deploy('storage_pending=true')
        self.assertTrue(ok);self.assertEqual(ran[1:-1],[self.CLUSTER,self.ASK,self.PREPARE,self.APPS]);self.assertFalse(self.held())
        self.assertEqual(self.playbooks(),['k3s.yml --skip-tags bootstrap','storage-pending.yml','storage.yml',
                                           'proxmox-guest-startup.yml','k3s.yml --tags bootstrap'])
        storage=next(l for l in self.calls.read_text().splitlines() if l.endswith(' storage.yml'))
        self.assertIn('-i inventory/proxmox.yml -i inventory/hosts.yml',storage)  # it reads the backup secrets on pve

    def test_a_failure_stops_before_the_apps_and_keeps_the_lock(self):
        for fail,last in (('k3s.yml --skip',self.CLUSTER),('storage-pending.yml',self.ASK),('storage.yml',self.PREPARE)):
            with self.subTest(fail=fail):
                (self.lock/'operation.json').unlink(missing_ok=True);(self.d/'env').unlink(missing_ok=True);self.calls.write_text('')
                ran,ok=self.deploy('storage_pending=true',fail)
                self.assertFalse(ok);self.assertEqual(ran[-1],last);self.assertTrue(self.held())
                self.assertNotIn('k3s.yml --tags bootstrap',self.playbooks())
                if fail=='storage.yml':self.assertNotIn('proxmox-guest-startup.yml',self.playbooks())

    def test_a_failed_startup_order_only_warns(self):
        # It matters at the next host boot only, so it must not keep every app down.
        ran,ok=self.deploy('storage_pending=true','proxmox-guest-startup.yml')
        self.assertTrue(ok);self.assertIn(self.APPS,ran);self.assertFalse(self.held())
        self.assertRegex(self.output,r'::warning::.*proxmox-guest-startup\.yml')

    def test_no_answer_fails(self):
        for answer in ('','storage_pending=maybe'):
            with self.subTest(answer=answer):
                (self.lock/'operation.json').unlink(missing_ok=True);(self.d/'env').unlink(missing_ok=True)
                ran,ok=self.deploy(answer)
                self.assertFalse(ok);self.assertEqual(ran[-1],self.ASK);self.assertTrue(self.held())

    def test_each_play_belongs_to_exactly_one_part(self):
        plays=yaml.safe_load((ROOT/'k3s.yml').read_text());names=[]
        def tags(node):  # every tag below a role's tasks, blocks included
            if isinstance(node,list):return set().union(*map(tags,node)) if node else set()
            if not isinstance(node,dict):return set()
            own=node.get('tags',[]);own={own} if isinstance(own,str) else set(own)
            return own.union(*(tags(v) for k,v in node.items() if k in('block','rescue','always')))
        for play in plays:
            if 'always' in play['tags']:continue
            if 'bootstrap' in play['tags']:names.append(play['name']);continue
            self.assertEqual(names,[],'a cluster play after the bootstrap plays would run too early')
            for role in play.get('roles',[]):
                for f in (ROOT/'roles'/role['role']/'tasks').glob('*.yml'):
                    self.assertFalse(tags(yaml.safe_load(f.read_text()))&{'bootstrap','always','never'},f)
        self.assertEqual(names,['Recover nodes drained by Terraform','Bootstrap cluster'])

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
