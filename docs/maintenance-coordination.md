# Maintenance coordination

> Moved from the README on 2026-11-16. The text is unchanged.

## External maintenance coordination

VM300 was bootstrapped and checked across real containers on September 21, 2026.
See the [qualification record](maintenance-runner-qualification-2026-09-21.md)
for evidence and the remaining workflow/reboot test limits.

Infrastructure replacement and configuration share VM300's
`/var/lib/homelab-maintenance`, mounted as `/maintenance` in mutating job
containers. An absent/mismatched runner marker blocks execution. The record is
independent of K3s and NAS availability; it survives job cancellation and reboot.
No age-based takeover or unconditional unlock exists. Prohibit concurrent manual
Proxmox GUI start/recreate operations during a maintenance operation.

VM300 has 4096 MiB. Before this role pinned it, it had a balloon floor of 2048 MiB (VM300 is
not in Terraform; when and by whom 2048 was set is not recorded), the host's only
ballooned VM, and with the host near full, auto-ballooning could hold it at the
floor. At the old 1024 MiB floor that OOM-killed helm-diff during the ArgoCD 3.6
chart upgrade: the runner still had helm-diff 3.15.7, whose diff needed about
3.4 GB for the ArgoCD CRDs. `bootstrap_cluster` now reinstalls helm-diff whenever
it differs from the pin. `proxmox_guest_startup` now sets VM300's balloon equal to
its memory (`proxmox_guest_startup_balloon` in
`group_vars/proxmox_hosts/guest_startup.yml`), so it never balloons. The
minimum changes live; the actual size follows through pvestatd, or a one-off `qm balloon 300 4096`. The same role caps the ZFS ARC at 8 GiB
(`proxmox_guest_startup_zfs_arc_max_bytes`) through
`/etc/tmpfiles.d/zfs-arc-max.conf`, applied live when the running value differs.
`/etc/modprobe.d/zfs.conf` (installer-owned, 13481541632) is left as is; it sets
the value at module load and the tmpfiles value wins after boot.

Before merging workflows, run `maintenance-runner.yml` against an explicitly
reviewed `maintenance_runner` inventory host for **VM300**, after confirming its
address, SSH route, service user and SMBIOS UUID. Set `maintenance_runner_user`
to that service user. The role checks UUID
`cc1aeeb7-4827-466c-9d4b-5dc6c881f193`; it neither guesses an IP nor creates a
runner. Restart the runner service in an approved window if supplementary group
membership changed. This bootstrap is manual, never part of `k3s.yml`.

The same playbook also changes VM300 itself. It sets `kernel.panic_on_oops=1` and
`kernel.panic=10` live (`/etc/sysctl.d/90-panic-reboot.conf`), so a guest oops
reboots VM300 10 s later instead of leaving a half-dead kernel. It also owns
`runner-cleanup.service` and `.timer` (daily Docker prune and runner workspace
cleanup, `TimeoutStartSec=1h`). A hand edit to those units is reverted on the
next run. Don't run it during a storage cutover.

**After an unexplained VM300 reboot:**
- VM300 boots with SeaBIOS, so there is no efi-pstore. The oops that caused a
  panic reboot is usually lost, because the guest resets before journald writes
  it. Check `journalctl -k -b -1` anyway, and record the reboot with pve's crash
  history (memory corruption is suspected on that host, see 2026-12-01 below).
- Check `/var/lib/homelab-maintenance/operation.json`. A lock held across the
  reboot is released per [maintenance-lock-release.md](maintenance-lock-release.md)
  "After a reboot".
- A person's lock (`claude-code/...`) and the lock tools in
  `/var/lib/homelab-maintenance/bin/` survive the reboot. Its taker releases it
  with `lock.sh release`, as before.
- On 2026-12-01 (no panic-reboot yet), an oops killed containerd's GC thread in
  `rmdir` during the nightly prune. containerd's GC then waited forever, so every
  `docker rm` hung, and each CI job stopped at "Stop containers" until its
  30-minute limit. Restarting containerd would hang again on the same directory;
  only a guest reboot cleared it. The bad pointer had one flipped bit (bit 49).

Deploy uses the helper from ansible `main` (a separate checkout), acquires before configuration, verifies immediately
before the playbook, and releases only after success. Terraform's companion PR
holds the same lock through drain/apply and releases before dispatching Ansible.
Ansible installs k3s before performing the requested drain recovery and bootstrap. Existing workflow concurrency alone does not serialize repositories.
The mutation job must run on this external runner; a container-local directory
without the matching host marker cannot acquire ownership.

The optional `infrastructure-changed` payload `drained_nodes` is a JSON list of
nodes Terraform made unschedulable. After all k3s installation plays succeed,
Ansible waits for every current inventory node to become Ready, then uncordons
only listed names still in the inventory, before ArgoCD bootstrap. Installation
or recovery failure stops the playbook and retains maintenance ownership.
Ordinary push/manual runs and older dispatches without the list do not change
node scheduling. This receiver must merge before the paired Terraform sender.

Nodes already cordoned before Terraform started are omitted from the list, so
surviving Node objects keep those operator holds. Recreated Node objects retain
the normal Kubernetes scheduling defaults; this mechanism does not restore
operator cordons after object deletion. Removed inventory nodes need no recovery.
If the sender's dispatch fails after apply/release, inspect both runs and retry
the failed dispatch with its original payload. Do not repeat drain/apply to infer
the original list.


Worker retirement is staged separately with `k3s_node_retirement_enabled: false`.
When enabled after disposable-lab qualification, Ansible compares the current
worker's SMBIOS UUID with its Kubernetes Node before joining the agent. A missing
Node or unchanged generation is a no-op. A stale generation requires a matching
replacement VM and complete current Proxmox inventory proving the old UUID is
absent, including stopped VMs and templates. Native Kubernetes deletion uses the
observed Node UID as a precondition; K3s removes its own node-password Secret.
The role never stops VMs, forces storage detach, or deletes password Secrets.

Verification uses the existing `PROXMOX_URL`, `PROXMOX_USER`, `PROXMOX_TOKEN_ID`
and `PROXMOX_TOKEN_SECRET` environment settings. The read-only prerequisites are
propagated `VM.Audit` at `/vms`, propagated `Pool.Audit` at `/pool`, and `Sys.Audit`
at `/access`. It checks the full ACL list and effective child permissions, then
refuses incomplete visibility, missing/locked configs, duplicate UUIDs or drift.
A restrictive pool override without inherited `Pool.Audit` conservatively blocks
the check. It does not grant privileges. API requests
verify TLS by default. The homelab configuration sets
`k3s_node_retirement_ca_path` to the public `files/proxmox-api-trust.pem` on the
Ansible runner. This trusts the exact PVE API leaf certificate: the existing PVE
CA lacks the key-usage extension required by Python's strict verifier, while
native partial-chain validation accepts this explicitly trusted leaf. Certificate
expiry and IP/hostname verification remain enabled; no TLS flags or upstream
client code are changed. Other installations may override the path with their
own valid CA bundle. Disabling verification remains an isolated-lab override only.

The leaf was independently read through authenticated Proxmox SSH and matched
to a strict TLS handshake from VM300 on 2026-10-05 (Asia/Jerusalem). Its SHA256 is
`991939462464635f91d2a089924eab1055637e8bd48d7771a26cb2b378b41a1c`, and it expires
2027-06-14. It covers API address `10.9.9.20`. Before renewing/replacing the API
certificate, review and deploy its new public trust anchor through the same
authenticated route, then verify the actual deployment client's connection.
An unrecognized replacement certificate or expired trust anchor must block
retirement. This file contains no private key and does not enable retirement,
CSI, topology changes or VM replacement. Ordinary k3s rebuilds do not replace
the Proxmox host's API certificate.

The successful handshake checked stock Python3.13 TLS behavior; production
deployment credentials, full inventory visibility and the complete Ansible
retirement path remain activation checks. Python documents these default
[strict and partial-chain flags](https://docs.python.org/3.13/library/ssl.html#ssl.create_default_context).

Before enabling retirement, the manually dispatched **Read-only CSI activation
preflight** workflow uses the same deployment API and Vault secrets on VM300.
It checks strict API TLS, the existing complete-visibility filter, readable QEMU
configurations and stable permissions/inventory. It also seals and recovers a
synthetic Secret with native kubeseal and the external Vault key, requiring its
certificate to match the pinned Apps public certificate. It does not use the
live Kubernetes sealing key, delete Nodes or run a cluster deployment. A failure
blocks activation; it never broadens API privileges. Temporary private-key files
and the job's Vault password file are removed, and secret-bearing tasks suppress
output. The workflow pins the public certificate to Apps commit
`9a32641c261fb3d72ed2bfc2598f5acc57c891d6`; review that pin when the bootstrap key
is intentionally rotated. This is a one-time activation check, not a new routine
rebuild checkpoint.

The role verifies existing maintenance ownership before evidence collection and
immediately before deletion. The normal root is `/maintenance`; disposable labs
may set `k3s_node_retirement_maintenance_root` to their externally coordinated lab
root. Read failures, changed Node UID or uncertain evidence stop worker joining,
scheduling recovery and bootstrap; workflow ownership stays held on failure.
No concurrent manual VM/ACL mutation is allowed during that operation. Check mode
skips retirement and cannot qualify recovery. This role does not restore cordons
after Node recreation or replace the rule that a new control plane takes every
worker (terraform `docs/storage-safe-maintenance.md`).

After a failed/cancelled operation: inspect `operation.json` on VM300 (protect its
nonce from logs), identify the exact repository/run/attempt and current stage,
ensure the owner process is gone, inspect infrastructure/workload state, and
reconcile the failed operation explicitly. Never delete a lock just because it is
old. An operator continuation requires the original `MAINTENANCE_OWNER` and
`MAINTENANCE_NONCE`, the expected `HOMELAB_RUNNER_INSTANCE`, and an exact stage:

```sh
python3 scripts/maintenance_lock.py verify --stage acquired
python3 scripts/maintenance_lock.py advance --stage acquired --next-stage held
```

Use the recorded stage, not necessarily the example above. Only after resolving
all uncertain effects may the original owner release. Losing the runner disk or
its identity blocks maintenance until the shared lock domain is recovered and
all possible writers/infrastructure jobs have been reconciled. Do not provision
a second independent runner marker to bypass a held operation.
Step by step, with `scripts/maintenance_lock_op.sh`: [maintenance-lock-release.md](maintenance-lock-release.md).

The retired iSCSI status/preflight executor, request dispatcher/installer and
user-service template are removed. `maintenance-runner.yml` retains the VM300
instance marker, operation directory and runner group access, and adds the
panic-reboot sysctl and the cleanup timer described above. Preserve installed
immutable runtimes, manifests and operation receipts as historical evidence; do
not modify them in place or reuse old receipts as current writer authority.
The generic maintenance helper and native deployment locking remain in use.

### Retired Proxmox CSI topology

Retained volumes are iSCSI LUNs from the storage VM (apps ADR 0017), reconciled by
`storage.yml` and `roles/storage_vm`. They need no node topology labels and no
attachment slots on the worker VMs. The iSCSI node plugin runs on the
`node-role.kubernetes.io/worker` label that `roles/k3s_workers` sets.

History. Until ansible#373 (Task 5.2a, merged 2026-12-04), `group_vars/all/proxmox_csi.yml`
wrote region and zone `node-label` options into each node's k3s config, and a bootstrap
task patched the same labels on existing Nodes. Workers also carried the Proxmox CSI
driver's 29-slot attachment budget. k3s kept the labels after #373, so they were removed
by hand on 2026-12-04/05, together with the `failure-domain.beta` pair that the
cloud-node controller copies back otherwise. Apps removed the Proxmox CSI driver in
apps#1851 (Task 5.1), and Task 5.4 deleted its Proxmox pool, role, user, token and ACLs on
2026-12-06.

Offline regression check (Ansible and PyYAML installed):

```sh
python3 scripts/tests/test_proxmox_csi_bootstrap.py
```

It renders the k3s node config with Ansible's own templating engine, checks the exact
master and worker bytes, checks that no `node-label` comes back even with a stray
`proxmox_csi_enabled`, and that the node-retirement settings live in
`group_vars/all/k3s_node_retirement.yml`. It never connects to a host or Kubernetes API.
