# k3s-block storage

`k3s-block` is the Proxmox NFS storage that holds the storage VM's data disks (apps ADR 0017). It was registered
once, by hand, through the retired `proxmox_csi_storage` role. That role, its playbook `proxmox-csi-storage.yml`
and its test were removed after the Proxmox CSI retirement (ADR 0017 Part 5); the last commit that has them is
`b826f17`. Task 5.4 deleted the CSI pool `k3s-csi`, the role `HomelabCSI`, the user `kubernetes-csi@pve`, its
token and their ACLs on 2026-12-06.

The registration the role ran, with the values recorded as live in apps
`docs/superpowers/reports/2026-10-05-proxmox-csi-production-setup.md` (NFS 4.2 from `10.9.9.30`, images only, node `pve`):

```sh
pvesm add nfs k3s-block --server 10.9.9.30 --export /mnt/apps/k3s-block --content images --nodes pve \
  --options vers=4.2
```

The NAS export (`apps/k3s-block` on TrueNAS) must exist first; its quota is recorded in apps `docs/proxmox-csi.md`
("quota" section). The live definition is in `/etc/pve/storage.cfg`, which the daily restic backup covers; nothing in
this repository runs the command.
