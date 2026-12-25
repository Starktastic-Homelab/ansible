# Backup and restore

Operator runbook for the host-side backup managed by the `proxmox_backup` role (`proxmox-backup.yml`), and for the
storage VM's own backup (`storage_vm` role, `storage-backup`) that feeds it. Run every command as root on `pve` unless
a step says otherwise; storage-01 steps run as root on the storage VM (from `pve` with `qm guest exec 101`, as in apps
`docs/runbooks/storage-vm-restore.md` "Where commands run"). Live Kubernetes steps (scaling an app) run from the runner.

## Overview

```mermaid
flowchart LR
    TN["TrueNAS<br/>apps/k3s-block, apps/pv"] -->|"snapshots + push replication<br/>(raw, still encrypted)"| USB["usbbk (portable SSD on pve)<br/>usbbk/tn/k3s-block, usbbk/tn/pv"]
    IM["TrueNAS main/immich"] -->|"read-only NFS"| PVE
    WS["homelab-ws (Pi)<br/>restic 02:30"] -->|"NFS"| HW["TrueNAS main/homelab-ws<br/>restic repository"]
    HW -->|"read-only NFS"| PVE
    VZ["vzdump VM100 + VM300"] --> USB
    GA["Garage on VM300<br/>bucket terraform-state"] -->|"S3, read-only key"| PVE
    USB --> PVE["homelab-backup<br/>(restic on pve)"]
    PVE -->|"SFTP, port 23"| SB["Hetzner Storage Box<br/>restic repository"]
    PVE -.->|pings| HC["healthchecks.io"]
    S1["storage-01 (VM 101)<br/>storage-backup, per LV"] -.->|"restic over HTTPS<br/>(not enabled yet)"| RS["rest-server on pve<br/>/usbbk/rest/storage-01/retained"]
    RS -.->|"nightly restic copy,<br/>tag retained only"| SB
```

- **Local copy (6 h RPO):** TrueNAS snapshots `apps/k3s-block` and `apps/pv` and pushes them over SSH (user
  `tnrepl`) into the encrypted pool `usbbk`. The replicas are raw sends, read-only, and need `apps.key` to mount.
  vzdump writes VM100 and VM300 to `usbbk-vz` (`/usbbk/vz/dump`, uncompressed `.vma`).
- **Immich:** its originals are not on `usbbk`. Local history is the TrueNAS snapshots of `main/immich`; the
  off-site copy is restic reading the share live over a read-only NFS mount (originals are write-once).
- **Workstation `homelab-ws` (the Pi):** a user timer runs restic on the Pi at 02:30 into its own repository on
  TrueNAS `main/homelab-ws` (NFS share 15, read-write for `10.9.9.12/32` only). The 04:30 run reads that
  repository over share 16 (read-only for pve) and uploads it in the `nfs` snapshot. It stays encrypted with the
  Pi's password (`~/.config/restic/homelab-ws.pass` on the Pi, copy in Ben's Keychain), which pve never holds.
- **Off-site copy (24 h RPO):** `/usr/local/sbin/homelab-backup backup` refuses a replica older than 8 h, mounts
  the newest `auto-*` snapshot of each replica read-only under `/srv/backup-src/`, mirrors the five repos into
  `/usbbk/git`, copies every `*.tfstate` object from Garage on VM300 into
  `/srv/backup-src/tfstate`, and uploads three restic snapshots, each with `--host pve`:

| Tag | Contents |
|---|---|
| `daily` | `/srv/backup-src/{k3s-block,pv}`, `/srv/backup-src/tfstate` (both Terraform states, from Garage with `garage.curlrc`), `/etc` (including `/etc/pve`), `/usbbk/git`, `/root`; minus `/etc/homelab-backup` and the excludes in `/etc/homelab-backup.d/excludes.txt` (the storage VM's regen disk `images/9998/vm-9998-disk-1.raw`, see **Re-initialise an excluded image**; Immich `thumbs/` and `encoded-video/`; `/etc/homelab-dispatch`, the workflow dispatch token, restorable from the vault) |
| `vzdump` | the newest `vzdump-qemu-300-*.vma` (Garage itself; the Terraform state's weekly fallback). The VM100 dump stays local. |
| `nfs` | `/srv/backup-src/immich` and `/srv/backup-src/homelab-ws` (the Pi's restic repository), uploaded last so a broken share can't hold back the others |

- **Deletion protection:** Storage Box automatic snapshots, weekly, managed only from the Hetzner Console.
- **Retained volumes (ADR 0017 in apps):** LVs on the storage VM's two data disks in `k3s-block`.
  `images/9998/vm-9998-disk-0.raw` holds VG `retained` and goes off-site in tag `daily`.
  `images/9998/vm-9998-disk-1.raw` holds VG `regen`, the five regenerable volumes, and is excluded. Task 5.7
  deleted every old Proxmox CSI image `images/9999/vm-9999-*.raw` on 2026-12-09/10, and their five excludes went
  with them. `daily` snapshots taken before then still hold the old images that were not excluded, until they age
  out.
- **Retained volumes from the storage VM (ADR 0017 D43, merged, disabled):** a second path that does not depend on
  TrueNAS ZFS. See **Retained volumes from storage-01** below. It is off until the enable steps there are done, and
  the ZFS path above keeps running unchanged until its exit criteria are met.

### Schedules (Asia/Jerusalem)

| What | When |
|---|---|
| pg-backup, Immich DB dump | 02:00 daily |
| `homelab-ws-backup.timer` on the Pi (user `benf`) | 02:30 daily, up to 5 min late |
| cert-backup | 03:00 daily |
| TrueNAS snapshots: apps / `main/immich` | :30 / :45 of 03, 09, 15, 21 |
| TrueNAS snapshot `main/media` (local only) | 04:00 daily |
| vzdump VM100 + VM300 | Sun 01:00 |
| `homelab-backup-backup.timer` | 04:30 daily |
| `homelab-backup-maint.timer` | Sun 05:30 |
| `homelab-backup-health.timer` | hourly |
| Storage Box automatic snapshot | Sun 06:00, 10 slots |
| `storage-backup.timer` on storage-01 (when enabled) | 03:26, 09:26, 15:26, 21:26, inside `storage.yml`'s snapshot windows; a missed run is skipped |
| off-site copy of `retained` (when enabled) | in the 04:30 backup run, after the `nfs` upload |
| local repository forget, prune, check (when enabled) | in the Sun 05:30 maint run, after the off-site prune |

### Retention

| Copy | Kept |
|---|---|
| restic `daily`, `nfs` | `--keep-daily 14 --keep-weekly 8 --keep-monthly 12` |
| restic `vzdump` | `--keep-last 2` |
| `usbbk/tn` replicas | 2 weeks (TrueNAS replication, custom) |
| TrueNAS apps snapshots / `main/immich` / `main/media` | 1 week / 2 weeks / 1 week |
| vzdump on `usbbk-vz` | keep-last 3 |
| Pi repository on `main/homelab-ws` (the Pi prunes it nightly) | `--tag nightly --keep-daily 14 --keep-weekly 8 --keep-monthly 12` |
| local repository `/usbbk/rest/storage-01/retained` (when enabled) | `--host storage-01 --group-by host,paths --keep-within 14d`, both `retained` and `regen` |
| off-site `--host storage-01 --tag retained` (when the copy is on) | `--group-by host,paths --keep-daily 14 --keep-weekly 8 --keep-monthly 12` |

`maint` forgets by tag, prunes, then runs `restic check --read-data-subset 5%`. The `pve` forgets carry `--host pve`,
so they never touch storage-01's snapshots. With the local repository on, `maint` then runs `unlock` (stale locks
only), `forget`, `prune` and `check --read-data-subset 5%` on it, each with `--retry-lock 30m`, and hands the files
back to `restic-rest` (`chown -R`) after each.

### Settings outside restic

The role manages two `pve` settings: the vzdump job `backup-f56bebaa-4912` (VM100 + VM300, Sun 01:00, snapshot
mode, `compress 0`, keep-last 3, storage `usbbk-vz`, notes `{{guestname}}`) and the `quota=150G` on
`rpool/var-lib-vz` (storage `local`, `/var/lib/vz`). It sets the job's `enabled` only when it creates the job, so
a disable in the Proxmox UI sticks, and it refuses to create a second job that covers VM100 or VM300.

The TrueNAS side is not managed. When `proxmox_backup_enabled` is true, each `proxmox-backup.yml` deploy reads it
read-only through the VM100 guest agent and fails if it differs from `proxmox_backup_truenas_expected`:

- replication `apps to pve usbbk`: push over SSH with credential `pve-tnrepl`, `apps/k3s-block` and `apps/pv` to
  `usbbk/tn`, automatic, custom retention 2 weeks, readonly set, properties sent minus `quota`, `reservation` and
  `refreservation`, no re-encryption, no replication from scratch, `exclude` empty
- the snapshot tasks of `apps/pv`, `apps/k3s-block`, `main/media` and `main/immich`: full schedule, retention,
  recursive, naming `auto-%Y-%m-%d_%H-%M`, allow empty, enabled and `exclude` empty. `apps/pv` (recursive) and
  `apps/k3s-block` run at :30 of 03, 09, 15, 21, kept 1 week; `main/media` at 04:00, 1 week; `main/immich` at :45
  of 03, 09, 15, 21, 2 weeks; all every day, 00:00-23:59
- exactly two NFS shares on `/mnt/main/immich`, both enabled, `mapall media:media`, no `maproot`, no host list and
  default security: read-write for `10.9.8.0/24`, read-only for `10.9.9.20/32` (`pve`)
- exactly two NFS shares on `/mnt/main/homelab-ws`, both enabled, `mapall homelab-ws:homelab-ws` (TrueNAS user
  uid 3001, no login), no `maproot`, no host list and default security: read-write for `10.9.9.12/32`
  (`homelab-ws`), read-only for `10.9.9.20/32` (`pve`)
- NFS `bindip` includes `10.9.8.30` and `10.9.9.30`

Make TrueNAS changes by hand in its UI, then update `proxmox_backup_truenas_expected`. A rebuilt TrueNAS gets them
back from the config export in the key kit, which is older than some changes: see **Stale TrueNAS config** under
the off-site-only DR known gaps.

### Checks the backup refuses or flags

- **Refuses (nothing uploaded):** a kernel crash record in `/var/lib/systemd/pstore`, `usbbk` not ONLINE,
  `usbbk/cache` not mounted, or a replica snapshot over 8 h old.
- **Uploads but pings `/fail`:**
  - `pg_dumpall_*.sql.gz`, `immich-db-backup-*.sql.gz` or cert-backup `*.yaml` that is missing, empty or older
    than 26 h
  - a VM100 or VM300 vzdump older than 8 days
  - a failed git mirror
  - a Terraform state that won't list, download or parse; its last good copy stays and still uploads
  - an Immich share that won't mount or lacks `upload/.immich`
  - a `homelab-ws` share that won't mount or lacks `config`, or whose `last-ok` is older than 25 h or empty: the
    Pi writes the date into it only after a run whose backup, prune and `check --read-data-subset 5%` all succeeded
  - restic exit 3: the snapshot was written without the files it couldn't read
  - a failed off-site copy of a `retained` path, or a local repository that won't list (when the copy is on)
- **Flags in `health` (when the local repository is on):** every inventory id (apps `main` from the `/usbbk/git`
  mirror, refreshed by the 04:30 run) whose newest `storage-01` snapshot of `/srv/bk/<vg>/<id>` is missing or older
  than 8 h. There is no grace for a new id: it is flagged until its first storage-01 run.
- **Flags in `health` (always):** every guest that has `onboot` set and is not running
  (`guest <vmid> (<name>) has onboot set and is <status>`; a locked guest is flagged too, a template is not), and a
  `qm list` that fails (`guest check failed: …`). The check runs before the pool checks, so a dead backup pool does
  not hide a stopped guest. It is skipped while `homelab-guest-autostart.service` still waits for storage after a
  boot (up to 30 min; role `proxmox_guest_startup`). `health` runs on the hour, so a planned stop of an onboot guest
  that crosses `:00` sends one `pve-health` email: keep such stops inside `:12` to `:50`.

### Alerting

healthchecks.io gets `/start`, then success or `/fail` with the last 50 log lines, and emails on each state
change only (one email per outage). Prometheus is the second channel, through ntfy with a daily repeat: after every
run `homelab-backup` writes two textfile metrics into node-exporter's directory (`/var/lib/prometheus/node-exporter`,
role `proxmox_node_exporter`), and apps `services/operations/kube-prometheus-stack/manifests/pve.yaml` alerts on them:

- `homelab_backup_crash_records` (`homelab-backup-crash.prom`, every run): all records in pstore, whatever their
  age. `PveKernelCrashRecord` fires while it is above 0, so a crash nags daily until the record is archived
  ("After a kernel crash" below); the 2026-12-17 crash went unseen for 3 days on email alone.
- `homelab_backup_last_success_timestamp_seconds{mode}` (`homelab-backup-<mode>.prom`, only after a run without
  problems): `PveBackupStale` fires past 30 h (`backup`), 8 d 2 h (`maint`) or 3 h (`health`), or when a mode's
  file is missing while pve is scraped. A failed metrics write is logged (`metrics write failed: …`) and is not a
  problem; the staleness alert catches it.

| Check | Sent by | Period | Grace |
|---|---|---|---|
| `pve-backup` | `homelab-backup backup` | 1 d | 6 h |
| `pve-backup-maint` | `homelab-backup maint` | 7 d | 1 d |
| `pve-health` | `homelab-backup health`: pools, replica age, recent crash records, onboot guests not running, retained freshness (when enabled) | 1 h | 2 h |
| `alertmanager-watchdog` | Alertmanager's `Watchdog` (apps repo), about every 2 min | 5 min | 5 min |

The last one is the dead-man's switch for in-cluster alerting. TrueNAS replication failures arrive as TrueNAS
email.

```bash
systemctl list-timers 'homelab-backup-*'
journalctl -u homelab-backup@backup.service --since today
journalctl -u homelab-backup@backup.service | grep -E 'PROBLEM|Added to the repository'
```

## Retained volumes from storage-01

**Status: merged in `main`, disabled.** Three flags, all `false`: `proxmox_backup_retained_enabled` (rest-server, the
local repository, its retention and the freshness check), `storage_vm_backup_enabled` (the storage VM's timer and its
secrets) and `proxmox_backup_retained_copy` (the nightly off-site copy and its retention). Until they are on and the
exit criteria in **Retained-backup drills** have passed, the ZFS replica and the `daily` tag stay the backup of
record for the storage VM's disks, and every image restore in **Restore paths** still applies. Retiring the ZFS path
for `apps/k3s-block` is a separate change with Ben's OK; `apps/pv` keeps its ZFS path regardless.

- **storage-01 (`storage-backup`):** every 6 h, for every LV ledgered `created` in `retained` and then in `regen`
  (pending-delete ones included), one at a time: under the LIO lock (`/run/lock/storage-lio`) `lvcreate -s` a
  snapshot `<id>_bk`, mount it read-only at `/srv/bk/<vg>/<id>`, `restic backup` it with `--host storage-01 --tag
  <vg>`, unmount, and `lvremove` it under the LIO lock. The LIO lock is never held across the mount or the upload.
  Each run first unmounts everything under `/srv/bk` and removes any `*_bk` LV left by a crash or reboot. A failed
  volume (restic exit 3 included) does not stop the others. Each volume is crash-consistent on its own, at its own
  time; volumes are not consistent with each other. The reconcile ignores `*_bk` LVs and defers a grow or an expiry
  of an id that has one (`backup-busy`, not a failure).
- **pve (`restic-rest-server.service`):** rest-server 0.15.0 (upstream release binary, sha256-pinned) as user
  `restic-rest`, `--append-only --private-repos --tls`, root `/usbbk/rest`, listening on `10.9.9.20:8000` and reachable
  only from storage-01's `10.9.9.40` (`IPAddressAllow`). It needs `usbbk` mounted. The storage VM can add snapshots
  but never delete one; forget and prune run only on `pve`, in `maint`.
- **Off-site:** `homelab-backup backup` copies the newest snapshot of each `retained` path into the Storage Box
  repository (`restic copy ... --host storage-01 --tag retained --path <path> latest`), after the `nfs` upload. It
  never copies `regen`: the regen volumes stay local only. The copies are encrypted with the off-site key, so off-site
  DR needs no new secret.
- **Gauges on storage-01:** `/var/lib/prometheus/node-exporter/storage-backup.prom`:
  `storage_backup_last_success_timestamp{vg,id}`, `storage_backup_last_run_success`,
  `storage_backup_last_run_timestamp`. apps alerts `StorageBackupStale` (a volume's last success older than 8 h, for
  15 min) and `StorageBackupRunFailed` (last run failed, for 15 min) read them, beside the `pve-health` freshness check.

### Enable (Task 5 of the D43 plan; Ben present for the secrets)

1. **Secrets (Ben).** On `pve`, in `/etc/homelab-backup/` (root, `0600`), create the five files of the
   **Secrets** table below: `retained.pass` and `retained-rest.pass` as new random passwords,
   `retained-rest.htpasswd` with `htpasswd -B -c retained-rest.htpasswd storage-01` (the password is the one in
   `retained-rest.pass`), and a self-signed `retained-rest.crt`/`retained-rest.key` pair for `10.9.9.20` (an IP SAN).
   Copy `retained.pass` to Keychain.
2. **pve.** A PR setting `proxmox_backup_retained_enabled: true`, merged with Ben's OK, then the deploy. It creates
   the `restic-rest` user and `/usbbk/rest`, installs rest-server and refuses to run if a secret is missing or loose.
   `pve-health` goes red from here until the first storage-01 run: the freshness check has no first-run exemption.
3. **Initialise the local repository** (once, holding the backup lock), so data copied off-site deduplicates, then
   give it to rest-server:

   ```bash
   restic -o "sftp.command=ssh -F /etc/homelab-backup.d/ssh_config storagebox -s sftp" init \
     -r /usbbk/rest/storage-01/retained --password-file /etc/homelab-backup/retained.pass \
     --from-repo "$(python3 -c 'import json;print(json.load(open("/etc/homelab-backup.d/sources.json"))["repository"])')" \
     --from-password-file /etc/homelab-backup/restic.pass --copy-chunker-params
   chown -R restic-rest: /usbbk/rest
   ```

   Check from storage-01 that `curl --cacert <the copied crt> https://10.9.9.20:8000/` answers 401 without
   credentials.
4. **storage-01.** A PR setting `storage_vm_backup_enabled: true`, merged with Ben's OK. The next `storage.yml` run
   copies the three values to `/etc/storage-backup/` and installs the units. Start one run by hand outside a window
   (`systemctl start storage-backup`, watch `journalctl -fu storage-backup`). Pass: one snapshot per id in the local
   repository, no `*_bk` LV left, the next `storage.yml` run green, the gauges present. Re-read restic's peak memory
   (`VmHWM`) on the first production runs against `MemoryMax=768M`.
5. **Prune ownership.** Run `homelab-backup maint` by hand (Ben OK), then `systemctl start storage-backup` on
   storage-01: it must still succeed after a `pve` prune.
6. **Fail loudly.** Stop rest-server for one storage-01 run (Ben OK): every id fails fast and the gauge shows it.
   Start it again.
7. **Off-site (Task 7).** A separate PR setting `proxmox_backup_retained_copy: true`, merged with Ben's OK. After
   the next 04:30 run, `R snapshots --host storage-01` lists one snapshot per `retained` id and none tagged `regen`.
   Record the "Added to the repository" figure.

Both paths then run side by side for 4 weeks (see **Retained-backup drills**).

## Secrets

All of them live only in `/etc/homelab-backup/` on `pve` (directory `0700`, files `0600`, root). They never go in
git, Ansible Vault, CI or logs, and restic excludes the directory. The role checks they exist and refuses loose
modes; it never creates them. The five `retained*` files are checked only with `proxmox_backup_retained_enabled`.
The one exception to "only on `pve`": with `storage_vm_backup_enabled`, `storage.yml` reads three of them on `pve`
(`no_log`) and writes them to `/etc/storage-backup/` on storage-01 (`0600` root): `repository` (the rest-server URL
with the `retained-rest.pass` password in it), `restic.pass` (= `retained.pass`) and `rest.crt` (the pinned
certificate). A rebuilt storage VM gets them back on its first `storage.yml` run; until then its backup fails. Place a lost one by hand from Ben's copy; `garage.curlrc` is
the exception: replace it with a new Garage key.

| File | What |
|---|---|
| `restic.pass` | restic repository password |
| `id_storagebox` | SSH key for the Storage Box sub-account |
| `healthchecks.env` | ping URLs as `HC_BACKUP=`, `HC_MAINT=`, `HC_HEALTH=` |
| `apps.key` | TrueNAS `apps` encryption key (opens the raw replicas) |
| `usbbk.key` | `usbbk` pool key (hex) |
| `retained.pass` | password of the local retained repository `/usbbk/rest/storage-01/retained`. A new random value (enable step 1); Ben keeps it in Keychain. Lost: the local repository can't be read; the off-site copies of `retained` still open with `restic.pass` |
| `retained-rest.pass` | rest-server basic-auth password of user `storage-01`. A new random value. Lost: make a new one and a new `retained-rest.htpasswd`, restart rest-server, run `storage.yml` |
| `retained-rest.htpasswd` | `htpasswd -B -c retained-rest.htpasswd storage-01` with the password above |
| `retained-rest.crt` | self-signed TLS certificate for `10.9.9.20` (IP SAN); storage-01 pins it with `--cacert`. Nothing renews it: replace the pair before it expires, then restart rest-server and run `storage.yml` |
| `retained-rest.key` | its private key; read only by systemd (`LoadCredential`) for rest-server |
| `garage.curlrc` | read-only Garage key for bucket `terraform-state`, as the curl config line `user = "<key id>:<secret>"`. Lost: create a new key on VM300 (`garage key create pve-backup-tfstate`, then `garage bucket allow --read terraform-state --key pve-backup-tfstate`) instead of restoring it |

Ben keeps copies in iCloud Keychain, together with the Storage Box sub-account password, the Hetzner login and
2FA recovery codes, the Ansible Vault password and the GitHub recovery codes. The key kit
(`truenas-keykit-<date>.tar.gpg` in iCloud Drive, passphrase in Keychain) holds the TrueNAS config and the apps
key. A paper copy of the restic password is planned but not confirmed.

Non-secret settings (Storage Box host, user and pinned host key, sources, excludes) are role variables in
`roles/proxmox_backup/defaults/main.yml`, rendered into `/etc/homelab-backup.d/`.

## Hold the backup lock

`backup` and `maint` take `/run/lock/homelab-backup.lock`; `health` does not. Hold the same lock for any manual
restic work or replica mount, so a timer run waits instead of colliding with you. A timer run that waits spends its
23 h start timeout, so don't hold the lock across 04:30 or Sunday 05:30 for long. Use a separate root shell:

```bash
exec 9>/run/lock/homelab-backup.lock
flock -n 9 || { echo "a backup or maint run holds the lock; retry later"; exit 1; }
# ... work in this shell; the lock is released when it exits
```

If `flock` fails, the shell exits: don't go on with restic work or mounts until you hold the lock.

Keep your own mounts out of `/srv/backup-src/`: every `backup` run unmounts whatever it finds there.

## Run restic by hand

Use the same invocation as `homelab-backup` and the restore test: the role's SSH alias, the repository from
`sources.json`, the password file, and the cache on `usbbk`.

```bash
R() { restic -o "sftp.command=ssh -F /etc/homelab-backup.d/ssh_config storagebox -s sftp" \
  -r "$(python3 -c 'import json;print(json.load(open("/etc/homelab-backup.d/sources.json"))["repository"])')" \
  --password-file /etc/homelab-backup/restic.pass --cache-dir /usbbk/cache "$@"; }

R snapshots
R snapshots --tag nfs
R ls latest --tag daily /srv/backup-src/k3s-block/images/9998
R stats
```

The local retained repository (when enabled) has its own wrapper, with the same cache. Read with `--no-lock`: restic
runs as root here, and a root-owned lock or pack locks rest-server out. Hold the backup lock for anything that
writes (`copy`, `forget`, `prune`, `unlock`), and run `chown -R restic-rest: /usbbk/rest/storage-01/retained`
after it, even when restic failed.

```bash
L() { restic -r /usbbk/rest/storage-01/retained --password-file /etc/homelab-backup/retained.pass \
  --cache-dir /usbbk/cache "$@"; }

L snapshots --no-lock --host storage-01 --path /srv/bk/retained/<id>
L ls --no-lock <snapshot-id>
```

On storage-01 the same repository is read through rest-server, with the files `storage.yml` placed:

```bash
S() { restic --repository-file /etc/storage-backup/repository --password-file /etc/storage-backup/restic.pass \
  --cacert /etc/storage-backup/rest.crt --no-cache "$@"; }
```

To run a whole backup or maintenance pass outside the timer (the unit is `Type=oneshot`, so without `--no-block`
`systemctl start` waits for the whole run):

```bash
systemctl start --no-block homelab-backup@backup.service   # or @maint, @health
journalctl -fu homelab-backup@backup.service
```

## Restore paths

**Pick a snapshot from a green run.** A run that hit restic exit 3 still writes a snapshot, minus the unreadable
files, and it becomes `latest`. Match the snapshot time to a success on healthchecks.io, or check that run's journal
has no `PROBLEM` line, and restore by snapshot ID, not `latest`. Check free space on `usbbk` before any restore into
`/usbbk/restore`.

The storage VM's volumes have a second, per-volume path once the storage-01 backup is enabled: the **Retained:**
sections at the end of this part. Until its exit criteria are met, the image paths below stay the ones of record.

### One image from the replica

The fastest path: up to 2 weeks of 6-hourly history, on the same host. The images are the storage VM's data disks:
`vm-9998-disk-0.raw` (`retained`) and `vm-9998-disk-1.raw` (`regen`). Putting one back rolls every volume on it back,
so it runs inside apps `docs/runbooks/storage-vm-restore.md` "Whole-disk restore", which owns the drain, the holds
and the boot. For one app's files with the live disk untouched, use that runbook's "Single app from a ZFS clone"
instead. Copy the image byte for byte under its original name. This whole-disk copy has not been drilled on the
production storage VM; gate C1 (2026-12-01/02, apps migration plan Task 4.C1) ran the clone and restic paths once.

1. Follow the apps runbook until the storage VM (VM 101) is shut down and `qm status 101` reads `stopped`.
2. Mount a replica snapshot read-only (hold the lock):

   ```bash
   zfs list -t snapshot -o name,creation -r usbbk/tn/k3s-block | tail
   [ "$(zfs get -H -o value keystatus usbbk/tn/k3s-block)" = available ] || \
     zfs load-key -L file:///etc/homelab-backup/apps.key usbbk/tn/k3s-block
   mkdir -p /srv/restore-src
   mount -t zfs -o ro usbbk/tn/k3s-block@auto-<date> /srv/restore-src
   ```

3. Copy it over the live image, then compare. **This overwrites the live image.** Check `$n` and that
   the storage VM is stopped first, and keep a rollback copy until the apps are verified:

   ```bash
   n=0   # 0 = retained, 1 = regen
   live=$(pvesm path k3s-block:9998/vm-9998-disk-$n.raw)
   ls -ls "$live"
   cp --sparse=always "$live" "$live.pre-restore"   # remove once the apps are verified
   cp --sparse=always /srv/restore-src/images/9998/vm-9998-disk-$n.raw "$live"
   sha256sum /srv/restore-src/images/9998/vm-9998-disk-$n.raw "$live"
   umount /srv/restore-src
   ```

4. Go on with the apps runbook from its step 3 (the holds); its step 4 boots the storage VM. For `apps/pv` data,
   mount `usbbk/tn/pv@auto-<date>` the same way and copy files back.

### One image from restic

Measured 2026-11-13 on the old per-app images: `vm-9999-postgres.raw` (16 GiB, sparse) in 53 s,
`vm-9999-immich-postgres.raw` (10 GiB) in 32 s. Gate C1 restored the retained disk (232 GiB, sparse) in 129 s on
2026-12-02, when it held 15 volumes; it holds 28 now.
The time scales with the allocated data, so 129 s is a lower bound; measure it again at the next quarterly drill.
The regen disk is excluded, so it never restores from restic.

```bash
R snapshots --tag daily
R restore <snapshot-id> --target /usbbk/restore --sparse \
  --include /srv/backup-src/k3s-block/images/9998/vm-9998-disk-0.raw
ls -ls /usbbk/restore/srv/backup-src/k3s-block/images/9998/
```

Then put it in place as in steps 1, 3 and 4 above (including the rollback copy), copying from `/usbbk/restore/srv/backup-src/...`, and remove
the restored copy afterwards. For one app's files, apps `storage-vm-restore.md` "Off-site restic restore" takes the
same file. Files from `apps/pv` restore the same way from `/srv/backup-src/pv/...`.

### Terraform state

Each `daily` snapshot holds every `*.tfstate` object in Garage's bucket `terraform-state` at
`/srv/backup-src/tfstate/<key>`. The VM300 dump in tag `vzdump` holds Garage itself and is up to a week old.

```bash
R restore <snapshot-id> --target /usbbk/restore --include /srv/backup-src/tfstate
ls -lR /usbbk/restore/srv/backup-src/tfstate
```

With a working Garage (a restored VM300, or a fresh one whose keys then go into the terraform repo's secrets), run
`terraform init` and `terraform state push <file>` in the matching root (`storage/` for `storage/terraform.tfstate`),
then a plan in each root: expect no changes. Remove the restored copy afterwards. A key deleted from the bucket keeps
its last staged copy on `pve` until someone removes it by hand.

### Whole apps-pool loss

**Untested.** The plan is to move `usbbk` into TrueNAS (VM100) by USB passthrough and send the replicas back; the
pool was created with `compatibility=openzfs-2.3-linux` so TrueNAS's OpenZFS 2.3 can import it. Neither the import
inside VM100 nor a 2.4 to 2.3 send has been tried. Outline:

1. On `pve`: stop the backup timers, unmount and `zpool export usbbk`.
2. Pass the disk's USB device through to VM 100 (`qm set 100 -usb0 host=<vendor>:<product>`).
3. On TrueNAS: import `usbbk`, load its key from `usbbk.key`, then send each replica's newest snapshot raw
   (`zfs send -w`) into a new `apps` pool. The received datasets keep the `apps` encryption, so they open with the
   key kit's apps key. Clear `readonly` on the restored datasets.
4. Hand the disk back to `pve`, re-run the role, and check the replication task before relying on it.

If `usbbk` is lost too, restore the retained disk from restic tag `daily` instead. The regen disk has no copy there
(**Re-initialise an excluded image**). Once the storage-01 off-site copy is on, `retained` volumes also restore one by
one from `--host storage-01 --tag retained` (**Retained: one volume from off-site**).

### Immich

- **A file or folder, `main` intact:** copy it from a TrueNAS snapshot (2 weeks, 6-hourly), on TrueNAS as root,
  keeping ownership `1000:3000`:

  ```bash
  # on TrueNAS
  ls /mnt/main/immich/.zfs/snapshot/
  cp -a /mnt/main/immich/.zfs/snapshot/<snap>/upload/<path> /mnt/main/immich/upload/<path>
  ```

- **`main` lost:** restore from restic tag `nfs` (a green run's snapshot) into space that can hold it, then copy it
  into the rebuilt `main/immich` owned `1000:3000`. The 2026-11-13 test restored 50 originals (in 20 s), not a
  whole library.

  ```bash
  R snapshots --tag nfs
  R restore <snapshot-id>:/srv/backup-src/immich --target /usbbk/restore/immich
  ```

  The excludes drop `thumbs/` and `encoded-video/`, and Immich's folder check won't start without their markers.
  Recreate them in the restored library, then run the **missing** Generate Thumbnails and Transcode Videos jobs in
  Immich's admin Jobs page:

  ```bash
  install -d -o 1000 -g 3000 <library>/thumbs <library>/encoded-video
  install -o 1000 -g 3000 -m 0644 /dev/null <library>/thumbs/.immich
  install -o 1000 -g 3000 -m 0644 /dev/null <library>/encoded-video/.immich
  ```

  The Immich database comes from `backups/immich-db-backup-*.sql.gz` in the same snapshot, or from the
  `immich-postgres` LV on the retained disk in tag `daily`.

### homelab-ws (the Pi)

The Pi's own repository needs its password, which only the Pi and Ben's Keychain hold. Logs of a nightly run:
`journalctl _SYSTEMD_USER_UNIT=homelab-ws-backup.service` on the Pi (`journalctl --user` finds no files there).

- **Files, TrueNAS intact:** on the Pi, or a rebuilt one with the password back in
  `~/.config/restic/homelab-ws.pass`, `restic` and `nfs-common` installed, and this line in `/etc/fstab`
  (then `mkdir /mnt/homelab-ws-backup`, `systemctl daemon-reload`, `systemctl restart remote-fs.target`). Share 15
  admits only `10.9.9.12`, the Pi's DHCP reservation (OPNsense, Dnsmasq host `homelab-ws`, outside the
  `.100`-`.254` pool): put the new Pi's MAC on that reservation, or restore from pve's copy as below.

  ```text
  10.9.9.30:/mnt/main/homelab-ws /mnt/homelab-ws-backup nfs nfsvers=4.1,soft,timeo=150,retrans=3,_netdev,x-systemd.automount,x-systemd.mount-timeout=30,x-systemd.idle-timeout=600 0 0
  ```

  ```bash
  export RESTIC_REPOSITORY=/mnt/homelab-ws-backup RESTIC_PASSWORD_FILE=~/.config/restic/homelab-ws.pass
  restic snapshots
  restic restore latest --include /home/benf/.ssh --target /tmp/restore   # or --target / for a whole rebuild
  ```

- **TrueNAS lost:** restore the repository from tag `nfs` on pve, copy it to the Pi, then open it there as above
  with `RESTIC_REPOSITORY` set to the copy:

  ```bash
  R restore <snapshot-id>:/srv/backup-src/homelab-ws --target /usbbk/restore/homelab-ws
  ```

### First upload of a large repository

The timer's unit stops a run after 23 h. A first upload, or a share that has grown past what uploads in a day, runs
under `systemd-run` instead. Stop the backup timer first: a timer run queued on the lock would spend its timeout
waiting and be killed mid-upload. The first upload on 2026-11-09 stored 161 GiB in about 2 h (~205 Mbit/s).

```bash
systemctl stop homelab-backup-backup.timer
systemd-run --unit=homelab-backup-first -p Nice=10 -p IOSchedulingClass=idle /usr/local/sbin/homelab-backup backup
journalctl -fu homelab-backup-first
# after it exits 0 with no PROBLEM line:
systemctl start homelab-backup-backup.timer
```

A role deploy also starts the timer again, so don't merge `proxmox_backup` changes during the upload.

### Off-site-only DR from the key kit

For when `pve`, TrueNAS and `usbbk` are all gone. Steps 1-3 were drilled on 2026-11-16 from a throwaway Alpine 3.22
container (restic 0.18.0) on the operator computer: the fingerprint matched, `install-ssh-key` added the key, the
Keychain restic password opened the repository, and `/etc/pve/storage.cfg`, `qemu-server/100.conf` and one Immich
original restored byte-identical to the live files in 34 s. Step 4 (the rebuild) is not drilled.

After a drill, remove the drill key: `install-ssh-key` writes each key twice to `.ssh/authorized_keys` (an RFC4716
block and an OpenSSH line). From `pve`, `get` the file over `sftp -F /etc/homelab-backup.d/ssh_config storagebox`,
drop both entries carrying the drill key's comment, keep both `pve-restic` entries, `put` it back, and check that
`pve` still logs in.

1. On a fresh machine with restic and ssh, take the host and user from `proxmox_backup_storagebox_host` and
   `proxmox_backup_storagebox_user`. Check the host key before trusting it; the ED25519 fingerprint must be
   Hetzner's published `SHA256:XqONwb1S0zuj5A1CDxpOSuD2hnAArV1A3wKY7Z3sdgM`:

   ```bash
   SB_HOST=<proxmox_backup_storagebox_host> SB_USER=<proxmox_backup_storagebox_user>
   ssh-keyscan -p 23 -t ed25519 "$SB_HOST" | ssh-keygen -lf -
   ```

2. Add a new key with the sub-account password from Keychain, and an SSH alias that uses it:

   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/id_storagebox_dr
   ssh -p 23 "$SB_USER@$SB_HOST" install-ssh-key < ~/.ssh/id_storagebox_dr.pub
   cat >> ~/.ssh/config <<EOF
   Host storagebox
     HostName $SB_HOST
     User $SB_USER
     Port 23
     IdentityFile ~/.ssh/id_storagebox_dr
     IdentitiesOnly yes
   EOF
   ```

3. List the snapshots with the restic password from Keychain in a `0600` file. `R()` only works on `pve` (it reads
   `/etc/homelab-backup*`), so define it here with the new alias and password file, then restore as above:

   ```bash
   R() { restic -o "sftp.command=ssh storagebox -s sftp" -r sftp:storagebox:repo \
     --password-file ~/restic.pass "$@"; }
   R snapshots
   ```

4. Rebuild in order: TrueNAS from the key kit's config, then `pve` from `/etc` in tag `daily` and this repo, then
   the cluster from git (the mirrors are in tag `daily` under `/usbbk/git`), the storage VM's retained disk from tag
   `daily` (the regen disk has no off-site copy, see **Re-initialise an excluded image**; once the storage-01 copy is
   on, also volume by volume from `--host storage-01 --tag retained`), Immich and the Pi's
   repository (**homelab-ws (the Pi)**) from tag `nfs`, and
   the Terraform state from tag `daily` (see **Terraform state**); the VM300 dump in tag `vzdump` is only for Garage
   itself.

If the repository itself was wiped, the weekly Storage Box snapshots under `/.zfs/snapshot/` are read-only copies
of it (restore one in the Hetzner Console). Reading a repository straight from there is untested.

Known gaps:

- **Stale TrueNAS config:** the key kit holds the export Ben last ran (2026-11-15), and nothing refreshes it;
  the VM100 dump stays local. Re-run `truenas-keykit-export.py` after any TrueNAS config change and at each
  drill. If the kit's export predates the 2026-11-15 deletion of the `apps/iscsi` ZVOL and its snapshot task 2,
  delete snapshot task 2 again after restoring TrueNAS from it.
- **vzdump keep-last 2** keeps a complete VM300 dump through one failed upload before Sunday's maint, not two: a
  dump that stays unreadable into the next Sunday, or a failing manual re-run between Sunday's 04:30 `/fail` and
  the 05:30 maint, leaves only incomplete snapshots. After a vzdump `/fail`, fix the cause before the next Sunday,
  and don't re-run backup by hand in that Sunday window.

### Re-initialise an excluded image

The only excluded image is the storage VM's regen disk (`images/9998/vm-9998-disk-1.raw`, VG `regen`, ADR 0017).
It holds the five regenerable volumes: Prometheus, Alertmanager, Loki, Tempo and the Karakeep Meilisearch index.
Restic tag `daily` never holds it. Its only copy is the `usbbk/tn/k3s-block` replica: restore it as in apps
`docs/runbooks/storage-vm-restore.md` "Whole-disk restore", with the file from **One image from the replica** (its
step 2) and the regen VG handled as in step 3 ("If `regen` was restored too"). `storage-vm-rebuild.md` does not
cover it: that runbook keeps both data disks. With no replica copy, a blank re-creation has no runbook yet and needs Ben: a new volume on `k3s-block`, a regen-only
VG bootstrap (`storage-vm-bootstrap.md` refuses a VM that already has LVs), and `storage-vm-crashed-create.md`
"lost (ledgered, LV missing)" for each regen id. Until one of these is done, every `storage.yml` dry run fails on the
missing VG, so retained creates and grows wait too (ADR 0017, migration plan D42).

Once the storage-01 backup is enabled, the local repository on `usbbk` also holds 2 weeks of each regen volume (never
off-site): after the blank re-creation, restore them volume by volume as in **Retained: whole data-disk loss**.

History. Before ADR 0017 these five volumes were separate Proxmox CSI images
`vm-9999-{prometheus,alertmanager,loki,tempo,karakeep-meilisearch}.raw`, each excluded by its own line, with steps to
re-initialise them blank that Ben pre-approved on 2026-11-16. Task 5.7 deleted every `vm-9999` image on
2026-12-09/10, and the five excludes went with them. That approval and those steps covered only those images. They do
not apply to the regen disk or its LVs. The old steps are in this file's git history.

### Retained: the restore route on storage-01

For every restore from the storage-01 backup (the next four sections). The LV can't be opened for writing while its
LIO backstore exists, even with no initiator logged in, so the route is: drop the export, restore in place,
re-export. **Lab-proven** on a lab storage VM on 2026-12-10 (one 200 MiB volume restored in 2 s, file tree hash equal
to the source, re-exported, `boot-check` rc 0; a reconcile while the LV was mounted failed closed). **Not
rehearsed:** the maintenance lock and timer steps, production-size volumes, and `--include` restores. Ben OK for
every mutation.

1. Outside the backup windows (storage-01 `:26` of 03, 09, 15, 21; `pve` 04:30 and Sunday 05:30).
2. **Pick the snapshot** on `pve`, by ID, not `latest`, from a run where that volume succeeded (its
   `storage_backup_last_success_timestamp` moved, or no `error:` line for it in `journalctl -u storage-backup`):

   ```bash
   L snapshots --no-lock --host storage-01 --path /srv/bk/<vg>/<id>
   ```

3. **Hold the app.** A deny syncWindow, the app scaled to 0 and its unstage confirmed, as in apps
   `docs/runbooks/storage-vm-restore.md` "Before you start".
4. **Take the storage maintenance lock** as in apps `storage-vm-restore.md` "Whole-disk restore" step 1 (owner
   `claude-code/storage-restore/<UTC ts>`), so no `storage.yml` run reconciles mid-restore.
5. **Stop the backup timer** on storage-01, so a `:26` run doesn't back up (and the 04:30 copy send off-site) a
   half-restored volume: `systemctl stop storage-backup.timer`, then wait until `systemctl is-active
   storage-backup` reads `inactive`.
6. **Drop the export** on storage-01. Deleting the block backstore removes LUN 0 and its ACL mappings; deleting
   only LUN 0 does not release the LV:

   ```bash
   flock -w 120 /run/lock/storage-lio targetcli /backstores/block delete <id>
   ```

   There is no `saveconfig`: a storage VM reboot from here on re-exports the LV from the saved LIO config. The app is
   at 0, so nothing logs in; restart from this step.
7. **Mount the LV read-write**, never under `/srv/bk` (every `storage-backup` run unmounts everything there). MMP
   refuses the mount if a worker still has it: go back to step 3.

   ```bash
   mkdir -p /srv/restore/<id>
   mount /dev/<vg>/<id> /srv/restore/<id>
   ```

8. **Restore** as in the section you came from, then `umount /srv/restore/<id>`.
9. **Re-export** with the inventory the last `storage.yml` run installed. The dry run must show only `export`
   actions (one per exported id is normal), `refusals []` and `errors []`:

   ```bash
   storage-reconcile apply --dry-run --inventory /etc/homelab-storage/retained-volumes.json
   storage-reconcile apply --inventory /etc/homelab-storage/retained-volumes.json
   storage-reconcile boot-check; echo "rc=$?"
   targetcli ls /iscsi/iqn.2026-11.net.starktastic.storage:<id>/tpg1   # lun0 and mapped_lun0 are back
   ```

   An apply while the LV is still mounted fails closed (`device ... is already in use`, rc 1) and leaves it
   unexported; unmount and run it again. The held-lock `storage.yml` dispatch in the apps runbook's step 5
   (`held_lock_owner`) does the same apply and is the check before the lock goes.
10. **Unwind:** `systemctl start storage-backup.timer`; release the lock and dispatch `storage.yml` as in the apps
    runbook's step 6; remove the syncWindow and scale the app up.

### Retained: one app's files, local

Through the route above, with step 8 on storage-01:

```bash
S restore <snapshot-id>:/srv/bk/<vg>/<id> --target /srv/restore/<id> --include <path>
```

With the `<snapshot-id>:<subfolder>` form, `<path>` starts at the volume's root (check it first with
`L ls --no-lock <snapshot-id> /srv/bk/<vg>/<id>` on `pve`). Take an SQLite database with its `-wal` and `-shm`
files. Owners, modes and xattrs come back from restic. `(not rehearsed)`

### Retained: one whole volume, local

Through the route above, with step 8 on storage-01. **This deletes the volume's current data**, with no rollback
copy: pick the snapshot with care. This is the lab-proven form; `restic restore --delete` and a fresh `mkfs` are
not tested.

```bash
find /srv/restore/<id> -mindepth 1 -maxdepth 1 -not -name lost+found -exec rm -rf {} +
S restore <snapshot-id>:/srv/bk/<vg>/<id> --target /srv/restore/<id>
(cd /srv/restore/<id> && find . -type f -not -path './lost+found/*' -print0 | sort -z | xargs -0 sha256sum | sha256sum)
```

The tree hash is the drill's compare value: the same command over a restore of the same snapshot elsewhere gives the
same hash.

### Retained: one volume from off-site

The off-site repository holds `retained` volumes only (one snapshot per path per night, kept 14 d / 8 w / 12 m);
a `regen` volume has no off-site copy. storage-01 can reach only the local rest-server, so the snapshot goes back into
the local repository first, then through the local route. `(not rehearsed)`

1. On `pve`, holding the backup lock, find the snapshot and copy it back:

   ```bash
   R snapshots --host storage-01 --tag retained --path /srv/bk/retained/<id>
   L copy -o "sftp.command=ssh -F /etc/homelab-backup.d/ssh_config storagebox -s sftp" \
     --from-repo "$(python3 -c 'import json;print(json.load(open("/etc/homelab-backup.d/sources.json"))["repository"])')" \
     --from-password-file /etc/homelab-backup/restic.pass <offsite-snapshot-id>
   chown -R restic-rest: /usbbk/rest/storage-01/retained
   ```

2. Its new ID: `L snapshots --no-lock --host storage-01 --path /srv/bk/retained/<id>`. Then **Retained: one whole
   volume, local** (or one app's files) with that ID.

If `usbbk` or the local repository is gone, re-create it first as in **Retained volumes from storage-01** enable
step 3 (with `retained.pass` from Keychain, or a new one and a `storage.yml` run), and restart rest-server. With `pve`
gone too, follow **Off-site-only DR from the key kit**: the same `R snapshots --host storage-01 --tag retained` lists
them there, and `R restore <id>:/srv/bk/retained/<vol> --target <dir>` restores one to a plain directory; it goes back
into a storage VM only after `pve` is rebuilt.

### Retained: whole data-disk loss

One of the storage VM's data disks (`retained` or `regen`) is gone, but the VM and `pve` are not. Written from the
design, drilled only one volume at a time. `(not rehearsed)`

1. Every app with a volume on that VG at 0, a deny syncWindow on each, and the maintenance lock, as in the route's
   steps 3-4.
2. A new data disk with the same serial (terraform `storage/`, Ben), then the VG bootstrap in apps
   `storage-vm-bootstrap.md`. VG tags (the ledger, fence tags, holds) are not in the backup; the bootstrap and the
   reconcile recreate them.
3. A held-lock `storage.yml` dispatch: the reconcile recreates every ledgered volume empty and exports it.
4. For each id, **Retained: one whole volume, local** (the route from step 5 on), with that id's newest good
   snapshot. A `retained` volume with no local snapshot comes from off-site; a `regen` one has no other copy (until
   the ZFS path is retired, the replica still holds the whole disk: see **One image from the replica**).

What this path can't do that the ZFS path does: a byte-for-byte whole-disk restore and a ZFS-clone restore, with all
volumes from one instant. Per-volume restores replace both.

## After a kernel crash

`proxmox_guest_startup` makes the host reboot 10 s after a kernel oops (`kernel.panic_on_oops=1`,
`kernel.panic=10`) and panic on a failed ZFS assertion (`spl_panic_halt=1`). A panic writes the kernel log to
pstore, which is the record below. kdump, KFENCE and rasdaemon were removed on 2026-11-16 (kdump never saved a dump:
in the 2026-11-15 test makedumpfile ran out of memory and the host hung). Before the reboot settings, the 2026-11-10
ZFS `arc_evict` oops during a backup left the host hung for 4.5 h. At boot systemd-pstore archives the crash record in
`/var/lib/systemd/pstore`, and `proxmox_backup` overrides systemd's 14-day cleanup of it
(`/etc/tmpfiles.d/systemd-pstore.conf`).

- **Guard:** `backup` and `maint` refuse (and ping `/fail`) while any record is there, so a crash the backup sets
  off costs one reboot, not one every night. `health` counts only records under 3 h old, so it alerts once and then
  reports other problems again; `pve-backup` stays red until you clear the record.
- **After any hang or unexpected reboot, read pstore first:**

  ```bash
  uptime
  ls -l /var/lib/systemd/pstore/
  cat /var/lib/systemd/pstore/<id>/*/dmesg.txt
  journalctl -k -b -1 | tail -100
  ```

- **Resume:** copy the record off the host, remove it, then start one backup while watching the kernel log
  (`--no-block` so `journalctl -kf` runs during the backup; follow the unit with `journalctl -fu
  homelab-backup@backup.service` in a second shell):

  ```bash
  mkdir -p /root/incident-<date>
  tar -C /var/lib/systemd/pstore -czf /root/incident-<date>/pstore-<id>.tar.gz <id>
  # copy the tarball to the workstation, then:
  rm -r /var/lib/systemd/pstore/<id>
  systemctl start --no-block homelab-backup@backup.service
  journalctl -kf
  ```

## Restore drill

### Quarterly test

The checklist below is the procedure. The 2026-11-13 run did it as one script under `systemd-run` that held the
backup lock (`flock -n`), restored into `/usbbk/restore`, compared and removed the copies; it passed with both images
and all 50 originals matching. That script is not in this repo: it pins one run's snapshot IDs. That run used the old
`vm-9999` images; the retained-disk items below have not been run as a quarterly test yet.

- [ ] Check free space on `usbbk` and pick a `daily` and an `nfs` snapshot from runs that healthchecks shows green.
- [ ] Restore the retained disk `images/9998/vm-9998-disk-0.raw` with `--sparse`, and time it. The 53 s and 32 s
      baseline was for the old per-app `vm-9999` postgres images.
- [ ] Its `sha256` equals the same file in the replica snapshot that run read (mounted read-only).
- [ ] PG system identifiers: open the restored disk as in apps `storage-vm-restore.md` "Single app from a ZFS clone"
      steps 3-5 (on the restored file, not a clone), and `od -An -t u8 -N8 <pgdata>/global/pg_control` on the
      `postgres` and `immich-postgres` LVs prints `7584099661242523698` and `7614955115223928876`, the values
      recorded on 2026-11-13.
- [ ] 50 random Immich originals from tag `nfs` are byte-identical (`cmp`) to the live share on a read-only mount.
- [ ] SQLite `integrity_check` on an app database from tag `daily`: on the same restored disk, mount an app's LV
      read-only and check each `*.db`. Last run 2026-11-16 on the old Sonarr and Home Assistant images: every
      database `ok`.
- [ ] Unwind as in the apps runbook's step 7, with `rm` of the restored copies in place of the `zfs destroy`; no
      mounts, loop devices or `restore_*` VG left; `journalctl -k` clean.
- [ ] Re-run `truenas-keykit-export.py` and store the new kit.
- [ ] Record the times here.

The re-initialisation dry run and the CSI attach drill (last run 2026-11-16) tested the old `vm-9999` images and went
with them. No drill for the regen disk is written yet.

### Retained-backup drills (D43 exit criteria)

Needed, all of them, before anyone proposes retiring the ZFS path for `apps/k3s-block` (a separate change with Ben's
OK). The lab run (2026-12-10, one lab volume through the local route) does not count: it was not on storage-01.

- [ ] Both paths ran side by side for 4 weeks after the off-site copy was turned on, with no missed 6 h run for any
      volume and no failed nightly copy, or each failure explained and fixed.
- [ ] One app's files from the local repository (**Retained: one app's files, local**).
- [ ] One whole volume from the local repository (**Retained: one whole volume, local**); tree hash equal to the
      snapshot's.
- [ ] One volume from the off-site repository on a machine that is not `pve`, with the key-kit DR steps (**Off-site-only
      DR from the key kit** steps 1-3); tree hash equal to the same snapshot restored from the local repository.
- [ ] One `regen` volume from the local repository.
- [ ] These sections and apps `storage-vm-restore.md`'s local-repository sections merged.
- [ ] Record the dates and restore times here.

### Yearly DR drill

From a machine that is not `pve`, with only Keychain and the key kit: run the off-site-only DR steps above, open
the key kit, restore one image and a few Immich originals, and check them as in the quarterly test. Not yet done in full: the
2026-11-16 drill ran steps 1-3 of the off-site-only DR (above) but did not open the key kit or restore an image.
