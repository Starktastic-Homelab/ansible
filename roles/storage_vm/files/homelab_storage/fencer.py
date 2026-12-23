"""storage-fencer: cut a hung worker off at the storage side, prove it, and only then taint it (ADR 0017).

run                                     the loop, every loop_seconds; SIGTERM is honoured between loops
fence NODE                              manual fence: steps 1-5 with bootID unknown, no taint of its own; prints the proof.
                                        A running fencer then finishes it (taint too, even under a hold) and settles the tag
unfence NODE --confirm-stopped          manual unfence; refused without --confirm-stopped (the VM must be stopped)
prove NODE                              read-only proof as JSON; exit 1 if any leg fails
restore-set                             make the nft set match the fence tags (no removals if a tag is unreadable)
status                                  fence tags, holds and bootID history as JSON

Every step is idempotent and the VG tag is the durable record, so a crash in a fence is finished by the next loop.
A fence tag starts unsettled (`fenced:<node>:unknown`) and is settled on the bootID of the first API read after the
storage is proven cut; each loop proves every tagged worker before it reads the API. A crash in an unfence after the
ACL is back is seen as a fence that fell off: the worker is cut again and needs one more reboot.
"""
import argparse
import json
import signal
import subprocess
import threading
import time

from . import config, fence_policy, host, kube, lio, lvm, metrics, nft, reconcile
from .ledger import FENCED, HOLD_FENCE, Cluster, tag_fenced

METRICS = 'storage-fencer'
NODES = '/api/v1/nodes'
VAS = '/apis/storage.k8s.io/v1/volumeattachments'
POLL_SECONDS = 1


def established(addr):
    """iSCSI connections from `addr` that are still open on this VM."""
    out = host.run(['ss', '-Htn', 'state', 'established', '( sport = :3260 )', 'dst', addr]).stdout
    return [line for line in out.splitlines() if line.strip()]


def proven(proof):
    return not any(proof['acl_present'].values()) and proof['addr_in_set'] and not proof['established']


def _foreign_va(vas, name, driver):
    return any(a['spec'].get('nodeName') == name and a['spec'].get('attacher') != driver for a in vas)


class Fencer:
    def __init__(self, cfg):
        self.cfg = cfg
        self.addrs = {w['name']: w['bridge_address'] for w in cfg['workers']}
        self.api = kube.Client(cfg['api_url'], cfg['token_file'], cfg['ca_file'])
        self.failures = 0
        self.api_errors = {'auth': 0, 'unreachable': 0}
        self.last_api_success = 0  # 0 until the first success, so StorageFencerBlind sees a series from the start
        self.active = set()
        self.acl_delete_started = {}  # worker -> time its ACL delete began; the delete waits out a stalled backend (F23)
        self.started = False  # until a loop reaches its decision: a restart is a gap this process did not watch
        self.unsettle_failed = set()  # a fell-off signal kept until the retag to unknown lands
        self.watch_start = None  # server time from which NotReady counts; reset by a failed read or a read gap (F18)
        self.last_read = None  # server time of the last successful read
        self.refusing = {}  # worker -> why this loop did not fence it; only workers that are not Ready and not fenced
        self.holds = None  # the hold tags this loop read; None until it has read them

    def worker(self, name):
        if name not in self.addrs:
            raise ValueError(f'{name} is not a configured worker')
        return self.addrs[name]

    def cluster(self):
        retained = lvm.vg_tags_only('retained')  # retained alone: a regen fault never reaches the fencer (F11)
        if not retained.present:
            raise RuntimeError('VG retained is missing: cannot read the fence tags')
        return Cluster.parse(retained.tags, 'retained')  # bad fence tags land in .errors; the valid ones still count

    def proof(self, lio_, name):
        addr, iqn = self.worker(name), lio.worker_iqn(name, self.cfg['initiator_prefix'])
        return {'acl_present': {t: iqn in lio_.acl_iqns(t) for t in sorted(lio_.targets())},
                'addr_in_set': nft.is_fenced(addr), 'established': established(addr)}

    def set_taint(self, name, present):
        n = self.api.get(f'{NODES}/{name}')[0]
        taints = kube.with_out_of_service(n, present)
        if taints != ((n.get('spec') or {}).get('taints') or []):
            self.api.patch_node_taints(name, taints, n['metadata']['resourceVersion'])
            host.log(f'{"tainted" if present else "untainted"} {name}')

    # The step functions run with host.LIO_LOCK held by the caller.

    def fence_steps(self, lio_, name, tagged, taint, report=False):
        """Fence steps 1-6 (6 only if `taint`); returns the proof. Steps 5 and 6 run only after a passing proof.

        `report` (the loop only): publish when the ACL delete started, since it cannot return before LIO has finished
        the worker's queued commands, which a stalled backend holds (StorageFenceDraining)."""
        addr = self.worker(name)
        if not tagged:
            lvm.vg_tags('retained', add=[tag_fenced(name, fence_policy.UNKNOWN)])
            host.log(f'fence {name}: tagged, bootID not settled yet')
        host.checkpoint('fence:1')
        nft.ensure_fenced(addr)
        host.checkpoint('fence:2')
        if report:
            self.active.add(name)  # tagged above or before this loop
            self.acl_delete_started[name] = int(time.time())
            self._report()
        try:
            deleted = lio_.delete_acl(lio.worker_iqn(name, self.cfg['initiator_prefix']))
        finally:
            if report:
                self.acl_delete_started.pop(name, None)
                self._report()
        for s in deleted:
            host.log(f'fence {name}: deleted ACL {s["target"]}: {s["info"]}')
        host.checkpoint('fence:3')
        deadline = time.monotonic() + self.cfg['proof_timeout_seconds']
        while not proven(p := self.proof(lio_, name)) and time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
        if not proven(p):
            host.log(f'error: fence {name}: proof failed, no taint: {json.dumps(p)}')
            return p
        host.log(f'fence {name}: proven')
        host.checkpoint('fence:4')
        lio_.save()
        host.checkpoint('fence:5')
        if taint:
            self.set_taint(name, True)
            host.checkpoint('fence:6')
        return p

    def _report(self):
        """A metrics fault never stops a fence."""
        try:
            self.write_metrics()
        except Exception as e:
            host.log(f'error: metrics: {e}')

    def unfence_steps(self, lio_, name, bootid):
        """Taint first (an API error reopens nothing), then ACLs, address, save, and the tag last."""
        addr = self.worker(name)
        self.set_taint(name, False)
        host.checkpoint('unfence:1')
        lio_.add_acl(lio.worker_iqn(name, self.cfg['initiator_prefix']))
        host.checkpoint('unfence:2')
        nft.remove_fenced(addr)
        host.checkpoint('unfence:3')
        lio_.save()
        host.checkpoint('unfence:4')
        lvm.vg_tags('retained', delete=[tag_fenced(name, bootid)])
        host.log(f'unfenced {name}')
        host.checkpoint('unfence:5')

    def _api_error(self, e):
        self.api_errors['auth' if isinstance(e, kube.ApiAuthError) else 'unreachable'] += 1
        host.log(f'error: API: {e}')

    def _attempt(self, what, fn):
        try:
            if fn() is False:
                self.failures += 1
        except kube.ApiError as e:
            self._api_error(e)
            self.failures += 1
        except Exception as e:
            host.log(f'error: {what}: {e}')
            self.failures += 1

    def loop_once(self):
        try:
            # Per loop: a loop that reaches no decision (blind, lock wait, error) shows no refusal and, if it did not
            # read the tags, no hold either. StorageFencerBlind and StorageFenceFailed cover those loops.
            self.refusing, self.holds = {}, None
            # The API is read after the lock wait (a reconcile or a proof poll can hold it for minutes), so the
            # decision never acts on a reading older than the lock wait.
            try:
                with host.LIO_LOCK:  # one-at-a-time and the tags hold for the whole decision
                    try:
                        # Proved before the read: any boot that could have mounted had posted its bootID by then.
                        opened = self._opening_proofs(lio.Lio())
                        try:
                            nodes, server_time = self.api.get(NODES)
                            vas = self.api.get(VAS)[0]['items']
                        except kube.ApiError as e:
                            self._api_error(e)  # blind: no lio write, nft write or taint call
                            self.watch_start = None  # what the API shows after a gap may be stale
                            return
                        self.last_api_success = int(time.time())
                        # A gap of more than 3 loops (lock wait, error before the read, API restart) restarts the watch.
                        gap = self.last_read is not None and \
                            (server_time - self.last_read).total_seconds() > 3 * self.cfg['loop_seconds']
                        if self.watch_start is None or gap:
                            self.watch_start = server_time
                        self.last_read = server_time
                        self._decide_and_act(nodes['items'], vas, server_time, opened)
                    except Exception as e:
                        host.log(f'error: loop: {e}')
                        self.failures += 1
            except TimeoutError as e:  # only the lock wait: the body catches its own errors. A failed loop, never a hang
                host.log(f'error: loop: {e}')
                self.failures += 1
        finally:
            self.write_metrics()

    def _opening_proofs(self, lio_):
        """{tagged worker: True (still cut) | False (not cut) | None (the proof failed to run)}."""
        cluster = self.cluster()
        self.holds = cluster.holds()  # this loop's one tag read before the API: a second vgs is not needed
        fenced = cluster.fenced()
        tagged = sorted(n for n in fenced if n in self.addrs)
        self.unsettle_failed &= {n for n, b in fenced.items() if b != fence_policy.UNKNOWN}
        if not self.started:
            return dict.fromkeys(tagged, False)  # nothing saw the gap before this process
        opened = dict.fromkeys(self.unsettle_failed, False)
        for name in tagged:
            if name in opened:
                continue
            try:
                opened[name] = proven(self.proof(lio_, name))
            except Exception as e:
                host.log(f'error: fence {name}: opening proof: {e}')
                opened[name] = None
        # Kept until the retag lands: a blind or failed loop before _settle must not lose a seen fall-off.
        self.unsettle_failed |= {n for n in tagged if opened[n] is False and fenced[n] != fence_policy.UNKNOWN}
        return opened

    def _settle(self, cluster, by_name, opened):
        """Un-settle a tag whose cut fell off; settle an unknown one on the bootID read after a passing proof."""
        unknown = fence_policy.UNKNOWN
        for name, tagged in sorted(cluster.fenced().items()):
            if name not in self.addrs:
                continue
            b = fence_policy._boot_id(by_name[name]) if name in by_name else unknown
            if tagged != unknown and opened.get(name) is False:
                new, msg = unknown, 'unsettled'
            elif tagged == unknown and opened.get(name) is True and not cluster.errors and b != unknown and \
                    FENCED.match(tag_fenced(name, b)):
                new, msg = b, f'settled on bootID {b}'
            else:
                continue

            if new == unknown:
                self.unsettle_failed.add(name)  # the next opening proof could pass with the tag still settled

            def retag():  # one vgchange: never zero tags, never two
                lvm.vg_tags('retained', add=[tag_fenced(name, new)], delete=[tag_fenced(name, tagged)])
                host.log(f'fence {name}: {msg}')
            self._attempt(f'fence {name}', retag)
        return self.cluster()

    def _decide_and_act(self, nodes, vas, server_time, opened):
        by_name = {n['metadata']['name']: n for n in nodes if n['metadata']['name'] in self.addrs}
        cluster = self._settle(self.cluster(), by_name, opened)
        self.started = True
        fenced = cluster.fenced()
        self.active = set(fenced)  # a mid-loop metrics write must not show a fenced worker as 0
        history = fence_policy.BootHistory.load(fence_policy.HISTORY_PATH)
        v = fence_policy.evaluate(nodes, vas, cluster, history, self.cfg, server_time, opened, self.watch_start)
        # Before the fence steps, so their mid-loop metrics writes carry it. A fenced worker's reason is only logged.
        self.refusing = {n: r for n, r in v.reasons.items() if n not in fenced}
        if cluster.errors:
            # Re-apply the valid fences only: a bad tag may stand for a fenced worker, so nothing is relaxed or added.
            for e in cluster.errors:
                host.log(f'error: {e}: no new fence or unfence until the tags are fixed')
            self.failures += 1
            v.continue_fence, v.fence, v.unfence = sorted(v.continue_fence + v.unfence), None, []
        lio_ = lio.Lio()
        for name in v.continue_fence:
            # Steps 2-6 again, holds or not (a hold only blocks new fences); a foreign VA still blocks the taint, which
            # would force-detach a disk this fence proves nothing about (ADR 0017 "It is level-triggered").
            taint = not _foreign_va(vas, name, self.cfg['csi_driver'])
            self._attempt(f'fence {name}', lambda: proven(self.fence_steps(lio_, name, True, taint, report=True)))
        if v.fence:
            host.log(f'fence {v.fence}: NotReady past {self.cfg["not_ready_seconds"]} s')
            self._attempt(f'fence {v.fence}', lambda: proven(self.fence_steps(lio_, v.fence, False, True, report=True)))
        for name in v.unfence:
            self._attempt(f'unfence {name}', lambda: self.unfence_steps(lio_, name, fenced[name]))
        for name, reason in sorted(v.reasons.items()):
            host.log(f'{name}: {reason}')
        self.active = set(self.cluster().fenced())
        for name, n in sorted(by_name.items()):
            if name not in self.active:  # any Ready state; a fenced worker's history is frozen
                history.record(name, fence_policy._boot_id(n))
        history.save(fence_policy.HISTORY_PATH)

    def write_metrics(self):
        samples = [('storage_fence_active', {'node': w}, int(w in self.active)) for w in sorted(self.addrs)]
        samples += [('storage_fence_failures_total', {}, self.failures),
                    ('storage_fencer_last_api_success_timestamp_seconds', {}, self.last_api_success)]
        samples += [('storage_fence_acl_delete_started_timestamp_seconds', {'node': w},
                     self.acl_delete_started.get(w, 0)) for w in sorted(self.addrs)]
        samples += [('storage_fencer_api_errors_total', {'code': c}, n) for c, n in sorted(self.api_errors.items())]
        # apps alerts on both (StorageFencerRefusing names the two waiting reasons): keep names and labels in step.
        samples += [('storage_fencer_refusing', {'node': n, 'reason': r}, 1) for n, r in sorted(self.refusing.items())]
        if self.holds is not None:
            samples.append(('storage_hold_fence', {}, int(HOLD_FENCE in self.holds)))
        metrics.write(METRICS, samples)

    def run(self):
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())  # a fence in progress finishes first
        while not stop.is_set():
            self.loop_once()
            stop.wait(self.cfg['loop_seconds'])
        return 0

    # Manual commands. They never write the metrics textfile: its counters belong to the running loop.

    def manual_fence(self, name):
        """No API read: the tag is unknown (or an existing one is kept), and a running loop settles it."""
        self.worker(name)
        with host.LIO_LOCK:
            fenced = self.cluster().fenced()
            if name in fenced:
                host.log(f'fence {name}: already tagged with bootID {fenced[name]}; keeping that tag')
            p = self.fence_steps(lio.Lio(), name, name in fenced, taint=False)
        print(json.dumps(p))
        return 0 if proven(p) else 1

    def manual_unfence(self, name, confirm_stopped):
        self.worker(name)
        with host.LIO_LOCK:
            cluster = self.cluster()
            if cluster.errors:
                raise ValueError('; '.join(cluster.errors) + ': fix the fence tags on VG retained before an unfence')
            fenced = cluster.fenced()
            if name not in fenced:
                print(f'{name} is not fenced')
                return 0
            # Even a settled tag: its boot may be hung, and the loop keeps it cut on purpose (F8).
            if not confirm_stopped:
                print(f'{name} is fenced with bootID {fenced[name]}; an unfence reopens storage to whatever runs '
                      'there. On the Proxmox host run `qm status <vmid> --verbose` and check it says stopped (a paused '
                      'VM shows running with qmpstatus: paused), then rerun with --confirm-stopped. A worker that '
                      'rebooted and is Ready needs nothing: the running fencer unfences it.')
                return 1
            self.unfence_steps(lio.Lio(), name, fenced[name])
        return 0

    def prove(self, name):
        p = self.proof(lio.Lio(), name)
        print(json.dumps(p))
        return 0 if proven(p) else 1

    def status(self):
        cluster = self.cluster()
        history = fence_policy.BootHistory.load(fence_policy.HISTORY_PATH)
        print(json.dumps({'fenced': cluster.fenced(), 'holds': sorted(cluster.holds()), 'history': history._data,
                          **({'errors': cluster.errors} if cluster.errors else {})}))
        return 1 if cluster.errors else 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='storage-fencer')
    p.add_argument('--config', default=str(config.PATH))
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('run')
    sub.add_parser('fence').add_argument('node')
    u = sub.add_parser('unfence')
    u.add_argument('node')
    u.add_argument('--confirm-stopped', action='store_true')
    sub.add_parser('prove').add_argument('node')
    sub.add_parser('restore-set')
    sub.add_parser('status')
    args = p.parse_args(argv)
    try:
        cfg = config.load(args.config)
        host.CONFIG = cfg
        if args.cmd == 'restore-set':
            return reconcile.restore_set(cfg)
        fz = Fencer(cfg)
        if args.cmd == 'run':
            return fz.run()
        if args.cmd == 'fence':
            return fz.manual_fence(args.node)
        if args.cmd == 'unfence':
            return fz.manual_unfence(args.node, args.confirm_stopped)
        if args.cmd == 'prove':
            return fz.prove(args.node)
        return fz.status()
    except (config.ConfigError, kube.ApiError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        host.log(f'error: {e}')
        return 1
