"""The host driver upgrade holds the maintenance lock, across its reboot too; post-reboot acceptance releases it."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import yaml
ROOT=Path(__file__).resolve().parents[2]
HELPER=ROOT/'scripts/maintenance_lock.py'
CALL='python3 maintenance-helper/scripts/maintenance_lock.py'
CHECKOUT='Checkout reviewed maintenance helper'
ACQUIRE='Acquire external maintenance ownership'
PLAY='Run i915 SR-IOV upgrade playbook'
KEEP='Release ownership unless the host reboots'
SUMMARY='State the installation-only result'
VERIFIED='Verify the referenced installation completed in this repository'
RELEASE="Release the installation's maintenance lock"
PROBES='Validate the installed stack and run temporary GPU probes'
MARK='Mark the scheduled reboot for the workflow'
MARKER='i915-reboot-scheduled'
MAIN="github.ref == 'refs/heads/main'"
REPO='Starktastic-Homelab/ansible'

def job(workflow,name):return yaml.safe_load((ROOT/'.github/workflows'/workflow).read_text())['jobs'][name]
def step(steps,name):return next(x for x in steps if x.get('name')==name)
def names(steps):return [x.get('name') for x in steps]

class Fixture(unittest.TestCase):
    """A lock root with the runner marker, a work folder and the environment of a step."""
    def setUp(self):
        self.d=Path(tempfile.mkdtemp());self.addCleanup(shutil.rmtree,self.d)
        self.lock=self.d/'lock';self.lock.mkdir();(self.lock/'runner-instance').write_text('fixture\n')
        self.work=self.d/'work';self.work.mkdir();self.record=self.lock/'operation.json'
        self.env=dict(os.environ,HOMELAB_RUNNER_INSTANCE='fixture',GITHUB_REPOSITORY=REPO,GITHUB_WORKSPACE=str(self.work),
                      GITHUB_ENV=str(self.d/'env'),GITHUB_STEP_SUMMARY=str(self.d/'summary'),PATH=f'{self.d}:{os.environ["PATH"]}')
        self.env.pop('MAINTENANCE_NONCE',None);self.env.pop('MAINTENANCE_OWNER',None)

    def take(self,operation,owner):
        got=subprocess.run([sys.executable,str(HELPER),'acquire','--root',str(self.lock),'--operation',operation],
                           env=dict(self.env,MAINTENANCE_OWNER=owner),capture_output=True,text=True,check=True)
        return got.stdout.strip()

class UpgradeLockTests(Fixture):
    def test_both_jobs_reach_the_lock_the_way_deploy_does(self):
        deploy=job('deploy.yml','provision');upgrade=job('i915-sriov-upgrade.yml','upgrade-driver')
        acceptance=job('i915-acceptance.yml','acceptance')
        self.assertEqual(upgrade['if'],MAIN)  # a dispatch of a stale branch never runs with the lock mount
        for other in (upgrade,acceptance):
            self.assertEqual(other['container'],deploy['container'])
            self.assertEqual(other['env']['HOMELAB_RUNNER_INSTANCE'],deploy['env']['HOMELAB_RUNNER_INSTANCE'])
        self.assertEqual(upgrade['env']['MAINTENANCE_OWNER'],deploy['env']['MAINTENANCE_OWNER'])
        self.assertNotIn('MAINTENANCE_OWNER',acceptance['env'])  # acceptance owns no lock: it names the installation's
        helper=step(deploy['steps'],CHECKOUT)
        self.assertEqual(step(upgrade['steps'],CHECKOUT),helper)
        self.assertEqual(names(upgrade['steps']).index(CHECKOUT),1)  # right after the checkout that cleans the workspace
        self.assertNotIn('with',upgrade['steps'][0])
        mine=step(acceptance['steps'],CHECKOUT)
        self.assertEqual({k:v for k,v in mine.items() if k!='if'},helper)
        self.assertEqual(mine['if'],step(acceptance['steps'],RELEASE)['if'])

    def test_upgrade_step_order(self):
        steps=job('i915-sriov-upgrade.yml','upgrade-driver')['steps'];order=names(steps);play=order.index(PLAY)
        self.assertEqual(order[play-1:play+3],[ACQUIRE,PLAY,KEEP,SUMMARY])
        self.assertEqual(len(order)-1,play+3)  # only the credential cleanup follows
        for name in (ACQUIRE,PLAY,KEEP):self.assertNotIn('if',step(steps,name))  # a failed play keeps the lock
        self.assertEqual(step(steps,ACQUIRE)['run'],CALL+' acquire --operation ansible-i915-upgrade --github-env')
        lines=step(steps,PLAY)['run'].splitlines()
        self.assertEqual(lines[:2],[CALL+' verify','rm -f '+MARKER])
        self.assertIn(f'-e "i915_sriov_reboot_marker=$GITHUB_WORKSPACE/{MARKER}"',step(steps,PLAY)['run'])
        self.assertEqual(steps[-1]['if'],'always()');self.assertIn(MARKER,steps[-1]['run'])

    def run_step(self,name,**extra):
        script=step(job('i915-sriov-upgrade.yml','upgrade-driver')['steps'],name)['run']
        script=script.replace(CALL,f'{sys.executable} {HELPER}')
        script=script.replace('acquire --operation',f'acquire --root {self.lock} --operation')
        for verb in ('verify','release'):script=script.replace(f'maintenance_lock.py {verb}',f'maintenance_lock.py {verb} --root {self.lock}')
        # The job container runs a step as `sh -e`.
        return subprocess.run(['sh','-e','-c',script],cwd=self.work,env=dict(self.env,**extra),capture_output=True,text=True)

    def test_upgrade_steps_in_five_cases(self):
        # The stand-in for ansible-playbook writes the marker it is given, as the role's handler does before a reboot.
        fake=self.d/'ansible-playbook'
        fake.write_text('#!/bin/sh\nfor a; do case "$a" in i915_sriov_reboot_marker=*) [ -z "$FIXTURE_REBOOT" ] || : > "${a#*=}";; esac; done\n'
                        'exit "${FIXTURE_EXIT:-0}"\n');fake.chmod(0o700)
        (self.work/'target.json').write_text(json.dumps({'i915_acceptance_expected':{'host_version':'1'}}))
        marker=self.work/MARKER;owner=REPO+'/7/1'
        with self.subTest(case='the play never runs without the lock'):
            self.assertNotEqual(self.run_step(PLAY,MAINTENANCE_OWNER=owner).returncode,0)
        with self.subTest(case='a held lock refuses the run and is left alone'):
            self.take('ansible-deploy',REPO+'/6/1');before=self.record.read_bytes()
            self.assertNotEqual(self.run_step(ACQUIRE,MAINTENANCE_OWNER=owner).returncode,0)
            self.assertEqual(self.record.read_bytes(),before);self.record.unlink()
        def acquire():
            (self.d/'env').unlink(missing_ok=True)
            got=self.run_step(ACQUIRE,MAINTENANCE_OWNER=owner);self.assertEqual(got.returncode,0,got.stderr)
            self.assertEqual(json.loads(self.record.read_text())['operation'],'ansible-i915-upgrade')
            return dict(MAINTENANCE_OWNER=owner,MAINTENANCE_NONCE=(self.d/'env').read_text().strip().split('=',1)[1])
        with self.subTest(case='no reboot: released, also when an old marker was left behind'):
            held=acquire();marker.write_text('')
            self.assertEqual(self.run_step(PLAY,**held).returncode,0);self.assertFalse(marker.exists())
            got=self.run_step(KEEP,**held);self.assertEqual(got.returncode,0,got.stderr);self.assertFalse(self.record.exists())
            self.assertEqual(self.run_step(SUMMARY,**held).returncode,0)
            self.assertNotIn('lock',(self.d/'summary').read_text())
        with self.subTest(case='a scheduled reboot keeps the lock'):
            held=acquire()
            self.assertEqual(self.run_step(PLAY,FIXTURE_REBOOT='1',**held).returncode,0);self.assertTrue(marker.exists())
            got=self.run_step(KEEP,**held);self.assertEqual(got.returncode,0,got.stderr)
            self.assertIn('::notice::',got.stdout);self.assertIn('stays held',got.stdout)
            self.assertEqual(json.loads(self.record.read_text())['owner'],owner)
            self.assertEqual(self.run_step(SUMMARY,**held).returncode,0)
            self.assertIn('ansible-i915-upgrade',(self.d/'summary').read_text())
            self.assertNotIn(held['MAINTENANCE_NONCE'],got.stdout+got.stderr+(self.d/'summary').read_text())
            self.record.unlink();marker.unlink()
        with self.subTest(case='a failed play keeps the lock'):
            held=acquire()
            self.assertNotEqual(self.run_step(PLAY,FIXTURE_EXIT='1',**held).returncode,0);self.assertTrue(self.record.exists())

class RebootMarkerTests(unittest.TestCase):
    def handlers(self):return yaml.safe_load((ROOT/'roles/i915_sriov/handlers/main.yml').read_text())

    def test_marker_handler_sits_right_before_the_reboot(self):
        handlers=self.handlers()
        # Handlers run in the order defined: the marker exists before the reboot is scheduled, and the reboot stays last.
        self.assertEqual(names(handlers)[-2:],[MARK,'Reboot host'])
        self.assertEqual(handlers[-1]['listen'],'reboot required');self.assertIn('shutdown -r',handlers[-1]['ansible.builtin.shell'])
        self.assertEqual(handlers[-2],{'name':MARK,'listen':'reboot required','delegate_to':'localhost','become':False,
            'ansible.builtin.file':{'path':'{{ i915_sriov_reboot_marker }}','state':'touch','mode':'0644'},
            'when':"i915_sriov_reboot_marker | default('') | length > 0"})

    @unittest.skipUnless(shutil.which('ansible-playbook',path=str(Path(sys.executable).parent)) or
                         shutil.which('ansible-playbook'),'ansible-playbook is not installed')
    def test_marker_handler_writes_on_the_controller_only_when_the_workflow_names_a_file(self):
        exe=shutil.which('ansible-playbook',path=str(Path(sys.executable).parent)) or shutil.which('ansible-playbook')
        d=Path(tempfile.mkdtemp());self.addCleanup(shutil.rmtree,d)
        mark=step(self.handlers(),MARK)
        # Only this one handler runs here, in a play shaped like i915-sriov.yml: never the reboot handler.
        play=json.dumps([{'name':'Fixture','hosts':'proxmox_hosts','become':True,'gather_facts':False,'handlers':[mark],
            'tasks':[{'name':'Change something','ansible.builtin.debug':{'msg':'changed'},'changed_when':True,'notify':'reboot required'}]}])
        self.assertNotIn('shutdown',play);self.assertNotIn('reboot host',play.lower())
        (d/'play.yml').write_text(play);(d/'none.cfg').write_text('')
        (d/'inventory.json').write_text(json.dumps({'proxmox_hosts':{'hosts':{'pve':{'ansible_connection':'local',
            'ansible_user':'root','ansible_python_interpreter':sys.executable}}}}))
        def run(*extra):
            return subprocess.run([exe,'-i',str(d/'inventory.json'),*extra,str(d/'play.yml')],capture_output=True,text=True,
                                  env=dict(os.environ,ANSIBLE_CONFIG=str(d/'none.cfg')),timeout=120,cwd=d)
        got=run();self.assertEqual(got.returncode,0,got.stdout+got.stderr)
        self.assertEqual(sorted(p.name for p in d.iterdir()),['inventory.json','none.cfg','play.yml'])
        got=run('-e',f'i915_sriov_reboot_marker={d/MARKER}');self.assertEqual(got.returncode,0,got.stdout+got.stderr)
        self.assertIn('changed: [pve -> localhost]',got.stdout)
        self.assertEqual(((d/MARKER).stat().st_uid,(d/MARKER).stat().st_mode&0o777),(os.getuid(),0o644))

class AcceptanceReleaseTests(Fixture):
    def test_release_step_sits_between_the_run_check_and_the_probes(self):
        steps=job('i915-acceptance.yml','acceptance')['steps'];order=names(steps);release=order.index(RELEASE)
        self.assertEqual(order[release-1],VERIFIED)  # source-run.json names the installation run and its attempt
        self.assertLess(order.index(CHECKOUT),release);self.assertLess(release,order.index(PROBES))
        self.assertEqual(steps[release]['if'],"inputs.mode == 'post-reboot' && "+MAIN)
        self.assertNotIn('continue-on-error',steps[release])

    def run_release(self):
        script=step(job('i915-acceptance.yml','acceptance')['steps'],RELEASE)['run']
        self.assertEqual(script.count('/maintenance"'),1)  # one root: the record read and the helper call share it
        # The helper is called through a wrapper that writes its arguments down: the nonce must not be among them.
        wrapper=self.d/'helper.py'
        wrapper.write_text('import pathlib,runpy,sys\npathlib.Path(%r).write_text(repr(sys.argv[1:]))\n'
                           'runpy.run_path(%r,run_name="__main__")\n'%(str(self.d/'argv'),str(HELPER)))
        script=script.replace('"/maintenance"',json.dumps(str(self.lock))).replace('maintenance-helper/scripts/maintenance_lock.py',str(wrapper))
        return subprocess.run(['bash','-e','-c',script],cwd=self.work,env=self.env,capture_output=True,text=True)

    def age(self):
        """Date the held record before this machine's boot, as after the reboot the installation scheduled."""
        record=json.loads(self.record.read_text());record['created_at']='2000-01-01T00:00:00+00:00'
        self.record.write_text(json.dumps(record))

    def test_release_step_in_six_cases(self):
        (self.work/'artifacts/deployment').mkdir(parents=True)
        (self.work/'artifacts/deployment/source-run.json').write_text(json.dumps({'run_id':7,'head_sha':'0'*40,'run_attempt':2}))
        mine=REPO+'/7/2'
        with self.subTest(case='no lock'):
            got=self.run_release();self.assertEqual(got.returncode,0,got.stderr);self.assertIn('::notice::',got.stdout)
        for case,operation,owner in (('another run holds it','ansible-i915-upgrade',REPO+'/7/1'),
                                     ('the same run id of another workflow','ansible-deploy',mine)):
            with self.subTest(case=case):
                nonce=self.take(operation,owner);before=self.record.read_bytes()
                got=self.run_release();self.assertEqual(got.returncode,0,got.stderr);self.assertIn('::warning::',got.stdout)
                self.assertEqual(self.record.read_bytes(),before);self.assertNotIn(nonce,got.stdout+got.stderr)
                self.record.unlink()
        with self.subTest(case='the host has not rebooted since the installation took the lock'):
            nonce=self.take('ansible-i915-upgrade',mine);before=self.record.read_bytes()
            got=self.run_release();self.assertEqual(got.returncode,0,got.stderr);self.assertIn('::warning::',got.stdout)
            self.assertEqual(self.record.read_bytes(),before);self.assertNotIn(nonce,got.stdout+got.stderr)
            self.record.unlink()
        with self.subTest(case='the installation run holds it'):
            nonce=self.take('ansible-i915-upgrade',mine);self.age()
            got=self.run_release();self.assertEqual(got.returncode,0,got.stderr);self.assertFalse(self.record.exists())
            self.assertNotIn(nonce,got.stdout+got.stderr);self.assertNotIn('::warning::',got.stdout)
            self.assertEqual((self.d/'argv').read_text(),repr(['release','--root',str(self.lock)]))
        with self.subTest(case='a record that is not the helper\'s is left alone'):
            self.take('ansible-i915-upgrade',mine);record=json.loads(self.record.read_text());record['nonce']='not-hex'
            self.record.write_text(json.dumps(record));before=self.record.read_bytes()
            got=self.run_release();self.assertNotEqual(got.returncode,0);self.assertEqual(self.record.read_bytes(),before)
            self.assertNotIn('not-hex',got.stdout+got.stderr)

if __name__=='__main__':unittest.main()
