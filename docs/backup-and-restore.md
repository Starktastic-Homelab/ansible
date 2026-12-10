# Backup and restore

Operator runbook for the host-side backup managed by the `proxmox_backup` role (`proxmox-backup.yml`). Run every
command as root on `pve` unless a step says otherwise. Live Kubernetes steps (scaling an app) run from the runner.

## Overview

```mermaid
flowchart LR
    TN["TrueNAS<br/>apps/k3s-block, apps/pv"] -->|"snapshots + push replication<br/>(raw, still encrypted)"| USB["usbbk (portable SSD on pve)<br/>usbbk/tn/k3s-block, usbbk/tn/pv"]
    IM["TrueNAS main/immich"] -->|"read-only NFS"| PVE
    VZ["vzdump VM100 + VM300"] --> USB
    GA["Garage on VM300<br/>bucket terraform-state"] -->|"S3, read-only key"| PVE
    USB --> PVE["homelab-backup<br/>(restic on pve)"]
    PVE -->|"SFTP, port 23"| SB["Hetzner Storage Box<br/>restic repository"]
    PVE -.->|pings| HC["healthchecks.io"]
```

- **Local copy (6 h RPO):** TrueNAS snapshots `apps/k3s-block` and `apps/pv` and pushes them over SSH (user
  `tnrepl`) into the encrypted pool `usbbk`. The replicas are raw sends, read-only, and need `apps.key` to mount.
  vzdump writes VM100 and VM300 to `usbbk-vz` (`/usbbk/vz/dump`, uncompressed `.vma`).
- **Immich:** its originals are not on `usbbk`. Local history is the TrueNAS snapshots of `main/immich`; the
  off-site copy is restic reading the share live over a read-only NFS mount (originals are write-once).
- **Off-site copy (24 h RPO):** `/usr/local/sbin/homelab-backup backup` refuses a replica older than 8 h, mounts
  the newest `auto-*` snapshot of each replica read-only under `/srv/backup-src/`, mirrors the five repos into
  `/usbbk/git`, copies every `*.tfstate` object from Garage on VM300 into
  `/srv/backup-src/tfstate`, and uploads three restic snapshots, each with `--host pve`:

| Tag | Contents |
|---|---|
| `daily` | `/srv/backup-src/{k3s-block,pv}`, `/srv/backup-src/tfstate` (both Terraform states, from Garage with `garage.curlrc`), `/etc` (including `/etc/pve`), `/usbbk/git`, `/root`; minus `/etc/homelab-backup` and the excludes in `/etc/homelab-backup.d/excludes.txt` (the storage VM's regen disk `images/9998/vm-9998-disk-1.raw`, see **Re-initialise an excluded image**; Immich `thumbs/` and `encoded-video/`; `/etc/homelab-dispatch`, the workflow dispatch token, restorable from the vault) |
| `vzdump` | the newest `vzdump-qemu-300-*.vma` (Garage itself; the Terraform state's weekly fallback). The VM100 dump stays local. |
| `nfs` | `/srv/backup-src/immich`, uploaded last so a broken share can't hold back the others |

- **Deletion protection:** Storage Box automatic snapshots, weekly, managed only from the Hetzner Console.
- **Retained volumes (ADR 0017 in apps):** LVs on the storage VM's two data disks in `k3s-block`.
  `images/9998/vm-9998-disk-0.raw` holds VG `retained` and goes off-site in tag `daily`.
  `images/9998/vm-9998-disk-1.raw` holds VG `regen`, the five regenerable volumes, and is excluded. Task 5.7
  deleted every old Proxmox CSI image `images/9999/vm-9999-*.raw` on 2026-12-09/10, and their five excludes went
  with them. `daily` snapshots taken before then still hold the old images that were not excluded, until they age
  out.

### Schedules (Asia/Jerusalem)

| What | When |
|---|---|
| pg-backup, Immich DB dump | 02:00 daily |
| cert-backup | 03:00 daily |
| TrueNAS snapshots: apps / `main/immich` | :30 / :45 of 03, 09, 15, 21 |
| TrueNAS snapshot `main/media` (local only) | 04:00 daily |
| vzdump VM100 + VM300 | Sun 01:00 |
| `homelab-backup-backup.timer` | 04:30 daily |
| `homelab-backup-maint.timer` | Sun 05:30 |
| `homelab-backup-health.timer` | hourly |
| Storage Box automatic snapshot | Sun 06:00, 10 slots |

### Retention

| Copy | Kept |
|---|---|
| restic `daily`, `nfs` | `--keep-daily 14 --keep-weekly 8 --keep-monthly 12` |
| restic `vzdump` | `--keep-last 2` |
| `usbbk/tn` replicas | 2 weeks (TrueNAS replication, custom) |
| TrueNAS apps snapshots / `main/immich` / `main/media` | 1 week / 2 weeks / 1 week |
| vzdump on `usbbk-vz` | keep-last 3 |

`maint` forgets by tag, prunes, then runs `restic check --read-data-subset 5%`.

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
  - restic exit 3: the snapshot was written without the files it couldn't read

### Alerting

healthchecks.io gets `/start`, then success or `/fail` with the last 50 log lines. Email is the only channel.

| Check | Sent by | Period | Grace |
|---|---|---|---|
| `pve-backup` | `homelab-backup backup` | 1 d | 6 h |
| `pve-backup-maint` | `homelab-backup maint` | 7 d | 1 d |
| `pve-health` | `homelab-backup health`: pools, replica age, recent crash records | 1 h | 2 h |
| `alertmanager-watchdog` | Alertmanager's `Watchdog` (apps repo), about every 2 min | 5 min | 5 min |

The last one is the dead-man's switch for in-cluster alerting. TrueNAS replication failures arrive as TrueNAS
email.

```bash
systemctl list-timers 'homelab-backup-*'
journalctl -u homelab-backup@backup.service --since today
journalctl -u homelab-backup@backup.service | grep -E 'PROBLEM|Added to the repository'
```

## Secrets

All six live only in `/etc/homelab-backup/` on `pve` (directory `0700`, files `0600`, root). They never go in
git, Ansible Vault, CI or logs, and restic excludes the directory. The role checks they exist and refuses loose
modes; it never creates them. Place a lost one by hand from Ben's copy; `garage.curlrc` is
the exception: replace it with a new Garage key.

| File | What |
|---|---|
| `restic.pass` | restic repository password |
| `id_storagebox` | SSH key for the Storage Box sub-account |
| `healthchecks.env` | ping URLs as `HC_BACKUP=`, `HC_MAINT=`, `HC_HEALTH=` |
| `apps.key` | TrueNAS `apps` encryption key (opens the raw replicas) |
| `usbbk.key` | `usbbk` pool key (hex) |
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
(**Re-initialise an excluded image**).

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
   `daily` (the regen disk has no off-site copy, see **Re-initialise an excluded image**), Immich from tag `nfs`, and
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

History. Before ADR 0017 these five volumes were separate Proxmox CSI images
`vm-9999-{prometheus,alertmanager,loki,tempo,karakeep-meilisearch}.raw`, each excluded by its own line, with steps to
re-initialise them blank that Ben pre-approved on 2026-11-16. Task 5.7 deleted every `vm-9999` image on
2026-12-09/10, and the five excludes went with them. That approval and those steps covered only those images. They do
not apply to the regen disk or its LVs. The old steps are in this file's git history.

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

### Yearly DR drill

From a machine that is not `pve`, with only Keychain and the key kit: run the off-site-only DR steps above, open
the key kit, restore one image and a few Immich originals, and check them as in the quarterly test. Not yet done in full: the
2026-11-16 drill ran steps 1-3 of the off-site-only DR (above) but did not open the key kit or restore an image.
