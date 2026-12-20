"""Offline checks for node-exporter on the Proxmox host: package, listen address, collectors, deploy wiring."""
from pathlib import Path
import re
import shlex
import unittest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'roles/proxmox_node_exporter'


def tasks():
    return yaml.safe_load((ROLE / 'tasks/main.yml').read_text())


def render(**values):
    variables = DataLoader().load_from_file(str(ROLE / 'defaults/main.yml'), trusted_as_template=True)
    variables.update(values)
    templar = Templar(loader=DataLoader(), variables=variables)
    return templar.template(trust_as_template((ROLE / 'templates/prometheus-node-exporter.default.j2').read_text()))


def args(**values):
    """The ARGS words as systemd's unquoted $ARGS hands them to node-exporter (split on whitespace)."""
    text = render(**{'ansible_host': '10.9.9.20', **values})
    line = next(l for l in text.splitlines() if l.startswith('ARGS='))
    return shlex.split(line.removeprefix('ARGS='))[0].split()


def flag(name):
    prefix = f'--{name}='
    values = [a.removeprefix(prefix) for a in args() if a.startswith(prefix)]
    assert len(values) == 1, (name, args())
    return values[0]


class NodeExporterRole(unittest.TestCase):
    def test_installs_without_recommends(self):
        apt = [t['ansible.builtin.apt'] for t in tasks() if 'ansible.builtin.apt' in t]
        self.assertEqual(len(apt), 1)
        self.assertEqual(apt[0]['name'], 'prometheus-node-exporter')
        self.assertIs(apt[0]['install_recommends'], False)

    def test_listens_on_mgmt_address_only(self):
        self.assertEqual(flag('web.listen-address'), '10.9.9.20:9100')
        self.assertNotIn('0.0.0.0', render(ansible_host='10.9.9.20'))

    def test_textfile_directory(self):
        self.assertEqual(flag('collector.textfile.directory'), '/var/lib/prometheus/node-exporter')

    def test_filesystem_collector_skips_nfs_and_backup_mounts(self):
        types = re.compile(flag('collector.filesystem.fs-types-exclude'))
        for excluded in ('nfs', 'nfs4', 'proc'):
            self.assertTrue(types.fullmatch(excluded), excluded)
        for kept in ('zfs', 'ext4', 'vfat'):
            self.assertFalse(types.fullmatch(kept), kept)
        mounts = re.compile(flag('collector.filesystem.mount-points-exclude'))
        for excluded in ('/srv/backup-src/pv', '/mnt/pve/k3s-block'):
            self.assertTrue(mounts.match(excluded), excluded)
        for kept in ('/', '/usbbk', '/srv'):
            self.assertFalse(mounts.match(kept), kept)

    def test_no_backslashes_or_spaces_in_args(self):
        # systemd splits the unquoted $ARGS on whitespace, and EnvironmentFile eats single backslashes.
        line = next(l for l in render(ansible_host='10.9.9.20').splitlines() if l.startswith('ARGS='))
        self.assertNotIn('\\', line)
        self.assertEqual(len(shlex.split(line.removeprefix('ARGS='))), 1)

    def test_service_enabled_and_restarted_on_change(self):
        template = next(t for t in tasks() if 'ansible.builtin.template' in t)
        self.assertEqual(template['ansible.builtin.template']['dest'], '/etc/default/prometheus-node-exporter')
        self.assertEqual(template['notify'], 'Restart prometheus-node-exporter')
        service = next(t['ansible.builtin.systemd_service'] for t in tasks() if 'ansible.builtin.systemd_service' in t)
        self.assertEqual(service['name'], 'prometheus-node-exporter')
        self.assertIs(service['enabled'], True)
        self.assertEqual(service['state'], 'started')
        handlers = yaml.safe_load((ROLE / 'handlers/main.yml').read_text())
        self.assertEqual([h['name'] for h in handlers], ['Restart prometheus-node-exporter'])

    def test_starts_after_network_and_keeps_retrying(self):
        # A fixed listen address fails with "cannot assign requested address" until vmbr0 is up; Debian's unit has no
        # network ordering and only fast restarts (5 in 10 s), so after a reboot it could stay failed for good.
        dropin = next(t for t in tasks() if t.get('ansible.builtin.copy', {}).get('dest', '').endswith('.conf'))
        copy = dropin['ansible.builtin.copy']
        self.assertEqual(copy['dest'], '/etc/systemd/system/prometheus-node-exporter.service.d/50-homelab.conf')
        self.assertEqual(dropin['notify'], 'Restart prometheus-node-exporter')
        text = (ROLE / 'files' / copy['src']).read_text()
        for line in ('Wants=network-online.target', 'After=network-online.target', 'Restart=always', 'RestartSec=5'):
            self.assertIn(line + '\n', text)
        handler = yaml.safe_load((ROLE / 'handlers/main.yml').read_text())[0]['ansible.builtin.systemd_service']
        self.assertIs(handler['daemon_reload'], True)
        names = [next(k for k in t if k.startswith('ansible.builtin.')) for t in tasks()]
        self.assertLess(tasks().index(dropin), names.index('ansible.builtin.apt'))

    def test_args_written_before_install(self):
        # Installing first would start the service on the package default :9100 (every interface).
        names = [next(k for k in t if k.startswith('ansible.builtin.')) for t in tasks()]
        self.assertLess(names.index('ansible.builtin.template'), names.index('ansible.builtin.apt'))
        apt = next(t['ansible.builtin.apt'] for t in tasks() if 'ansible.builtin.apt' in t)
        # The apt module's default dpkg options keep the file written above (confold).
        self.assertNotIn('dpkg_options', apt)

    def test_deploy_ignores_role(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/deploy.yml').read_text())
        ignored = workflow[True]['push']['paths-ignore']  # PyYAML reads the key `on` as True
        for path in ('roles/proxmox_node_exporter/**', 'proxmox-node-exporter.yml',
                     '.github/workflows/proxmox-node-exporter.yml', 'scripts/tests/test_proxmox_node_exporter.py'):
            self.assertIn(path, ignored)

    def test_own_workflow_deploys_on_role_change(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/proxmox-node-exporter.yml').read_text())
        self.assertEqual(set(workflow[True]['push']['paths']),
                         {'roles/proxmox_node_exporter/**', 'proxmox-node-exporter.yml'})
        self.assertIn('workflow_dispatch', workflow[True])
        self.assertIn('proxmox-node-exporter.yml', (ROOT / '.github/workflows/validate.yml').read_text())


if __name__ == '__main__':
    unittest.main()
