"""Offline checks for the host settings: reboot on a kernel crash, no crash diagnostics, ARC cap, guest balloon,
and the boot-time retry that starts onboot guests pve-guests could not start."""
from pathlib import Path
import subprocess
import types
import unittest
from ansible.parsing.dataloader import DataLoader

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'roles/proxmox_guest_startup'


def tasks():
    return DataLoader().load_from_file(str(ROLE / 'tasks/main.yml'), trusted_as_template=True)


def task(name):
    return next(t for t in tasks() if t['name'] == name)


def host_vars():
    return DataLoader().load_from_file(str(ROOT / 'group_vars/proxmox_hosts/guest_startup.yml'))


class CrashSettings(unittest.TestCase):
    def test_a_kernel_oops_reboots_the_host(self):
        sysctl = next(t for t in tasks() if t['name'] == 'Reboot 10 s after a kernel oops')
        self.assertEqual({i['key']: i['value'] for i in sysctl['loop']},
                         {'kernel.panic_on_oops': '1', 'kernel.panic': '10'})

    def test_nothing_reboots_the_host(self):
        self.assertFalse([t for t in tasks() if 'reboot' in str(t.get('ansible.builtin.command', '')).lower()])
        self.assertFalse((ROLE / 'handlers').exists())

    def test_crash_diagnostics_stay_removed(self):
        # Removed 2026-11-16 (Ben): re-adding any of these is a conscious change, so update this test with it.
        text = '\n'.join(p.read_text() for p in ROLE.rglob('*') if p.is_file()).lower()
        for word in ('kdump', 'kfence', 'rasdaemon', 'ksm', 'crashkernel', '/etc/kernel/cmdline'):
            self.assertNotIn(word, text)


class GuestStartup(unittest.TestCase):
    def test_storage_vm_starts_after_truenas(self):
        # The K3s workers stay unordered, so they start after both and stop first.
        self.assertEqual(host_vars()['proxmox_guest_startup'], {'100': 'order=1,up=180', '101': 'order=2,up=30'})


class HostMemory(unittest.TestCase):
    def test_arc_cap_is_8_gib(self):
        self.assertEqual(host_vars()['proxmox_guest_startup_zfs_arc_max_bytes'], 8 * 1024 ** 3)

    def test_arc_cap_is_set_at_boot(self):
        copy = task('Cap the ZFS ARC')['ansible.builtin.copy']
        self.assertEqual(copy['dest'], '/etc/tmpfiles.d/zfs-arc-max.conf')
        self.assertIn('w /sys/module/zfs/parameters/zfs_arc_max - - - - '
                      '{{ proxmox_guest_startup_zfs_arc_max_bytes }}', copy['content'])

    def test_arc_cap_is_applied_live_only_when_it_differs(self):
        self.assertEqual(task('Read the running ZFS ARC cap')['ansible.builtin.slurp']['src'],
                         '/sys/module/zfs/parameters/zfs_arc_max')
        apply = task('Apply the ZFS ARC cap to the running kernel')
        self.assertEqual(apply['ansible.builtin.command']['argv'],
                         ['systemd-tmpfiles', '--create', '/etc/tmpfiles.d/zfs-arc-max.conf'])
        self.assertIn('proxmox_guest_startup_zfs_arc_max.content', apply['when'])
        self.assertIn('!= proxmox_guest_startup_zfs_arc_max_bytes', apply['when'])

    def test_vm300_balloon_equals_its_memory(self):
        self.assertEqual(host_vars()['proxmox_guest_startup_balloon'], {'300': 4096})

    def test_balloon_is_set_only_when_it_differs(self):
        self.assertIs(task('Read ballooned guest configs')['check_mode'], False)
        balloon = task('Set guest balloon target')
        self.assertEqual(balloon['ansible.builtin.command']['argv'][3], '--balloon')
        self.assertIn('.balloon', balloon['when'])
        self.assertIn('!= item.item.value', balloon['when'])


# qm list and pvesm status as pve printed them (2026-12-06 and 2026-11-24); the inactive row's form was never seen live.
QM_LIST_HEAD = '      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID       \n'
PVESM_HEAD = 'Name             Type     Status     Total (KiB)      Used (KiB) Available (KiB)        %\n'
PVESM_ROW = {'active': 'k3s-block         nfs     active       157352960        54906880       102446080   34.89%\n',
             'inactive': 'k3s-block         nfs   inactive               0               0               0    0.00%\n'}
ONBOOT = ['name: storage-01', 'onboot: 1', 'startup: order=2,up=30']
TEMPLATE = (900, 'packer-base-debian-13.8.0-20261129130930', 'stopped', ['onboot: 1', 'template: 1'])


def autostart():
    # Not importlib: it would write a .pyc into the role, and test_crash_diagnostics_stay_removed reads every role file.
    path = ROLE / 'files/homelab-guest-autostart.py'
    module = types.ModuleType('homelab_guest_autostart')
    exec(compile(path.read_text(), str(path), 'exec'), module.__dict__)
    return module


class FakePve:
    """Stands in for qm and pvesm, and for the clock: sleep() only moves it. `storage` is one status per pvesm call;
    the last one repeats."""
    def __init__(self, guests, storage=('active',), start_rc=0, list_rc=0, started_meanwhile=()):
        self.guests = {vmid: {'name': name, 'status': status, 'config': config}
                       for vmid, name, status, config in guests}
        self.storage, self.start_rc, self.list_rc = list(storage), start_rc, list_rc
        self.started_meanwhile, self.calls, self.lines, self.now = set(started_meanwhile), [], [], 0.0

    def run(self, argv, timeout=30):
        self.calls.append((list(argv), timeout))
        done = lambda rc, out='', err='': subprocess.CompletedProcess(argv, rc, out, err)
        if argv[:2] == ['qm', 'list']:
            rows = ''.join(f'{vmid:>10} {g["name"]:<20} {g["status"]:<10} 1024               4.00 0         \n'
                           for vmid, g in sorted(self.guests.items()))
            return done(self.list_rc, '' if self.list_rc else QM_LIST_HEAD + rows,
                        'ipcc_send_rec[1] failed: Connection refused\n' if self.list_rc else '')
        if argv[:2] == ['qm', 'status']:
            return done(0, f'status: {self.guests[int(argv[2])]["status"]}\n')
        if argv[:2] == ['qm', 'config']:
            return done(0, ''.join(line + '\n' for line in self.guests[int(argv[2])]['config']))
        if argv[:2] == ['qm', 'start']:
            err = "trying to acquire lock...\nstorage 'k3s-block' is not online\n" if self.start_rc else ''
            return done(self.start_rc, '', err)
        if argv[:2] == ['pvesm', 'status']:
            status = self.storage.pop(0) if len(self.storage) > 1 else self.storage[0]
            if status == 'active':  # someone may start a guest by hand while the script waits
                for vmid in self.started_meanwhile:
                    self.guests[vmid]['status'] = 'running'
            return done(0, PVESM_HEAD + PVESM_ROW[status])
        raise AssertionError(f'unexpected command {argv}')

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def main(self, limit_s=1800):
        module = autostart()
        module.run, module.time, module.say = self.run, self, self.lines.append
        return module.main(['k3s-block', str(limit_s)])

    def argvs(self, *prefix):
        return [argv for argv, _ in self.calls if argv[:len(prefix)] == list(prefix)]


class GuestAutostart(unittest.TestCase):
    def test_a_normal_boot_starts_nothing_and_never_asks_for_the_storage(self):
        pve = FakePve([(100, 'truenas', 'running', ['onboot: 1']), (101, 'storage-01', 'running', ONBOOT), TEMPLATE])
        self.assertEqual(pve.main(), 0)
        self.assertEqual(pve.lines, ['autostart: nothing to start'])
        self.assertFalse(pve.argvs('pvesm') + pve.argvs('qm', 'start'))

    def test_a_refused_guest_starts_once_the_storage_is_active(self):
        pve = FakePve([(101, 'storage-01', 'stopped', ONBOOT), TEMPLATE], storage=('inactive', 'inactive', 'active'))
        self.assertEqual(pve.main(), 0)
        self.assertEqual(pve.lines, ['autostart: waiting for storage k3s-block, guests 101', 'autostart: started 101'])
        self.assertEqual(pve.argvs('qm', 'start'), [['qm', 'start', '101']])
        self.assertEqual(pve.argvs('pvesm'), [['pvesm', 'status', '--storage', 'k3s-block']] * 3)
        self.assertEqual(pve.now, 30)  # two waits of 15 s; an active storage costs no wait
        self.assertEqual(dict((argv[1], timeout) for argv, timeout in pve.calls),
                         {'list': 30, 'status': 30, 'config': 30, 'start': 600})

    def test_guests_start_in_vmid_order_and_the_lines_name_them_all(self):
        pve = FakePve([(202, 'kube-worker-02', 'stopped', ['onboot: 1']), (101, 'storage-01', 'stopped', ONBOOT)])
        self.assertEqual(pve.main(), 0)
        self.assertEqual(pve.lines, ['autostart: waiting for storage k3s-block, guests 101 202',
                                     'autostart: started 101', 'autostart: started 202'])

    def test_an_inactive_storage_never_starts_a_guest_and_the_limit_ends_the_wait(self):
        pve = FakePve([(101, 'storage-01', 'stopped', ONBOOT)], storage=('inactive',))
        self.assertEqual(pve.main(), 2)
        self.assertEqual(pve.lines, ['autostart: waiting for storage k3s-block, guests 101',
                                     'autostart: gave up after 1800 s, storage k3s-block not active, guests 101'])
        self.assertFalse(pve.argvs('qm', 'start'))
        self.assertEqual(pve.now, 1800)

    def test_only_a_stopped_unlocked_onboot_guest_that_is_no_template_is_started(self):
        pve = FakePve([(101, 'storage-01', 'stopped', ONBOOT),
                       (200, 'kube-master-01', 'stopped', ['onboot: 1', 'lock: backup']),
                       (201, 'kube-worker-01', 'stopped', ['name: kube-worker-01']),
                       (202, 'kube-worker-02', 'running', ['onboot: 1']),
                       (300, 'runner', 'stopped', ['onboot: 0']), TEMPLATE])
        self.assertEqual(pve.main(), 0)
        self.assertEqual(pve.argvs('qm', 'start'), [['qm', 'start', '101']])
        self.assertEqual(pve.lines[0], 'autostart: waiting for storage k3s-block, guests 101')

    def test_a_guest_someone_started_during_the_wait_is_left_alone(self):
        pve = FakePve([(101, 'storage-01', 'stopped', ONBOOT)], storage=('inactive', 'active'), started_meanwhile=[101])
        self.assertEqual(pve.main(), 0)
        self.assertFalse(pve.argvs('qm', 'start'))
        self.assertEqual(pve.lines[-1], 'autostart: skipped 101, it is no longer stopped and unlocked')

    def test_a_failed_start_is_reported_and_the_next_guest_still_starts(self):
        pve = FakePve([(101, 'storage-01', 'stopped', ONBOOT), (202, 'kube-worker-02', 'stopped', ['onboot: 1'])],
                      start_rc=255)
        self.assertEqual(pve.main(), 1)
        self.assertEqual(pve.lines[1:], ["autostart: start 101 failed: storage 'k3s-block' is not online",
                                         "autostart: start 202 failed: storage 'k3s-block' is not online"])

    def test_a_failed_guest_list_is_a_failure_not_a_quiet_boot(self):
        pve = FakePve([(101, 'storage-01', 'stopped', ONBOOT)], list_rc=255)
        self.assertEqual(pve.main(), 1)
        self.assertEqual(pve.lines, ['autostart: qm list failed: ipcc_send_rec[1] failed: Connection refused'])
        self.assertFalse(pve.argvs('qm', 'start'))

    def test_a_command_that_hangs_or_is_missing_reads_as_failed(self):
        module = autostart()
        self.assertEqual(module.run(['sleep', '5'], timeout=0.1).returncode, 124)
        self.assertEqual(module.run(['/nonexistent/qm', 'list']).returncode, 124)

    def test_role_installs_and_enables_the_unit_but_never_starts_it(self):
        names = [t['name'] for t in tasks()]
        script = task('Install the guest auto-start script')['ansible.builtin.copy']
        self.assertEqual((script['src'], script['dest'], script['mode']),
                         ('homelab-guest-autostart.py', '/usr/local/sbin/homelab-guest-autostart', '0755'))
        unit = task('Install the guest auto-start unit')['ansible.builtin.copy']
        self.assertEqual((unit['src'], unit['dest'], unit['mode']), (
            'homelab-guest-autostart.service', '/etc/systemd/system/homelab-guest-autostart.service', '0644'))
        enable = task('Enable the guest auto-start unit for the next boot')
        self.assertEqual(enable['ansible.builtin.systemd'],
                         {'name': 'homelab-guest-autostart.service', 'enabled': True, 'daemon_reload': True})
        self.assertNotIn('notify', enable)
        order = [names.index(n) for n in ('Set guest startup order and delay', 'Install the guest auto-start script',
                                          'Install the guest auto-start unit',
                                          'Enable the guest auto-start unit for the next boot')]
        self.assertEqual(order, sorted(order))

    def test_unit_runs_once_per_boot_after_pve_guests_and_never_holds_up_boot(self):
        unit = (ROLE / 'files/homelab-guest-autostart.service').read_text().splitlines()
        self.assertEqual(unit[0], '# Managed by ansible (proxmox_guest_startup).')
        for line in ('After=pve-guests.service', 'Type=simple', 'RemainAfterExit=yes', 'WantedBy=multi-user.target',
                     'ExecStart=/usr/local/sbin/homelab-guest-autostart k3s-block 1800'):
            self.assertIn(line, unit)
        self.assertFalse([line for line in unit if line.startswith(('Restart', 'Before=', 'Requires=', 'Wants='))])


if __name__ == '__main__':
    unittest.main()
