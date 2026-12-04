"""Offline rendering only: never connects to or configures a host."""
from pathlib import Path
import unittest

import yaml
from ansible.template import Templar, trust_as_template
from ansible.parsing.dataloader import DataLoader

ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return DataLoader().load_from_file(str(ROOT / path), trusted_as_template=True)


class BootstrapTests(unittest.TestCase):
    def variables(self, **overrides):
        variables = read("roles/k3s_common/defaults/main.yml")
        variables.update(group_names=["workers"], proxmox_node="pve")
        variables.update(overrides)
        return variables

    def render_config(self, variables):
        task = next(task for task in read("roles/k3s_common/tasks/main.yml")
                    if task["name"] == "Write the K3s node config")
        templar = Templar(variables=variables)
        return templar.template(trust_as_template(task["ansible.builtin.copy"]["content"]))

    def test_disabled_preserves_exact_config_bytes(self):
        for groups in (["workers"], ["masters"]):
            expected = '---\nkubelet-arg:\n  - "resolv-conf=/etc/k3s-resolv.conf"\n'
            if "masters" in groups:
                for component in ("kube-controller-manager", "kube-cloud-controller-manager", "kube-scheduler"):
                    expected += component + '-arg:\n  - "leader-elect-lease-duration=60s"\n'
                    expected += '  - "leader-elect-renew-deadline=45s"\n  - "leader-elect-retry-period=10s"\n'
                    if component == "kube-controller-manager":
                        expected += '  - "disable-force-detach-on-timeout=true"\n'
            with self.subTest(groups=groups):
                self.assertEqual(self.render_config(self.variables(group_names=groups)), expected)

    def test_production_activation_keeps_explicit_opt_out(self):
        retirement = read("group_vars/all/k3s_node_retirement.yml")
        self.assertIs(retirement["k3s_node_retirement_enabled"], True)
        self.assertEqual(retirement["k3s_node_retirement_ca_path"], "{{ playbook_dir }}/files/proxmox-api-trust.pem")

    def test_no_proxmox_csi_topology_left(self):
        for path in ("group_vars/all/proxmox_csi.yml", "roles/bootstrap_cluster/tasks/proxmox-csi.yml"):
            self.assertFalse((ROOT / path).exists(), path)
        for p in [*ROOT.glob("roles/**/*.yml"), *ROOT.glob("group_vars/**/*.yml"), ROOT / "k3s.yml"]:
            self.assertNotRegex(p.read_text(), r"proxmox_csi_(enabled|region|node_labels)", str(p))
        for groups in (["workers"], ["masters"]):  # a stray flag must not bring labels back
            config = yaml.safe_load(self.render_config(self.variables(group_names=groups, proxmox_csi_enabled=True)))
            self.assertNotIn("node-label", config)


if __name__ == "__main__":
    unittest.main()
