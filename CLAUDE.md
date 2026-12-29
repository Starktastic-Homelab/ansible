# ansible

Configures the Proxmox host (i915 SR-IOV, ser2net) and the K3s cluster on the Terraform VMs: K3s with
kube-vip HA, the sealed-secrets key, TLS restore, and ArgoCD pointed at `apps`. Stage 3 of
packer → terraform → ansible → apps; the system overview is `../CLAUDE.md`.

## What runs live

- **Every push to `main` is a full deploy** (`deploy.yml` → the lock tools onto VM300, `k3s.yml`, ArgoCD helm
  upgrade, rewrite of org secret `KUBECONFIG_RAW`). Path-ignored: Markdown files (`**/*.md`), `docs/**`, `renovate.json`, `group_vars/proxmox_hosts/**`,
  `roles/ser2net/**`, `ser2net.yml`, the `proxmox_guest_startup` role, playbook, workflow and test, the `proxmox_backup`
  role, playbook, workflow and test, the `proxmox_zfs_trim` role, playbook, workflow and test, the
  `proxmox_node_exporter` role, playbook, workflow and test, the
  `proxmox_workflow_dispatch` role, playbook, workflow and test, the `maintenance_runner` role, playbook and test
  (applied to VM300 by hand). So docs-only commits (including this file) deploy nothing; PRs still run
  `validate.yml` on them.
- `deploy.yml` runs `k3s.yml` in two parts: the cluster (`--skip-tags bootstrap`), then the uncordon and ArgoCD
  (`--tags bootstrap`), so a new play belongs to one of them. In between it asks the storage VM (`storage-pending.yml`)
  whether it has had a good run since it was created. If not (a joint rebuild), it runs `storage.yml` and
  `proxmox-guest-startup.yml` first; a failure there starts no app and keeps the lock.
- `deploy.yml` also runs on Terraform's `repository_dispatch: infrastructure-changed`. Deploys queue and
  are never cancelled, since an interrupted `helm upgrade` leaves a pending release.
- **A change to `group_vars/proxmox_hosts/i915_sriov.yml` on `main` reboots the Proxmox host**, runner included
  (`i915-sriov-upgrade.yml`). The run takes the maintenance lock as `ansible-i915-upgrade` before its play; a held
  lock fails it with no host change. A scheduled reboot keeps the `ansible-i915-upgrade` lock held across the reboot.
  Post-reboot `i915-acceptance.yml` (a person starts it, from `main`) releases it at its start. Until then deploys
  and terraform applies fail at acquire (`docs/maintenance-lock-release.md` 3.8). Not seen live before the next
  real driver bump.
- Pushing ser2net files deploys ser2net to the host; pushing `proxmox_backup` files deploys the backup role
  (`proxmox-backup.yml`); pushing the guest startup role, playbook or `group_vars/proxmox_hosts/guest_startup.yml`
  sets guest boot order (`proxmox-guest-startup.yml`, effective next host boot), the host's reboot-on-crash
  sysctl and SPL settings (live at once) and intel-microcode. kdump, KFENCE, rasdaemon and KSM off were removed
  from the role on 2026-11-16 and reverted on the host by hand (no tasks undo them). Pushing the `proxmox_zfs_trim`
  role, playbook or `group_vars/proxmox_hosts/zfs_trim.yml` installs the weekly trim timer
  (`proxmox-zfs-trim.yml`). Pushing the `proxmox_node_exporter` role or playbook installs node-exporter on the host's
  MGMT address (`proxmox-node-exporter.yml`), which apps scrapes for the pve alerts. Pushing the `proxmox_workflow_dispatch` role, playbook or
  `group_vars/proxmox_hosts/{workflow_dispatch,vault_workflow_dispatch}.yml` installs the dispatch timers
  (`proxmox-workflow-dispatch.yml`), which send the storage backstop runs.
  `format.yml` pushes Prettier commits to PR branches.
- `deploy.yml` path-ignores this file and all Markdown, so a docs edit may ride in a PR that deploys a role:
  only the role's own workflow runs. Never merge such a PR with `[skip ci]`: that skips the role's workflow too.

## Commands

```sh
# Python 3.14: Ansible 2.21 fails on 3.15, so don't merge renovate/python-3.x
pip install -r requirements.txt && ansible-galaxy collection install -r requirements.yml
python3 -m unittest discover -s scripts/tests -p 'test_maintenance*.py' -v
python3 scripts/tests/test_<name>.py  # proxmox_csi_bootstrap, node_retirement, deploy_preflight, drain_recovery,
                                      # deploy_lock, lock_sh, i915_compat, i915_acceptance, i915_lock,
                                      # proxmox_backup, proxmox_guest_startup
ansible-lint --offline                # no path argument: `.` silently skips roles/
```

Lint needs a `.vault_pass` (`ansible.cfg`): create a dummy only if none exists, never overwrite it.
Playbook runs need the real vault, SSH key and `PROXMOX_*` env; the inventory queries the live API.

## Safe vs ask first

- Safe: the tests, `ansible-lint --offline`, `yamllint`, `pre-commit run --files <changed files>`.
- Ask first (settings prompt for these): any `ansible-playbook`, including `--check` and `--syntax-check`,
  which change nothing but connect to live hosts with the vault and SSH key; `ansible-vault`; `gh workflow
  run`; merging PRs; `kubectl`/`helm` against the cluster; `scripts/maintenance_lock.py` acquire/release;
  `scripts/maintenance_lock_op.sh` hold/release; `lock.sh` acquire/release on VM300.

## Before calling a change done

Run the touched area's tests and `ansible-lint --offline`; for playbook changes, ask to run `--check`.
Report what ran. GPU work is done only when `i915-acceptance.yml` passes post-reboot; never reboot twice.
A new guest image (replaced VMs) uses `current-stack` mode instead, plus the OpenCL/OpenVINO check in `docs/i915-sriov.md`.

## Gotchas and past decisions

- Bumping `k3s_version` rolls the upgrade on merge (`roles/k3s_upgrade`, plays "Upgrade k3s on existing masters/
  workers" in `k3s.yml`): one node at a time, masters in place first, then each worker drained with evictions,
  binary swapped (install flags untouched), Ready on the new version and GPU back before the next. A failure stops
  the roll with the lock held; a downgrade or skipped minor fails before any change. The install script still runs
  only where `/usr/local/bin/k3s` is absent.
- kube-vip manifests stay out of the k3s auto-deploy dir, or the addon controller revokes their RBAC.
  The long leader-election timings are deliberate (etcd disk stalls; see the role defaults comments).
- i915 handlers keep "Reboot host" last and use `shutdown -r +1` because the runner lives on that host.
- Node retirement is enabled (`group_vars/all/k3s_node_retirement.yml`): one host at a time, skipped in check mode.
  Drain recovery uncordons only nodes in both the dispatch payload and the inventory, after all are Ready
  (`k3s.yml`). The TLS anchor `files/proxmox-api-trust.pem` expires 2027-06-14.
- Retained volumes are iSCSI LUNs from the storage VM (ADR 0017 in apps; `storage.yml`, `roles/storage_vm`). The
  Proxmox CSI topology labels and slot budget are gone (ansible#373). The iSCSI node plugin runs on the
  `node-role.kubernetes.io/worker` label from `roles/k3s_workers` (`docs/maintenance-coordination.md`
  "Retired Proxmox CSI topology").
- Maintenance lock (`docs/maintenance-coordination.md` "External maintenance coordination"): failed runs keep it; never remove one for being old.
  Releasing a failed run's lock: `docs/maintenance-lock-release.md`.
- apps owns ArgoCD's notifications ConfigMap/Secret (`create: false`, `bootstrap_cluster/tasks/argocd.yml`).
- Keep host i915 pins as double-quoted YAML (`key: "value"`): packer regex-reads them.
- Guest CCS: packer boots the K3s VMs with `i915.xelp_enable_ccs=1`, which needs the host PF to run CCS.
  Host `2026.09.16`+ only does with the same param, so `i915_sriov_grub_params` carries it; dropping it means
  dropping the guest param in the same change (`docs/i915-sriov.md` "Host and guest driver versions differ on purpose").
- The Proxmox host boots systemd-boot from `/etc/kernel/cmdline` (UEFI, ZFS root); `/etc/default/grub` is
  ignored there. `i915_sriov` appends missing params to the file and runs `proxmox-boot-tool refresh`; no other
  role edits that file.
- `docs/iscsi-*.md` and `docs/superpowers/` are history; #286 retired the iSCSI executor.

## Contracts

Changing a contract means changing both sides together; see `../CLAUDE.md`.

- ← terraform dispatch: `deploy.yml` (`repository_dispatch`, `K3S_DRAIN_RECOVERY_NODES`) and the drain
  recovery play in `k3s.yml`. ← terraform VM tags: groups in `inventory/proxmox.yml`.
- Maintenance lock ↔ terraform: `scripts/maintenance_lock.py`. `deploy.yml`, `storage*.yml` and terraform check it out
  from `main` (not the run's branch), while `roles/k3s_node_retirement` uses this copy.
- → apps runbooks, a person's lock: `scripts/lock.sh` (`acquire|release <op-suffix> <owner>`, operation
  `storage-cutover:<op-suffix>`; the `storage.yml` workflow's adopt step matches the `storage-restore` one byte for
  byte). Every deploy installs it and `maintenance_lock.py` from `main` to `/var/lib/homelab-maintenance/bin/` on
  VM300, unless a lock is held. `roles/k3s_common` installs `/usr/local/sbin/cutover-watch.sh` on the masters.
- → terraform, apps: org secret `KUBECONFIG_RAW` (`handoff` job in `deploy.yml`).
- ← apps: the `storage-fencer-token` Secret in `democratic-csi`. `roles/storage_vm/tasks/fencer-token.yml` copies its
  token and CA to `/etc/storage-fencer/` on the storage VM and restarts nothing. Two callers: `storage.yml` (one read;
  a missing Secret only warns) and the `fencer-token` job of `deploy.yml` (`storage-fencer-token.yml`: no lock, waits
  up to 10 minutes for the Secret, then fails). A deploy run that is red only in that job: re-run that job alone.
- ↔ packer: `group_vars/proxmox_hosts/i915_sriov.yml` (driver and kernel pin),
  `.github/workflows/i915-compat.yml`; `scripts/i915_compat.py` and its test match packer's byte for byte.
- → apps metrics: `argocd.yml` enables the applicationset and notifications metrics Services and
  sets `configs.params.controller.metrics.application.conditions: ComparisonError`. apps scrapes them
  (`infrastructure/configs/templates/argocd/servicemonitor-chart-metrics.yaml`) and alerts on them
  (`services/operations/kube-prometheus-stack/manifests/custom-rules.yaml`).
- → apps metrics: `inventory/hosts.yml` (pve `ansible_host`), `roles/proxmox_node_exporter/defaults/main.yml` (port
  9100) and `write_metrics` in `roles/proxmox_backup/files/homelab-backup.py` (metric names, `mode` values). apps scrapes
  and alerts on them in `services/operations/kube-prometheus-stack/manifests/pve.yaml`.
- → apps: `roles/bootstrap_cluster/tasks/{argocd,main,restore-certs}.yml`, worker labels in
  `roles/k3s_workers/tasks/main.yml`, NFS in `group_vars/all/vars.yml`.

## Git

Commit only in this repo. Never push or open PRs unless asked. Never commit secrets, `.vault_pass`, keys
or decrypted vault content.
