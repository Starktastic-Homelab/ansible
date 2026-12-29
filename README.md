<p align="center">
  <img src="docs/diagrams/banner.svg" alt="ansible, stage 3 of 4 in the Starktastic Homelab: configures the Proxmox host, installs K3s and bootstraps Argo CD. 16 playbooks, 15 roles, 8 plays to a cluster, 15 workflows.">
</p>

<p align="center">
  <a href="https://github.com/Starktastic-Homelab/ansible/actions/workflows/deploy.yml"><img src="https://github.com/Starktastic-Homelab/ansible/actions/workflows/deploy.yml/badge.svg" alt="deploy"></a>
  <a href="https://github.com/Starktastic-Homelab/ansible/actions/workflows/validate.yml"><img src="https://github.com/Starktastic-Homelab/ansible/actions/workflows/validate.yml/badge.svg" alt="validate"></a>
  <a href="https://github.com/Starktastic-Homelab/ansible/actions/workflows/i915-compat.yml"><img src="https://github.com/Starktastic-Homelab/ansible/actions/workflows/i915-compat.yml/badge.svg" alt="i915 compatibility check"></a>
</p>

This repository turns the VMs that terraform clones into a K3s cluster and hands that cluster to Argo CD.
It also owns the Proxmox host under them: the Intel GPU driver that gives the workers virtual functions,
the host-side backup, the guest boot order and a serial bridge for Zigbee. A deploy takes the same
maintenance lock as terraform's apply, and a GPU driver change counts as done only after every worker
has encoded video on the new driver.

## Where it sits

<p align="center">
  <img src="docs/diagrams/chain.svg" alt="The delivery chain packer, terraform, ansible, apps, with ansible highlighted: it takes in the dispatch from terraform or a push to main, and hands over K3s, Argo CD with its root app, and the KUBECONFIG_RAW secret.">
</p>

Terraform's apply sends the `repository_dispatch` event `infrastructure-changed` when it has changed the
VMs, and `deploy.yml` answers it. A push to `main` that changes more than Markdown files and `docs/`,
or a manual run, starts the same deploy. What leaves
is a cluster running Argo CD with the root app `cluster-bootstrap` on the
[apps](https://github.com/Starktastic-Homelab/apps) repository, and the kubeconfig as the organization
secret `KUBECONFIG_RAW` for terraform and apps. The
[organization profile](https://github.com/Starktastic-Homelab) shows the whole chain.

## How it works

### One deploy, from trigger to hand-off

<p align="center">
  <img src="docs/diagrams/deploy-flow.svg" alt="One run of deploy.yml: three triggers start job provision on the self-hosted runner, which takes the maintenance lock, runs the ten plays of k3s.yml, releases the lock and uploads an encrypted kubeconfig; job handoff on a GitHub-hosted runner writes KUBECONFIG_RAW for terraform and apps; job fencer-token, also after provision, copies the storage-fencer token and CA to the storage VM from the self-hosted runner without the lock. A second row lists what play 10 does, ending at the Argo CD root app.">
</p>

`deploy.yml` has three jobs. `provision` runs on the self-hosted runner, a VM on the Proxmox host that can
reach the nodes over SSH. `handoff` runs on a GitHub-hosted runner, so the token that writes organization
secrets never touches the self-hosted machine. The kubeconfig crosses between them encrypted, because
anyone can download the artifacts of a public repository.

The third job, `fencer-token`, runs on the self-hosted runner after `provision`. It copies the cluster's
`storage-fencer-token` Secret (token and CA) to the storage VM, so the storage fencer can see a rebuilt
cluster. It takes no maintenance lock and restarts nothing. It waits up to 10 minutes for the Secret and
then fails; a storage VM that is not installed yet only gets a warning.

- **One lock for applies and deploys.** `scripts/maintenance_lock.py` records the owner on the runner's disk,
  and terraform's apply takes the same lock. A deploy releases it only after the playbook succeeds, so a
  failed run keeps the lock until someone has looked.
- **No host list.** `inventory/proxmox.yml` builds the groups `all_k3s`, `masters` and `workers` from the
  Proxmox tags that terraform sets on the VMs.
- **One API address.** Play 2 starts kube-vip on the control plane, and every other node joins through
  `10.9.9.99`.
- **A version bump rolls through the nodes.** When `k3s_version` changes, play 4 upgrades the masters
  and play 8 the workers, one node at a time and masters first. Each worker is drained with evictions
  (PodDisruptionBudgets hold), gets the checksum-verified binary, restarts, and is uncordoned once it is Ready
  on the new version and offers its GPU again. Any failure stops the roll and keeps the lock; a downgrade or
  a skipped minor version stops it before anything changes. Nodes without k3s install `k3s_version` directly.
- **Replaced workers are retired first.** Play 6 goes through the workers one at a time and deletes the
  stale Node object of a VM that was replaced, before the new agent joins.
- **Drained nodes come back last.** Terraform sends the names it drained as `drained_nodes`. Play 9 waits
  until every node is Ready, then uncordons only the listed nodes that are still in the inventory.
- **Secrets work on the first sync.** Play 10 seeds the Sealed Secrets key and restores the TLS
  certificates from their NFS backup before it installs Argo CD. From the root app on, Argo CD pulls
  `main` of apps by itself.

A newer run never cancels a deploy in progress, because an interrupted `helm upgrade` would leave a
pending release. It waits its turn instead.

### A GPU driver change, from pin to proof

<p align="center">
  <img src="docs/diagrams/gpu-driver-lifecycle.svg" alt="A host GPU driver change in three phases: on the pull request, i915-compat.yml checks the host pin against the guest pin read from packer; after a person merges, i915-sriov-upgrade.yml checks the target, captures the i915-before baseline and installs the driver, and the host reboots with the runner on it; after the reboot a person dispatches i915-acceptance.yml in post-reboot mode.">
</p>

The host runs the `i915-sriov-dkms` driver, which splits the integrated GPU into seven virtual functions.
Packer bakes the guest side into the VM image, and the two sides run different releases on purpose. Every
pull request therefore runs `scripts/i915_compat.py`, the same file that packer carries, against both
pins. It reads upstream metadata and a short list of releases known to be bad. A second check,
`scripts/i915_build_check.py`, builds the pinned driver against the pinned kernel's headers. Neither tests
hardware.

Merging a change to `group_vars/proxmox_hosts/i915_sriov.yml` (the driver version, or the kernel pin that
Renovate bumps) installs the driver, pins the kernel and reboots the host a minute later, so it belongs in a maintenance window. The run takes the maintenance lock before the install
and keeps it across the reboot, so no deploy or apply starts on a host that is going down. The runner is a
VM on that host, so the workflow ends before the reboot and cannot see the result. Acceptance is a
separate run that a person starts: it releases that lock, compares every machine's boot ID with the baseline
captured before the install, and runs encode probes on every worker. The version policy, the recovery steps and the
acceptance modes are in [docs/i915-sriov.md](docs/i915-sriov.md).

### Backups that leave the host

<p align="center">
  <img src="docs/diagrams/backup-path.svg" alt="The host-side backup as three streams: TrueNAS datasets replicate to the USB pool usbbk, a weekly vzdump writes VM 100 and VM 300 to usbbk-vz, and the Immich share is read over read-only NFS; restic uploads them as snapshots tagged daily, vzdump and nfs to a Hetzner Storage Box. Three systemd timers run the backup, the maintenance and an hourly health check, and each run pings healthchecks.io.">
</p>

The `proxmox_backup` role installs `homelab-backup`, a script around restic, with three systemd timers.
The volumes reach the host as raw, still encrypted ZFS replicas on a portable USB pool. The photo library
is too large for that disk, so restic reads it over a read-only NFS mount instead. A backup run uploads
nothing when a replica is more than 8 hours old or a kernel crash record is waiting to be read.

TrueNAS is not configured from here. Each deploy of the role reads its replication, snapshot tasks and NFS
shares through the guest agent and fails if they differ from what the role expects. The restore paths and
the drills that tested them are in [docs/backup-and-restore.md](docs/backup-and-restore.md).

## What is in the repo

| Path | What it holds |
|---|---|
| `k3s.yml` | The cluster playbook: eight plays, from waiting for SSH to the Argo CD root app |
| `i915-sriov.yml`, `i915-acceptance.yml` | Host GPU driver install, and the capture and acceptance checks around it |
| `proxmox-backup.yml`, `proxmox-guest-startup.yml`, `proxmox-workflow-dispatch.yml`, `proxmox-zfs-trim.yml`, `proxmox-node-exporter.yml`, `proxmox-storage-bridge.yml`, `ser2net.yml` | Host playbooks, each deployed by its own workflow |
| `storage.yml`, `storage-preflight.yml`, `storage-dry-run.yml`, `storage-expiry.yml`, `storage-host-metrics.yml` | Storage VM playbooks run by the storage workflows: reconcile, the check and dry run before the lock, the daily expiry and the host gauges; each imports the shared `storage-play-*.yml` plays |
| `storage-pending.yml` | Asked by the deploy: does the storage VM still need its first good run? |
| `deploy-preflight.yml`, `maintenance-runner.yml` | Manual playbooks: the read-only API and sealing preflight, and the runner setup |
| `roles/` | The roles listed below |
| `inventory/` | `proxmox.yml`, the dynamic inventory from Proxmox tags, and `hosts.yml`, the Proxmox host |
| `group_vars/` | K3s version, API address, NFS, node retirement, the storage VM and the host driver pin; `all/secrets.yml` is an Ansible Vault file |
| `scripts/` | `maintenance_lock.py`, `i915_compat.py`, `i915_build_check.py`, `i915_acceptance.py`, the GPU probe, secrets backup and restore, and the offline tests in `scripts/tests/` |
| `docs/` | Runbooks and qualification records |

| Role | Runs on | What it does |
|---|---|---|
| `k3s_common` | every K3s node, as a dependency | Kernel settings, registry credentials, a resolver for pods, the node config, the iSCSI initiator, and the K3s install script |
| `k3s_init` | first control-plane node | Starts the first K3s server with `--cluster-init`, deploys kube-vip, copies the kubeconfig to the runner |
| `k3s_masters` | further control-plane nodes | Joins them through the kube-vip address |
| `k3s_node_retirement` | workers, one at a time | Deletes the Node object of a replaced worker VM, after checking the Proxmox API and the maintenance lock |
| `k3s_workers` | workers | Joins the agents and applies the worker and GPU labels |
| `k3s_upgrade` | nodes that already run K3s, one at a time | Moves them to `k3s_version` when it changes: masters in place, workers drained and uncordoned, each checked before the next |
| `bootstrap_cluster` | the runner | A second CoreDNS replica, the Sealed Secrets key, the TLS restore, the helm-diff pin, Argo CD and its root app |
| `i915_sriov` | Proxmox host | Installs the DKMS driver, pins the kernel, sets the boot parameters and the seven virtual functions, schedules the reboot |
| `proxmox_backup` | Proxmox host | The backup script and timers, the USB pool import, the vzdump job, a storage quota and the TrueNAS drift check |
| `proxmox_guest_startup` | Proxmox host | Starts TrueNAS first and waits for it, reboots the host after a kernel oops, caps the ZFS ARC, pins the runner's memory, installs CPU microcode |
| `proxmox_workflow_dispatch` | Proxmox host | Timers that dispatch workflows on a schedule GitHub cannot drop (the storage backstop) |
| `proxmox_node_exporter` | Proxmox host | Debian's node-exporter on the MGMT address, with the backup's textfile metrics, for the pve alerts in apps |
| `proxmox_zfs_trim` | Proxmox host | Weekly full trim of opted-in ZFS pools (Debian's script; rpool opted in, NVMe pools by default) |
| `proxmox_storage_bridge` | Proxmox host | An uplink-less, address-less bridge for the storage network, written only to `/etc/network/interfaces.d/` |
| `ser2net` | Proxmox host | Exposes the Zigbee USB dongle on TCP port 3333 |
| `storage_vm` | the storage VM | Installs the storage programs, the worker fencer and the firewall, reconciles its LVM volumes and iSCSI LUNs against apps' retained-volume inventory (ADR 0017), grows attached filesystems, expires removed volumes after quarantine and writes the host gauges |
| `maintenance_runner` | the runner VM, by hand | Creates the maintenance directory and the marker that identifies this runner, reboots VM300 10 s after a kernel oops, and installs the daily Docker and workspace cleanup timer |

## Workflows

| Workflow | Runs on | What it does |
|---|---|---|
| `deploy.yml` | dispatch from terraform, push to `main`, manual | Runs the K3s playbook under the maintenance lock, installs Argo CD, hands the kubeconfig to terraform and apps |
| `validate.yml` | pull request, manual | Lint, syntax check and the offline test suites |
| `i915-compat.yml` | pull request, manual | Checks the host GPU driver pin against the guest pin in packer, and builds the host driver against the pinned kernel; can call `i915-acceptance.yml` |
| `format.yml` | pull request | Formats YAML and JSON, and commits the result |
| `i915-sriov-upgrade.yml` | push that changes the host driver or kernel pin, manual | Installs the host GPU driver and pins the kernel under the maintenance lock, then reboots the host with the lock held |
| `proxmox-backup.yml` | push that changes the backup role, manual | Deploys the host-side backup |
| `proxmox-guest-startup.yml` | push that changes the startup role, manual | Sets guest boot order and the host's crash behaviour |
| `proxmox-workflow-dispatch.yml` | push that changes the dispatch role or its vars, manual | Installs the dispatch timers |
| `proxmox-node-exporter.yml` | push that changes the node-exporter role or playbook, manual | Installs node-exporter on the Proxmox host |
| `proxmox-zfs-trim.yml` | push that changes the trim role or its vars, manual | Installs the weekly trim timer |
| `ser2net.yml` | push that changes the ser2net role, manual | Deploys the Zigbee serial bridge |
| `storage-bridge.yml` | push that changes the bridge role or playbook, manual | Adds the storage bridge on the Proxmox host |
| `storage.yml` | `storage-changed` dispatch from apps, push that changes the storage role or playbooks, hourly, manual or the pve backstop | Reconciles the storage VM against apps' retained-volume inventory under the maintenance lock, then grows attached filesystems |
| `storage-expiry.yml` | daily, manual or the pve backstop | Deletes removed volumes whose 3-day quarantine has passed, under the maintenance lock |
| `i915-acceptance.yml` | manual, or called | Proves GPU acceleration works on the running stack or after a reboot; after a reboot it first releases the upgrade's lock |
| `deploy-preflight.yml` | manual | Read-only check of the deployment token's API visibility and TLS, and of sealed-secret recovery with the external Vault key |

Everything that talks to the host or the cluster runs on the self-hosted runner. `format.yml`, the lint
job of `validate.yml`, the metadata and driver-build jobs of `i915-compat.yml` and the `handoff` job of `deploy.yml` run on
GitHub-hosted runners.

## Run it

CI runs in `python:3.14-trixie`; this Ansible release does not import under Python 3.15.

```sh
pip install -r requirements.txt
ansible-galaxy collection install -r requirements.yml
```

The offline checks need no host and no secrets. `ansible-lint` only needs a `.vault_pass` file to exist;
CI writes a dummy one.

```sh
python3 -m unittest discover -s scripts/tests -p 'test_maintenance*.py' -v
python3 scripts/tests/test_i915_compat.py
pip install ansible-lint && ansible-lint --offline
```

The playbooks need the `PROXMOX_*` variables for the dynamic inventory, the vault password, the SSH key
and, for `k3s.yml`, Helm. The workflows run them like this, under the maintenance lock where it applies:

```sh
ansible-playbook -i inventory/proxmox.yml --vault-password-file .vault_pass --private-key private_key.pem k3s.yml
ansible-playbook -i inventory/hosts.yml --vault-password-file .vault_pass proxmox-backup.yml
```

GPU acceptance, on the running stack or after a driver upgrade:

```sh
gh workflow run i915-acceptance.yml -f mode=current-stack
gh workflow run i915-acceptance.yml -f mode=post-reboot -f installation_run_id=<upgrade run ID>
```

## Operations

- [Backup and restore](docs/backup-and-restore.md): schedules, retention, every restore path and the drills.
- [Intel i915 SR-IOV](docs/i915-sriov.md): why host and guest versions differ, host-driver recovery, acceptance modes.
- [Maintenance coordination](docs/maintenance-coordination.md): the shared lock, drain recovery, node retirement, recovering a failed run, the retired Proxmox CSI topology.
- [k3s-block storage](docs/k3s-block-storage.md): how the NFS storage that holds the storage VM's disks was registered.
- [Maintenance execution exclusion](docs/maintenance-execution.md): the per-runner execution mutex in the lock helper.
- [Runner qualification, 2026-09-21](docs/maintenance-runner-qualification-2026-09-21.md): the record for the maintenance runner.
- [Supervised executor](docs/maintenance-executor.md) and its [qualification](docs/maintenance-executor-qualification-2026-09-30.md): historical, the executor is retired.
- [Operator scripts](scripts/README.md): kubeconfig fetch and the secrets backup for disaster recovery.
- [Security policy](SECURITY.md): how to report a vulnerability.

---

<p align="center">
  Part of <a href="https://github.com/Starktastic-Homelab"><b>Starktastic Homelab</b></a>:
  <a href="https://github.com/Starktastic-Homelab/packer">packer</a> ·
  <a href="https://github.com/Starktastic-Homelab/terraform">terraform</a> ·
  <a href="https://github.com/Starktastic-Homelab/ansible">ansible</a> ·
  <a href="https://github.com/Starktastic-Homelab/apps">apps</a><br>
  <sub>Product logos in the diagrams are trademarks of their owners and are used only to label the components.</sub>
</p>
