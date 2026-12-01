"""Offline checks for the maintenance_runner role (VM300): panic-reboot and the runner cleanup timer."""
from pathlib import Path
import unittest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'roles/maintenance_runner'


def load(path):
    return DataLoader().load_from_file(str(path), trusted_as_template=True)


def task(name):
    found = [t for t in load(ROLE / 'tasks/main.yml') if t.get('name') == name]
    assert len(found) == 1, name
    return found[0]


def render(template, **extra):
    variables = {**load(ROLE / 'defaults/main.yml'), 'maintenance_runner_user': 'ben', **extra}
    return Templar(loader=DataLoader(), variables=variables).template(
        trust_as_template((ROLE / 'templates' / template).read_text()))


class PanicReboot(unittest.TestCase):
    def test_guest_reboots_after_an_oops(self):
        # 2026-12-01: an oops in containerd's GC rmdir left VM300 half-dead for 10 h (every docker rm hung).
        t = task('Reboot 10 s after a kernel oops')
        self.assertEqual(t['ansible.posix.sysctl'], {
            'name': '{{ item.key }}', 'value': '{{ item.value }}', 'sysctl_file': '/etc/sysctl.d/90-panic-reboot.conf',
            'sysctl_set': True, 'state': 'present', 'reload': True})
        self.assertEqual(t['loop'], [{'key': 'kernel.panic_on_oops', 'value': '1'}, {'key': 'kernel.panic', 'value': '10'}])

    def test_same_settings_as_the_storage_vm(self):
        storage = [t for t in load(ROOT / 'roles/storage_vm/tasks/main.yml')
                   if t.get('name') == 'Reboot 10 s after a kernel oops']
        self.assertEqual(len(storage), 1)
        self.assertEqual(storage[0]['loop'], task('Reboot 10 s after a kernel oops')['loop'])


class CleanupTimer(unittest.TestCase):
    def test_service_is_the_live_unit_with_a_start_timeout(self):
        self.assertEqual(render('runner-cleanup.service.j2'), (
            "# Managed by ansible roles/maintenance_runner.\n"
            "[Unit]\n"
            "Description=Clean up Docker and runner workspace\n"
            "\n"
            "[Service]\n"
            "Type=oneshot\n"
            "# A hung prune fails the unit instead of leaving it activating for good (2026-12-01).\n"
            "TimeoutStartSec=1h\n"
            "ExecStart=/usr/bin/docker system prune --all --force --filter until=72h\n"
            "ExecStart=/usr/bin/find /home/ben/actions-runner/_work -mindepth 2 -maxdepth 2 -mtime +3 -exec rm -rf {} +\n"
            "ExecStart=/usr/bin/find /home/ben/actions-runner/_diag -name *.log -mtime +7 -delete\n"
            "ExecStart=/usr/bin/journalctl --vacuum-size=50M\n"))

    def test_runner_dir_follows_the_reviewed_user(self):
        self.assertIn('/home/runner/actions-runner/_work', render('runner-cleanup.service.j2', maintenance_runner_user='runner'))

    def test_timer_is_daily_and_persistent(self):
        self.assertEqual((ROLE / 'files/runner-cleanup.timer').read_text(), (
            "# Managed by ansible roles/maintenance_runner.\n"
            "[Unit]\n"
            "Description=Daily runner cleanup\n"
            "\n"
            "[Timer]\n"
            "OnCalendar=daily\n"
            "Persistent=true\n"
            "\n"
            "[Install]\n"
            "WantedBy=timers.target\n"))

    def test_units_are_installed_and_the_timer_enabled(self):
        self.assertEqual(task('Install the runner cleanup service')['ansible.builtin.template'], {
            'src': 'runner-cleanup.service.j2', 'dest': '/etc/systemd/system/runner-cleanup.service',
            'owner': 'root', 'group': 'root', 'mode': '0644'})
        self.assertEqual(task('Install the runner cleanup timer')['ansible.builtin.copy'], {
            'src': 'runner-cleanup.timer', 'dest': '/etc/systemd/system/runner-cleanup.timer',
            'owner': 'root', 'group': 'root', 'mode': '0644'})
        self.assertEqual(task('Enable the runner cleanup timer')['ansible.builtin.systemd_service'], {
            'name': 'runner-cleanup.timer', 'enabled': True, 'state': 'started', 'daemon_reload': True})


class DeployIgnoresTheRole(unittest.TestCase):
    def test_by_hand_role_does_not_trigger_a_k3s_deploy(self):
        ignored = yaml.safe_load((ROOT / '.github/workflows/deploy.yml').read_text())[True]['push']['paths-ignore']
        for path in ('roles/maintenance_runner/**', 'maintenance-runner.yml',
                     'scripts/tests/test_maintenance_runner_role.py'):
            self.assertIn(path, ignored)


if __name__ == '__main__':
    unittest.main()
