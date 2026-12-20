"""Render the k3s upgrade role and plays offline; never connects to Kubernetes or any guest."""
from pathlib import Path
import unittest

from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template
from ansible.plugins.loader import init_plugin_loader

init_plugin_loader()

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'roles' / 'k3s_upgrade'


def read(path):
    return DataLoader().load_from_file(str(ROOT / path), trusted_as_template=True)


def tasks():
    return read('roles/k3s_upgrade/tasks/main.yml')


def task(name, items=None):
    for item in items if items is not None else tasks():
        if item.get('name') == name:
            return item
        for key in ('block', 'rescue'):
            if key in item:
                found = task(name, item[key])
                if found:
                    return found
    return None


def upgrade_block():
    return task('Upgrade k3s on this node')


class PlayTests(unittest.TestCase):
    def plays(self):
        return read('k3s.yml')

    def index(self, name):
        names = [p['name'] for p in self.plays()]
        self.assertEqual(names.count(name), 1, name)
        return names.index(name)

    def test_masters_roll_before_any_join_and_workers_after_the_joins(self):
        self.assertLess(self.index('Harvest cluster token & VIP check'), self.index('Upgrade k3s on existing masters'))
        self.assertLess(self.index('Upgrade k3s on existing masters'), self.index('Join additional masters'))
        self.assertLess(self.index('Join workers'), self.index('Upgrade k3s on existing workers'))
        self.assertLess(self.index('Upgrade k3s on existing workers'), self.index('Recover nodes drained by Terraform'))

    def test_upgrade_plays_roll_one_node_at_a_time_and_stop_at_the_first_failure(self):
        for name, hosts in [('Upgrade k3s on existing masters', 'masters'),
                            ('Upgrade k3s on existing workers', 'workers')]:
            play = self.plays()[self.index(name)]
            with self.subTest(play=name):
                self.assertEqual(play['hosts'], hosts)
                self.assertEqual(play['serial'], 1)
                self.assertIs(play['any_errors_fatal'], True)
                self.assertIs(play['become'], True)
                self.assertEqual(play['roles'], [{'role': 'k3s_upgrade'}])

    def test_deploy_still_holds_the_lock_and_runs_k3s_yml(self):
        steps = read('.github/workflows/deploy.yml')['jobs']['provision']['steps']
        runs = [s.get('run', '') for s in steps]
        acquire = next(i for i, r in enumerate(runs) if 'maintenance_lock.py acquire' in r)
        play = next(i for i, r in enumerate(runs) if 'k3s.yml' in r)
        release = next(i for i, r in enumerate(runs) if 'maintenance_lock.py release' in r)
        self.assertLess(acquire, play)
        self.assertLess(play, release)
        self.assertNotIn('if', steps[release], 'the lock must stay held after a failed roll')


class VersionDecisionTests(unittest.TestCase):
    def decide(self, installed_output, desired, exists=True, arch='x86_64'):
        compare = task('Compare the installed version with k3s_version')
        variables = {
            'k3s_version': desired,
            'k3s_upgrade_binary': {'stat': {'exists': exists}},
            'k3s_upgrade_version_output': {'stdout': installed_output} if exists else {'skipped': True},
            'ansible_architecture': arch,
            'inventory_hostname': 'kube-worker-01',
        }
        variables.update(read('roles/k3s_upgrade/defaults/main.yml'))
        local = dict(variables)
        local['k3s_upgrade_pattern'] = compare['vars']['k3s_upgrade_pattern']
        local['k3s_upgrade_installed_value'] = Templar(variables=local).template(
            compare['vars']['k3s_upgrade_installed_value'])
        facts = Templar(variables=local).template(compare['ansible.builtin.set_fact'])
        variables.update(facts)
        templar = Templar(variables=variables)
        needed = templar.evaluate_expression(trust_as_template('k3s_upgrade_needed | bool'))
        allowed = all(templar.evaluate_expression(expr)
                      for expr in task('Refuse a downgrade, a skipped minor version or an unreadable version')
                      ['ansible.builtin.assert']['that'])
        return needed, allowed

    def output(self, version):
        return f'k3s version {version} (0123abcd)\ngo version go1.26.4'

    def test_matching_or_missing_k3s_needs_nothing(self):
        self.assertFalse(self.decide(self.output('v1.37.4+k3s1'), 'v1.37.4+k3s1')[0])
        self.assertFalse(self.decide('', 'v1.37.4+k3s1', exists=False)[0])

    def test_forward_steps_within_one_minor_version_roll(self):
        for installed, desired in [('v1.37.3+k3s1', 'v1.37.4+k3s1'), ('v1.37.4+k3s1', 'v1.37.4+k3s2'),
                                   ('v1.37.4+k3s1', 'v1.38.0+k3s1'), ('v1.37.9+k3s3', 'v1.37.10+k3s1')]:
            with self.subTest(installed=installed, desired=desired):
                self.assertEqual(self.decide(self.output(installed), desired), (True, True))

    def test_downgrades_skipped_minors_and_unreadable_versions_are_refused(self):
        for installed_output, desired in [(self.output('v1.37.4+k3s1'), 'v1.37.3+k3s1'),
                                          (self.output('v1.37.4+k3s2'), 'v1.37.4+k3s1'),
                                          (self.output('v1.36.9+k3s1'), 'v1.38.0+k3s1'),
                                          (self.output('v1.37.4+k3s1'), 'v2.0.0+k3s1'),
                                          ('garbage', 'v1.37.4+k3s1'),
                                          (self.output('v1.37.4+k3s1'), '1.37.5')]:
            with self.subTest(installed=installed_output, desired=desired):
                self.assertEqual(self.decide(installed_output, desired), (True, False))

    def test_unknown_architecture_is_refused(self):
        self.assertEqual(self.decide(self.output('v1.37.3+k3s1'), 'v1.37.4+k3s1', arch='riscv64'), (True, False))

    def test_check_mode_only_reports(self):
        self.assertIn('not ansible_check_mode', upgrade_block()['when'])
        self.assertIn('ansible_check_mode', task('Report the planned upgrade in check mode')['when'])


class UpgradeStepTests(unittest.TestCase):
    def names(self):
        out = []

        def walk(items):
            for item in items:
                out.append(item['name'])
                walk(item.get('block', []))
                walk(item.get('rescue', []))
        walk(upgrade_block()['block'])
        return out

    def test_order_downloads_before_drain_and_verifies_the_lock_just_before_the_swap(self):
        names = self.names()
        order = ['Download and verify the k3s binary', 'Drain the worker through the control plane',
                 'Verify maintenance ownership immediately before replacing k3s', 'Replace the k3s binary',
                 'Restart k3s on the new version', 'Wait for the Node to be Ready on the new version',
                 'Uncordon the worker', 'Wait for the Node to offer its extended resources again']
        self.assertEqual([n for n in names if n in order], order)
        verify = names.index('Verify maintenance ownership immediately before replacing k3s')
        self.assertEqual(names[verify + 1], 'Replace the k3s binary')

    def test_download_is_checksum_verified_from_the_encoded_release_tag(self):
        block = upgrade_block()
        variables = dict(read('roles/k3s_upgrade/defaults/main.yml'), k3s_version='v1.37.4+k3s1',
                         ansible_architecture='x86_64')
        local = dict(variables)
        for key in ('k3s_upgrade_asset', 'k3s_upgrade_tag_url', 'k3s_upgrade_staged'):
            local[key] = Templar(variables=local).template(block['vars'][key])
        args = Templar(variables=local).template(task('Download and verify the k3s binary')['ansible.builtin.get_url'])
        base = 'https://github.com/k3s-io/k3s/releases/download/v1.37.4%2Bk3s1'
        self.assertEqual(args['url'], base + '/k3s')
        self.assertEqual(args['checksum'], 'sha256:' + base + '/sha256sum-amd64.txt')
        self.assertEqual(args['dest'], '/var/lib/rancher/k3s/upgrade/k3s-v1.37.4+k3s1')

    def test_only_workers_drain_with_evictions_and_a_timeout(self):
        drain_block = task('Drain the worker')
        self.assertEqual(drain_block['when'], 'k3s_upgrade_is_worker | bool')
        drain = task('Drain the worker through the control plane')
        argv = drain['ansible.builtin.command']['argv']
        self.assertEqual(argv[:4], ['k3s', 'kubectl', 'drain', '{{ inventory_hostname }}'])
        self.assertIn('--ignore-daemonsets', argv)
        self.assertIn('--timeout={{ k3s_upgrade_drain_timeout }}s', argv)
        self.assertNotIn('--disable-eviction', argv)
        self.assertNotIn('--force', argv)
        self.assertEqual(drain['delegate_to'], "{{ groups['masters'][0] }}")
        self.assertGreater(read('roles/k3s_upgrade/defaults/main.yml')['k3s_upgrade_drain_timeout'], 600)

    def test_failed_drain_uncordons_only_a_node_that_was_schedulable_then_stops(self):
        rescue = task('Drain the worker')['rescue']
        self.assertEqual([r['name'] for r in rescue],
                         ['Uncordon the worker after a failed drain', 'Stop the roll after a failed drain'])
        self.assertEqual(rescue[0]['when'], 'not (k3s_upgrade_was_unschedulable | bool)')
        self.assertEqual(rescue[0]['kubernetes.core.k8s']['definition'], {'spec': {'unschedulable': False}})
        self.assertIn('ansible.builtin.fail', rescue[1])
        self.assertEqual(task('Uncordon the worker')['when'],
                         ['k3s_upgrade_is_worker | bool', 'not (k3s_upgrade_was_unschedulable | bool)'])

    def test_masters_wait_for_the_vip_and_readyz(self):
        for name in ['Wait for the API on the VIP', 'Wait for the apiserver and etcd to report ready']:
            self.assertEqual(task(name)['when'], "'masters' in group_names")

    def node(self, version='v1.37.4+k3s1', ready='True', allocatable=None, unschedulable=None):
        spec = {} if unschedulable is None else {'unschedulable': unschedulable}
        return {'resources': [{'spec': spec, 'status': {
            'nodeInfo': {'kubeletVersion': version},
            'conditions': [{'type': 'Ready', 'status': ready}],
            'allocatable': allocatable or {}}}]}

    def test_ready_wait_needs_ready_on_the_new_kubelet_version(self):
        wait = task('Wait for the Node to be Ready on the new version')
        for result, expected in [(self.node(), True), (self.node(version='v1.37.3+k3s1'), False),
                                 (self.node(ready='Unknown'), False), ({'resources': []}, False),
                                 ({'failed': True, 'msg': 'connection refused'}, False)]:
            with self.subTest(result=result):
                templar = Templar(variables={'k3s_version': 'v1.37.4+k3s1', 'k3s_upgrade_node_after': result})
                self.assertEqual(templar.evaluate_expression(wait['until']), expected)

    def test_extended_resources_and_cordon_are_recorded_and_restored(self):
        record = task('Record the scheduling state and extended resources to restore')['ansible.builtin.set_fact']
        before = self.node(allocatable={'cpu': '4', 'pods': '110', 'hugepages-2Mi': '0',
                                        'gpu.intel.com/i915': '1', 'example.com/none': '0'}, unschedulable=True)
        facts = Templar(variables={'k3s_upgrade_node_before': before}).template(record)
        self.assertEqual(facts['k3s_upgrade_extended_resources'], ['gpu.intel.com/i915'])
        self.assertIs(facts['k3s_upgrade_was_unschedulable'], True)
        self.assertIs(Templar(variables={'k3s_upgrade_node_before': self.node()}).template(record)
                      ['k3s_upgrade_was_unschedulable'], False)

        wait = task('Wait for the Node to offer its extended resources again')['until']
        for allocatable, expected in [({'gpu.intel.com/i915': '1'}, True), ({'gpu.intel.com/i915': '0'}, False),
                                      ({'cpu': '4'}, False)]:
            with self.subTest(allocatable=allocatable):
                templar = Templar(variables={'k3s_upgrade_extended_resources': ['gpu.intel.com/i915'],
                                             'k3s_upgrade_node_resources': self.node(allocatable=allocatable)})
                self.assertEqual(templar.evaluate_expression(wait), expected)

    def test_only_the_binary_changes(self):
        replace = task('Replace the k3s binary')['ansible.builtin.copy']
        self.assertEqual(replace['dest'], '/usr/local/bin/k3s')
        self.assertIs(replace['remote_src'], True)
        text = (ROLE / 'tasks' / 'main.yml').read_text()
        self.assertNotIn('k3s-install.sh', text)
        self.assertNotIn('INSTALL_K3S_EXEC', text)


if __name__ == '__main__':
    unittest.main()
