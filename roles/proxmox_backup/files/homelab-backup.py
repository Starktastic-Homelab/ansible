#!/usr/bin/env python3
"""Host-side backup: back up the newest replicated snapshots and read-only NFS shares with restic, and report
to healthchecks.io.

Usage: homelab-backup {backup|maint|health}. Managed by the ansible role proxmox_backup.
"""
import fcntl
import fnmatch
import glob
import json
import os
import subprocess
import sys
import re
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

CONF = Path('/etc/homelab-backup.d')
SECRETS = Path('/etc/homelab-backup')
MOUNT_ROOT = Path('/srv/backup-src')
PROC_MOUNTS = Path('/proc/mounts')
LOCK = Path('/run/lock/homelab-backup.lock')
PSTORE = Path('/var/lib/systemd/pstore')  # systemd-pstore archives each kernel crash here at boot
# node-exporter's textfile directory (role proxmox_node_exporter); apps pve.yaml alerts on these metrics.
TEXTFILE = Path('/var/lib/prometheus/node-exporter')
LOG = []
CHOWN_PROBLEMS = []  # a failed chown inside restic()'s finally cannot raise; main() reports these
# soft: reads fail with EIO once the connection drops instead of blocking. A server that hangs while still
# connected never times out over NFSv4; the unit's TimeoutStartSec bounds that.
NFS_OPTIONS = 'ro,soft,nfsvers=4.1,nosuid,nodev,noexec'
CHECKS = {'backup': 'HC_BACKUP', 'maint': 'HC_MAINT', 'health': 'HC_HEALTH'}
# The Terraform state bucket is written from the CI box: bound what root on this host stages from it.
MAX_STATES = 16


class Refused(Exception):
    """A precondition failed; nothing is uploaded."""


def log(message):
    LOG.append(message)
    print(message, flush=True)


def run(argv, text=True, env=None):
    log('$ ' + ' '.join(argv))
    return subprocess.run(argv, capture_output=True, text=text, env={**os.environ, **env} if env else None)


def sh(argv, env=None):
    result = run(argv, env=env)
    if result.returncode:
        error = RuntimeError(f'{" ".join(argv[:2])} exited {result.returncode}: {result.stderr.strip()[-500:]}')
        error.returncode = result.returncode  # upload() tells restic's incomplete snapshot (3) from a failure
        raise error
    return result.stdout


def ping(url, suffix='', body=''):
    if not url:
        return
    try:
        urllib.request.urlopen(url + suffix, data=body.encode()[-100_000:], timeout=15)
    except Exception as error:  # a lost ping shows up on healthchecks.io; the message may contain the secret URL
        log(f'ping failed: {type(error).__name__}')


def newest_snapshot(zfs_list, dataset, prefix='auto-'):
    snapshots = []
    for line in zfs_list.splitlines():
        name, _, created = line.partition('\t')
        parent, _, snap = name.partition('@')
        if parent == dataset and snap.startswith(prefix):
            snapshots.append((int(created), name))
    if not snapshots:
        raise LookupError(f'no {prefix}* snapshot of {dataset}')
    created, name = max(snapshots)
    return name, created


def is_stale(created, now, max_age_s):
    return now - created > max_age_s


def dump_problems(entries, now, rules):
    problems = []
    for rule in rules:
        matched = [e for e in entries if fnmatch.fnmatch(e[0], rule['glob'])]
        if len(matched) < rule['min_count']:
            problems.append(f'missing: fewer than {rule["min_count"]} of {rule["glob"]}')
            continue
        problems += [f'empty: {path}' for path, size, _ in matched if size == 0]
        age_h = (now - max(mtime for _, _, mtime in matched)) / 3600
        if age_h > rule['max_age_h']:
            problems.append(f'stale: newest {rule["glob"]} is {age_h:.0f} h old (limit {rule["max_age_h"]} h)')
    return problems


def restic_backup_argv(paths, excludes_file, tag):
    return ['backup', '--host', 'pve', '--tag', tag, '--exclude-file', excludes_file,
            '--exclude', str(SECRETS), *paths]


def stale_mounts(proc_mounts, root='/srv/backup-src'):
    points = [line.split()[1] for line in proc_mounts.splitlines() if len(line.split()) > 1]
    return sorted((p for p in points if p.startswith(root.rstrip('/') + '/')), reverse=True)


# Local-repo subcommands that write. restic runs as root and writes 0600/0700 files, which would lock out
# rest-server (its own user) from the new packs and locks.
LOCAL_WRITES = ('forget', 'prune', 'check', 'unlock', 'copy')


def chown_local(cfg):
    local = cfg['retained']
    result = run(['chown', '-R', f'{local["rest_user"]}:', local['repo']])
    if result.returncode:
        CHOWN_PROBLEMS.append(f'chown of {local["repo"]} failed ({result.returncode}): {result.stderr.strip()[-200:]}')


def restic(cfg, *args, repo='offsite'):
    env = {'RESTIC_CACHE_DIR': f'/{cfg["pool"]}/cache'}  # env per call: the two repositories never mix
    if repo == 'local':
        local = cfg['retained']
        env.update(RESTIC_REPOSITORY=local['repo'], RESTIC_PASSWORD_FILE=str(SECRETS / 'retained.pass'))
        try:
            return sh(['restic', *args], env)
        finally:
            if args[0] in LOCAL_WRITES:
                chown_local(cfg)
    sftp = f'sftp.command=ssh -F {CONF}/ssh_config storagebox -s sftp'
    env.update(RESTIC_REPOSITORY=cfg['repository'], RESTIC_PASSWORD_FILE=str(SECRETS / 'restic.pass'))
    try:
        return sh(['restic', '-o', sftp, *args], env)
    finally:
        if '--from-repo' in args:  # copy reads the local repository as root and leaves its locks there
            chown_local(cfg)


def clear_stale_locks(cfg):
    # A run killed by a crash leaves its repository lock, and maint's exclusive lock then fails on it. Safe here:
    # main() holds the backup flock, so no restic of ours is running; plain unlock keeps other hosts' live locks.
    restic(cfg, 'unlock')


def crash_problems(max_age_s=None):
    """The host rebooted after a kernel crash. Backups stop until someone reads the record and moves it away, so a
    crash the backup itself sets off (2026-11-10, ZFS arc_evict) costs one reboot, not one every night. With
    max_age_s, only records archived (at boot) that recently count."""
    if not PSTORE.is_dir():
        return []
    cutoff = time.time() - max_age_s if max_age_s else 0
    records = sorted(p.name for p in PSTORE.iterdir() if p.stat().st_mtime > cutoff)
    return [f'kernel crash record in {PSTORE}: {", ".join(records)}. The host rebooted after a kernel crash; backups '
            f'stay off until the record is read, copied elsewhere and removed from {PSTORE}.'] if records else []


def write_metrics(mode, problems, now):
    """Textfile metrics for the apps pve alerts. Every run writes the crash-record count (all records, whatever their
    age: health's 3 h window hid the 2026-12-17 crash). Only a clean run refreshes its mode's success timestamp, so a
    failing mode goes stale. A write failure is logged, never a problem: metrics must not stop backups, and the
    staleness alert catches a writer that stopped. A missing directory means node-exporter is not installed."""
    try:
        _write_metrics(mode, problems, now)
    except OSError as error:
        log(f'metrics write failed: {type(error).__name__}')


def _write_metrics(mode, problems, now):
    records = len(list(PSTORE.iterdir())) if PSTORE.is_dir() else 0
    files = {'homelab-backup-crash.prom': (
        '# HELP homelab_backup_crash_records Kernel crash records in /var/lib/systemd/pstore.\n'
        '# TYPE homelab_backup_crash_records gauge\n'
        f'homelab_backup_crash_records {records}\n')}
    if not problems:
        files[f'homelab-backup-{mode}.prom'] = (
            '# HELP homelab_backup_last_success_timestamp_seconds Last homelab-backup run without problems.\n'
            '# TYPE homelab_backup_last_success_timestamp_seconds gauge\n'
            f'homelab_backup_last_success_timestamp_seconds{{mode="{mode}"}} {int(now)}\n')
    for name, text in files.items():
        # A .tmp name, then a rename: node-exporter reads only *.prom, never a half-written file.
        with tempfile.NamedTemporaryFile('w', dir=TEXTFILE, suffix='.tmp', delete=False) as stream:
            stream.write(text)
        os.chmod(stream.name, 0o644)
        os.replace(stream.name, TEXTFILE / name)


def pool_problems(cfg):
    pool = cfg['pool']
    # An idle pool can read ONLINE for hours after the cable is pulled, until some I/O touches it.
    # .get: on the first deploy the script is installed before the sources.json that names the disk.
    if cfg.get('disk') and not Path(cfg['disk']).exists():
        return [f'backup disk {cfg["disk"]} is missing; check the USB cable, then see the backup runbook']
    health = run(['zpool', 'list', '-H', '-o', 'health', pool])
    if health.returncode or health.stdout.strip() != 'ONLINE':
        return [f'pool {pool} is not ONLINE: {(health.stdout + health.stderr).strip()}']
    # restic would otherwise create its cache on the host root disk.
    if run(['zfs', 'get', '-H', '-o', 'value', 'mounted', f'{pool}/cache']).stdout.strip() != 'yes':
        return [f'{pool}/cache is not mounted']
    return []


def snapshot_listing(cfg):
    return sh(['zfs', 'list', '-Hp', '-t', 'snapshot', '-o', 'name,creation', '-r', cfg['pool']])


def fresh_snapshot(cfg, listing, dataset):
    name, created = newest_snapshot(listing, dataset)
    if is_stale(created, int(time.time()), cfg['max_replica_age_h'] * 3600):
        raise Refused(f'{name} is {(time.time() - created) / 3600:.1f} h old; replication is behind')
    return name


def unmount_all():
    for point in stale_mounts(PROC_MOUNTS.read_text(), str(MOUNT_ROOT)):
        sh(['umount', point])


def mount_point(name):
    target = MOUNT_ROOT / name
    target.mkdir(parents=True, exist_ok=True)
    MOUNT_ROOT.chmod(0o700)  # tnrepl has a shell here; mounted sources stay root-only
    return str(target)


def upload(cfg, paths, tag):
    """One restic snapshot. Exit 3 still writes it, minus files it couldn't read: report that and carry on."""
    try:
        out = restic(cfg, *restic_backup_argv(paths, str(CONF / 'excludes.txt'), tag))
    except RuntimeError as error:
        if getattr(error, 'returncode', None) != 3:
            raise
        return [f'{tag} snapshot is incomplete; restore from an older one if those files matter: {error}']
    # restic's own figure for what this snapshot added; the weekly vzdump increment is judged by it.
    for line in out.splitlines():
        if line.startswith('Added to the repository'):
            log(f'{tag}: {line}')
    return []


def mount_shares(cfg):
    mounted, problems = [], []
    for share in cfg['nfs_sources']:
        target = mount_point(share['mount'])
        try:
            sh(['mount', '-t', 'nfs', '-o', NFS_OPTIONS, share['share'], target])
        except RuntimeError as error:
            problems.append(str(error))
            continue
        if (Path(target) / share['marker']).exists():
            mounted.append(target)
        else:
            problems.append(f'{share["share"]} has no {share["marker"]}; refusing to back up an empty share')
    return mounted, problems


def mirror(cfg):
    problems = []
    for url in cfg['git_repos']:
        target = Path(cfg['git_dir']) / url.rstrip('/').rsplit('/', 1)[-1]
        argv = ['git', '-C', str(target), 'remote', 'update', '--prune'] if target.exists() else \
            ['git', 'clone', '--mirror', url, str(target)]
        if run(argv).returncode:
            problems.append(f'git mirror failed: {url}')
    return problems


def s3_argv(cfg, key=None):
    """curl signs with the read-only Garage key in garage.curlrc (-K), so the key never shows in argv or the log."""
    s3 = cfg['tfstate_s3']
    url = f'{s3["endpoint"].rstrip("/")}/{s3["bucket"]}' + (f'/{quote(key, safe="/")}' if key else '?list-type=2')
    return ['curl', '-q', '-fsS', '--max-time', '120', '--max-filesize', '16M', '-K', str(SECRETS / 'garage.curlrc'),
            '--aws-sigv4', f'aws:amz:{s3["region"]}:s3', url]


def state_keys(listing):
    """The *.tfstate keys in an S3 ListObjectsV2 reply, and whether it may be incomplete (not marked IsTruncated
    false). Raises ParseError on non-XML."""
    root = ET.fromstring(listing)
    texts = lambda name: [e.text or '' for e in root.iter() if e.tag.rpartition("}")[2] == name]
    return [key for key in texts('Key') if key.endswith('.tfstate')], texts('IsTruncated') != ['false']


def state_problem(text):
    try:
        state = json.loads(text)
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        return 'not JSON'
    if not (isinstance(state, dict) and state.get('version') == 4 and isinstance(state.get('lineage'), str)
            and state['lineage'] and isinstance(state.get('serial'), int)):
        return 'not Terraform state (version 4 with a lineage and a serial)'
    return None


def stage_state(cfg, base, key):
    """Fetch one state and atomically replace its staged copy. Returns the problem, or None."""
    if Path(key).is_absolute() or '..' in Path(key).parts:
        return f'refused: the key leaves {base}'
    target = base / key
    if not target.exists() and len(list(base.rglob('*.tfstate'))) >= MAX_STATES:
        return f'refused: {base} already holds {MAX_STATES} states'
    fetched = run(s3_argv(cfg, key), text=False)  # bytes: the staged copy must match the bucket's exactly
    if fetched.returncode:
        return f'curl exited {fetched.returncode}: {fetched.stderr.decode(errors="replace").strip()[-300:]}'
    if problem := state_problem(fetched.stdout):
        return problem
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f'.{target.name}.tmp')
    try:
        temp.write_bytes(fetched.stdout)
        temp.chmod(0o600)
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)  # else the next daily snapshot carries it
        raise
    return None


def tfstate(cfg):
    """Copy every Terraform state in Garage (VM300) into MOUNT_ROOT/tfstate, which the daily snapshot already holds.
    A failure keeps the last good copy and never stops the uploads. Problems name the key (repr, so a key can't
    forge a line) and the reason, never the state: the log goes to healthchecks.io."""
    base = MOUNT_ROOT / 'tfstate'
    try:
        base.mkdir(parents=True, exist_ok=True)
        base.chmod(0o700)  # tnrepl has a shell here, and state can hold secrets
        listing = run(s3_argv(cfg), text=False)
        if listing.returncode:
            return [f'terraform state: listing failed, curl exited {listing.returncode}: '
                    f'{listing.stderr.decode(errors="replace").strip()[-300:]}']
        # shortcut: first page only (1000 keys), paginate if a bucket ever nears that
        keys, truncated = state_keys(listing.stdout)
    except Exception as error:  # anything the bucket (or an old sources.json) holds must not skip the uploads
        return [f'terraform state: listing failed: {type(error).__name__}']
    if truncated:
        return ['terraform state: the bucket listing is truncated or not marked complete; nothing copied']
    if not keys:
        return ['terraform state: no *.tfstate object in the bucket']
    if len(keys) > MAX_STATES:
        return [f'terraform state: {len(keys)} states in the bucket, over {MAX_STATES}; nothing copied']
    problems = []
    for key in keys:
        try:
            problem = stage_state(cfg, base, key)
        except Exception as error:  # one bad key holds back neither the others nor the uploads
            problem = type(error).__name__
        if problem:
            problems.append(f'terraform state: {key!r} kept its last good copy: {problem}')
    return problems


def backup(cfg):
    if problems := crash_problems() + pool_problems(cfg):
        raise Refused('; '.join(problems))
    unmount_all()
    try:
        listing = snapshot_listing(cfg)
        for source in cfg['sources']:
            dataset = source['dataset']
            if source['raw_key'] and sh(['zfs', 'get', '-H', '-o', 'value', 'keystatus', dataset]).strip() != 'available':
                sh(['zfs', 'load-key', '-L', f'file://{SECRETS}/apps.key', dataset])
            sh(['mount', '-t', 'zfs', '-o', 'ro', fresh_snapshot(cfg, listing, dataset), mount_point(source['mount'])])
        clear_stale_locks(cfg)  # after the freshness refusals, so a refused run never touches the repository
        problems = mirror(cfg) + tfstate(cfg) + upload(cfg, [str(MOUNT_ROOT), '/etc', cfg['git_dir'], '/root'], 'daily')
        if dumps := glob.glob(cfg['vzdump_glob']):
            problems += upload(cfg, [max(dumps, key=os.path.getmtime)], 'vzdump')
        # Shares go last, in their own snapshot, so a slow or broken share can't hold back the uploads above.
        shares, share_problems = mount_shares(cfg)
        entries = []
        for rule in cfg['dump_rules']:  # checked after the shares are mounted: some dumps live on them
            for path in glob.glob(rule['glob']):
                stat = os.stat(path)
                entries.append((path, stat.st_size, int(stat.st_mtime)))
        problems += share_problems + dump_problems(entries, int(time.time()), cfg['dump_rules'])
        if shares:
            problems += upload(cfg, shares, 'nfs')
        if cfg.get('retained', {}).get('enabled') and cfg['retained'].get('copy'):
            problems += copy_retained(cfg)
        return problems
    finally:
        unmount_all()


def copy_retained(cfg):
    """Copy the newest local snapshot of each retained path off-site. Per path, so snapshots that Sunday's off-site
    forget dropped are never sent again; regen snapshots are never copied."""
    local = cfg['retained']
    try:
        # --no-lock: read-only, and a root-owned lock would sit in the rest-server's repository.
        snapshots = json.loads(restic(cfg, 'snapshots', '--json', '--host', 'storage-01', '--tag', 'retained',
                                      '--no-lock', repo='local'))
        paths = sorted({path for s in snapshots for path in s['paths']})
    except (RuntimeError, ValueError, KeyError) as error:
        return [f'retained copy: listing the local repository failed: {error}']
    problems = []
    for path in paths:
        try:
            restic(cfg, 'copy', '--from-repo', local['repo'], '--from-password-file', str(SECRETS / 'retained.pass'),
                   '--host', 'storage-01', '--tag', 'retained', '--path', path, 'latest')
        except RuntimeError as error:
            problems.append(f'retained copy of {path} failed: {error}')
    return problems


def maint(cfg):
    if problems := crash_problems() + pool_problems(cfg):
        raise Refused('; '.join(problems))
    clear_stale_locks(cfg)
    # Group by tags: each weekly vzdump has a different path, so the default host,paths grouping keeps them all.
    group = ['--host', 'pve', '--group-by', 'host,tags']
    for tag in ('daily', 'nfs'):
        restic(cfg, 'forget', *group, '--tag', tag, '--keep-daily', '14', '--keep-weekly', '8', '--keep-monthly', '12')
    # Two: an upload that hits restic exit 3 still writes a vzdump snapshot, without the dump; keep the one before it.
    restic(cfg, 'forget', *group, '--tag', 'vzdump', '--keep-last', '2')
    if cfg.get('retained', {}).get('enabled') and cfg['retained'].get('copy'):
        restic(cfg, 'forget', '--host', 'storage-01', '--tag', 'retained', '--group-by', 'host,paths',
               '--keep-daily', '14', '--keep-weekly', '8', '--keep-monthly', '12')
    restic(cfg, 'prune')
    restic(cfg, 'check', '--read-data-subset', '5%')
    if cfg.get('retained', {}).get('enabled'):
        # Only storage-01's snapshots are pruned, and only here: rest-server is append-only for the VM.
        lock = ['--retry-lock', '30m']
        restic(cfg, 'unlock', repo='local')  # a killed storage-01 restic leaves locks; plain unlock keeps live ones
        restic(cfg, 'forget', *lock, '--host', 'storage-01', '--group-by', 'host,paths', '--keep-within', '14d',
               repo='local')
        restic(cfg, 'prune', *lock, repo='local')
        restic(cfg, 'check', *lock, '--read-data-subset', '5%', repo='local')
    return []


def parse_time(text):
    # restic prints nanoseconds; fromisoformat takes at most six fractional digits on older Pythons.
    return datetime.fromisoformat(re.sub(r'(\.\d{6})\d+', r'\1', text)).timestamp()


def retained_freshness(inventory, snapshots, now, max_age_h=8):
    """One problem per inventory id without a storage-01 snapshot of its path newer than max_age_h."""
    problems = []
    for entry in inventory:
        path = f'/srv/bk/{"retained" if entry["class"] == "retained" else "regen"}/{entry["id"]}'
        newest = max((parse_time(s['time']) for s in snapshots
                      if s.get('hostname') == 'storage-01' and path in s['paths']), default=None)
        if newest is None:
            problems.append(f'retained backup: no storage-01 snapshot of {path}')
        elif now - newest > max_age_h * 3600:
            problems.append(f'retained backup: newest snapshot of {path} is {(now - newest) / 3600:.0f} h old '
                            f'(limit {max_age_h} h)')
    return problems


def guest_problems():
    """One problem per guest that has onboot set and is not running. pve-guests starts each such guest once per boot,
    and homelab-guest-autostart.service (role proxmox_guest_startup) retries once the storage is up."""
    unit = run(['systemctl', 'show', '-p', 'SubState', '--value', 'homelab-guest-autostart.service'])
    if unit.stdout.strip() == 'running':  # up to 30 min after a boot with late NFS
        log('guest auto-start still waiting: guest check skipped')
        return []
    listing = run(['qm', 'list'])
    if listing.returncode:
        return ['guest check failed: ' + listing.stderr.strip()[-500:]]
    problems = []
    for row in (line.split() for line in listing.stdout.splitlines()):
        if len(row) > 2 and row[0].isdigit() and row[2] != 'running':
            config = run(['qm', 'config', row[0]]).stdout.splitlines()
            if 'onboot: 1' in config and 'template: 1' not in config:  # a locked guest is reported too
                problems.append(f'guest {row[0]} ({row[1]}) has onboot set and is {row[2]}')
    return problems


def health(cfg):
    # Recent records only: one email after a crash reboot, without holding the check down (and silent about new
    # problems) for as long as backups stay paused.
    # The guest check comes before the pool return below: a dead backup pool must not hide a stopped guest.
    problems = crash_problems(max_age_s=3 * 3600) + guest_problems()
    # Stop here when the pool is down: on a suspended pool zfs list, and zpool status across all pools, can block
    # for good, and a hung run sends no /fail. The other pools are checked again once this one is back.
    if pool := pool_problems(cfg):
        return problems + pool
    status = run(['zpool', 'status', '-x'])
    if status.stdout.strip() != 'all pools are healthy':
        problems.append('zpool status -x: ' + (status.stdout + status.stderr).strip()[-1000:])
    try:
        listing = snapshot_listing(cfg)
        for source in cfg['sources']:
            try:
                fresh_snapshot(cfg, listing, source['dataset'])
            except (LookupError, Refused) as error:
                problems.append(str(error))
    except RuntimeError as error:
        problems.append(str(error))
    if cfg.get('retained', {}).get('enabled'):
        # Self-heals ownership after a crash mid-run. Skipped while backup or maint holds the lock: a prune deletes
        # files under chown -R, which would report a false failure; their own chown runs when they finish.
        with open(LOCK, 'w') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log('local repository busy: ownership check skipped')
            else:
                chown_local(cfg)
        try:
            local = cfg['retained']
            inventory = json.loads(sh(['git', '--git-dir', local['inventory_git'], 'show',
                                       f'main:{local["inventory_path"]}']))
            # --no-lock: read-only, and a root-owned lock would sit in the rest-server's repository.
            snapshots = json.loads(restic(cfg, 'snapshots', '--json', '--host', 'storage-01', '--no-lock',
                                          repo='local'))
            problems += retained_freshness(inventory, snapshots, time.time())
        except (RuntimeError, ValueError, KeyError) as error:
            problems.append(f'retained backup check failed: {error}')
    return problems


def read_env(path):
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return {}
    pairs = (line.split('=', 1) for line in lines if '=' in line and not line.startswith('#'))
    return {key.strip(): value.strip().strip('"\'') for key, value in pairs}


def main(argv):
    if len(argv) != 1 or argv[0] not in CHECKS:
        print(__doc__, file=sys.stderr)
        return 2
    mode = argv[0]
    LOG.clear()
    CHOWN_PROBLEMS.clear()
    url = read_env(SECRETS / 'healthchecks.env').get(CHECKS[mode], '').strip()
    ping(url, '/start')
    try:
        with open(LOCK, 'w') as lock:
            if mode != 'health':  # backup and maint share mounts and the restic repository
                fcntl.flock(lock, fcntl.LOCK_EX)
            problems = globals()[mode](json.loads((CONF / 'sources.json').read_text()))
    except Exception as error:  # report every failure to healthchecks.io instead of dying silently
        problems = [f'{type(error).__name__}: {error}']
    problems += CHOWN_PROBLEMS
    for problem in problems:
        log('PROBLEM: ' + problem)
    write_metrics(mode, problems, time.time())
    ping(url, '/fail' if problems else '', '\n'.join(LOG[-50:]))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
