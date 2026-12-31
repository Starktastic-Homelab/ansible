# Releasing a maintenance lock after a failed run

Also linked from `maintenance-coordination.md` (failed operations). Revised 2026-11-23 after three reviews (correctness, safety, operability). Written offline; nothing live was touched. Refs:
- **PIN** = ansible `887269798650e88fed791bb4f22a47bf50ad17be` (short `8872697`), the commit CI checked the lock helper out at until 2026-11-23. It is on `origin/codex/storage-maintenance` only. CI now checks the helper out from ansible `main` (terraform `apply.yml`, `validate-and-plan.yml`; ansible `deploy.yml`, `storage.yml`, `storage-expiry.yml`, `validate.yml`). Records either helper wrote read the same.
- The release uses `scripts/maintenance_lock_op.sh` and its sibling `scripts/maintenance_lock.py`, both from one ansible `main` commit (4.1). Line cites `maintenance_lock.py:N` are that file on main. Main's helper is PIN's plus `execution.guard`; lines 1-82 are the same in both.
- ansible `origin/main` = `1eab126`, terraform `origin/main` = `a8aff78` when this was written.
- On 2026-12-06 every line cite of a file in ansible, terraform, packer or apps was checked again and set to ansible `9b393ad`, terraform `d265653`, packer `0b6c4cc` and apps `04e19e7`. Section 3.9 and questions 18 to 27 were added then. Later that day terraform #263 (`8cf228c`) changed `maintenance_apply.py`, and every terraform cite was set to `8cf228c`. Since then a `terraform-normal` lock can come from a run that drained, and a third refusal releases the lock (3.1). Questions 28 and 29 were added then. On 2026-12-10 every terraform cite was set to `ee8af26`, after terraform #267 to #269 (2026-12-09) moved the k3s VMs from telmate (`proxmox_vm_qemu`) to bpg (`proxmox_virtual_environment_vm`). Of those, only #267 changed `maintenance_apply.py`: it has no graceful shutdown, no `restart_vms` and no wwn guard (`csi_wwn_guard.py` is deleted). #267 added an adoption gate and clone-source checks on k3s creates and in destroy mode, so five refusal sites now release the lock (3.1). The ansible cites were checked again at `631da41` and the apps cites at `6e69a78c`. Cites `storage.yml@main:N` and `storage-expiry.yml@main:N` are the workflow files, not the playbooks of the same names.
- On 2026-12-18 it was decided that `scripts/lock.sh` lives in this repo and that `deploy.yml` installs it on VM300. This file changed in the same PR: section 3.10 is new, questions 18 and 20 are settled, every `deploy.yml@main:N` cite is set to the file with the install step, and the packer `build.yml` cites are set to packer `2166ea3`. The cites in 3.10 and in the section 3 rule on a reconcile are at ansible `230bb7e` plus that PR, terraform `103f7dc` and apps `e269910`. The other terraform cites are still at `ee8af26`. Since then only `apply.yml` moved (terraform #274): its cites here are 1 line low from line 39 and 24 lines low from line 91. Since 2026-12-22 the `k3s.yml` cites outside 3.10 name the play, not its lines (ansible #408 had moved them). The helper that ran the JSON rows (`live.py`) was removed on 2026-12-15; 2.1 says how the rows run now.

Tested offline:
- `scripts/tests/test_maintenance_lock_op.py` runs the script and the sibling helper as real processes against a temp root and a frozen schema-1 record in the format the PIN helper writes. It covers every exit code, hold then release at `held`, a held `guard` under `timeout` (exit 124, record unchanged, no process left), release refused while `execution.guard` is held, the NEW-record message, and the nonce never in any output. CI runs it (`validate.yml`).
- Checked by hand on 2026-11-23: main's helper verifies, advances and releases a record the PIN helper wrote, and the PIN helper reads main's result.
- `scripts/tests/test_lock_sh.py` runs `scripts/lock.sh` the same way: acquire, a refused second acquire, release only with the exact owner and operation, never a CI lock, and the nonce in no output, not under `sh -x` and not in argv. `scripts/tests/test_deploy_lock.py` runs the install step of `deploy.yml` against a temp folder. CI runs both. The root branch of `lock.sh` runs only on VM300.
- The 4.1 row builder ran offline with these file names. Not tried on real QGA.
- Every JSON row block below is ASCII and has no `$`.

Mark meanings:
- **Ben OK**: a live change. Ben approves each one, every time.
- **UNVERIFIED**: not proven from code. Section 7 says how to settle each one.

Precedent: one failed-run lock has been released by hand. That was ansible deploy 42144282965 attempt 1 (push), at stage `acquired`, on 2026-11-06, with Ben's approval. Both attempts ran the same SHA `1a21268`. Attempt 1 ran 01:30-01:34Z and failed; attempt 2 ran 01:43-01:48Z and passed (`gh run view --attempt 1|2`). The role fix #304 (`902db94`) landed later, at 08:53Z, so attempt 2 passed without it. Why it passed is not known. The release itself is per transcript research, not re-checked. **No terraform-held lock has ever been released by hand**, at any stage.

---

## 1. When to use this, and when not

Use it when all of these are true:
- `/var/lib/homelab-maintenance/operation.json` exists on VM300.
- Its `owner` is a CI run: `Starktastic-Homelab/terraform/<run_id>/<attempt>` or `Starktastic-Homelab/ansible/<run_id>/<attempt>`. Five workflows set this: terraform `apply.yml@main:116`, and ansible `deploy.yml@main:85`, `storage.yml@main:77` (when its `held_lock_owner` input is empty), `storage-expiry.yml@main:40` and `i915-sriov-upgrade.yml@main:29`. An ansible owner alone does not say which of the four ansible workflows holds the lock; the `operation` value (2.1) and the run's workflow name do. The script refuses any owner that is not `<a>/<b>/<digits>/<digits>` (`NOT A CI OWNER`); its test ties that shape to `deploy.yml`.
- Its `stage` is `acquired`, `applying`, `applying-k3s` (only `terraform-joint`) or `recovering`. Those are the only stages CI writes (`maintenance_lock.py:135`; `maintenance_apply.py@main:146,150`). `held` means a person took it over: stop and find out who, unless your own `held-by-me` marker (4.4) is there.
- That run attempt has ended (failed or cancelled), and no process of it is left on VM300 (2.3).

Do not use it:
- **While the owning run is still running or queued.** Wait. A cancel is Ben's call and has a cost: it leaves the 3.4 or 3.6 mess (a deploy cut mid `helm upgrade` leaves `pending-*` releases, `deploy.yml@main:65-66`).
- **Because the lock is old.** Age means nothing. The helper never takes over an old lock (`maintenance_lock.py:2`), and the docs forbid clearing one for its age or on a timer (ansible `maintenance-coordination.md:155-156`, terraform `storage-safe-maintenance.md:33-34`).
- **To get a pipeline moving.** A release is the last step of a reconcile, not a bypass. Releasing does not authorize targeted applies or skipping the pipeline (terraform `storage-safe-maintenance.md@main:137-140`).
- **For a lock a person took by hand** (owner `claude-code/...`, `lab/...`). Whoever took it releases it with `/var/lib/homelab-maintenance/bin/lock.sh release <op-suffix> <owner>` (ansible `scripts/lock.sh`), which reads the nonce from the record after an exact owner and operation match. The script of this runbook (`maintenance_lock_op.sh`) refuses those shapes, but a hand-made owner shaped like `a/b/1/1` would pass it: check the owner against `gh run view` (2.2).
- **For a run that failed at "Acquire" with `FileExistsError: ... '/maintenance/operation.json'`.** That run holds nothing (`maintenance_lock.py:57`). Deal with it after the real holder is released (5.2).
- **For a corrupt or empty record.** The helper refuses it with "Corrupt maintenance record; inspect manually without clearing it" (`maintenance_lock.py:74-75`). This runbook has no step that removes a record, corrupt or not. Bring it to Ben.

## 2. Identify the holder

### 2.1 Read the record without printing the nonce

Never `cat operation.json`. The file holds the nonce in plain text (`maintenance_lock.py:134-137`). Print only the safe keys.

The JSON row blocks of this runbook were written for a helper that was removed on 2026-12-15. A row is `["pve", "<one shell line for pve>", <seconds>]`. Run the rows of a file from the workstation `homelab-ws`, in one `ssh pve` call:

```bash
python3 -c 'import json,sys; [print(r[1]) for r in json.load(open(sys.argv[1]))]' rows.json | ssh pve 'bash -s'
```

- The lines reach pve on stdin, so no local shell reads their quotes. They run in order, and a failed line does not stop the next one. This form is UNVERIFIED on the real host (the rows themselves ran through the old helper).
- VM300 is reached as root with `qm guest exec 300` from pve.
- pve expands `$` before the guest sees it, so no row contains `$`.
- Every row is ASCII only.
- The third field was the helper's own timeout, at least the `qm --timeout` plus 30. `ssh pve` has none: only `qm --timeout` bounds a row.

```json
[
 ["pve","qm guest exec 300 --timeout 30 -- python3 -I -c 'import json,os; p=\"/var/lib/homelab-maintenance/operation.json\"; print(\"NO LOCK\") if not os.path.exists(p) else print({k: json.load(open(p)).get(k) for k in (\"schema\",\"owner\",\"operation\",\"stage\",\"created_at\",\"instance\")})' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(d.get(\"err-data\",\"\")); print(\"exit\", d.get(\"exitcode\"))'",60],
 ["pve","qm guest exec 300 --timeout 30 -- ls -la /var/lib/homelab-maintenance | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(\"exit\", d.get(\"exitcode\"))'",60]
]
```

From Ben's own shell on VM300, the same read is:

```bash
sudo python3 -I -c 'import json; d=json.load(open("/var/lib/homelab-maintenance/operation.json")); print({k: d.get(k) for k in ("schema","owner","operation","stage","created_at","instance")})'
```

Write down `owner`, `operation`, `stage` and `created_at` (UTC, written at acquire, `maintenance_lock.py:137`).
- `operation` picks the section. CI writes nine values:
  - `ansible-deploy` (`deploy.yml@main:152`): 3.6 and 3.7.
  - `terraform-normal`, `terraform-drain` or `terraform-destroy` (the k3s call, terraform `maintenance_apply.py@main:51`): 3.2 to 3.4. A `terraform-normal` lock can come from a run that drained: look for the D41 notice in its log (3.1).
  - `terraform-storage-normal` (the storage-root call of the same apply job: the same line, with `--chdir storage` from terraform `apply.yml@main:215`): 3.10 (facts in 3.9).
  - `terraform-joint` (terraform `maintenance_apply.py --joint`: the storage VM and every k3s VM in one run): 3.11.
  - `ansible-storage` (`storage.yml@main:253`) and `ansible-storage-expiry` (`storage-expiry.yml@main:124`): not covered by 3.6 or 3.7. Facts in 3.9.
  - `ansible-i915-upgrade` (`i915-sriov-upgrade.yml@main:113`): 3.8.
  - CI at these commits writes no other value. A lock that a person took by hand is not for this runbook (section 1). A person takes one with `lock.sh`; its operation is always `storage-cutover:<suffix>`. The code reads one such shape: the `storage.yml` workflow adopts a held lock only with owner `claude-code/storage-restore/<UTC ts>` and operation `storage-cutover:storage-restore` (`storage.yml@main:189,198`). The apps migration copy tool, removed in ADR 0017 Task 5.9, wanted `storage-cutover:<id>`.
- `instance` must equal `maintenance_runner_instance` (`roles/maintenance_runner/defaults/main.yml:2`; CI writes it at `apply.yml@main:115`, `deploy.yml@main:81`). If it is anything else, stop; `maintenance_lock_op.sh` refuses it too.
- If the read fails with a JSON error, the record is corrupt. Stop (section 1).
- Stray `stage-<hex>.json` files are left over from an interrupted `advance` (`maintenance_lock.py:160-162`). They are harmless. Leave them.

### 2.2 Match it to a run and an attempt

The owner names the repo, the run id and the attempt. A "Re-run" is a new attempt, so it gets a new owner: a rerun can never release the attempt before it.

```bash
gh run view <run_id> -R Starktastic-Homelab/<repo> --attempt <attempt> --json status,conclusion,event,headSha,headBranch,displayTitle,createdAt,updatedAt
gh run view <run_id> -R Starktastic-Homelab/<repo> --attempt <attempt> --log | tail -200
```

- Use `--log`, not `--log-failed`: a cancelled step is not `failure`, so `--log-failed` can show nothing.
- `status` must be `completed`. Note the `event` and `headSha`.
- For ansible, `repository_dispatch` means the run carried a payload, possibly `[]` (destroy mode, and normal mode without the D41 switch of 3.1, send `[]`, `maintenance_apply.py@main:62,160`; `deploy.yml@main:82-84`). Read it from the sender's `client-payload:` line (3.5).
- Find the last step and the last command that ran (grep for the last `Run ` header). **The stage alone does not tell you how far the run got** (section 3).
- `MAINTENANCE_OWNER` appears in the step's env block in the log. It must equal the record's `owner` exactly.

Check that nothing is in flight on the runner. Every repo here has self-hosted jobs:

```bash
for r in terraform ansible packer apps; do gh run list -R Starktastic-Homelab/$r --status in_progress; gh run list -R Starktastic-Homelab/$r --status queued; done
```

Five workflows take the lock (all `@main`):
- ansible `deploy.yml:151-163`, `storage.yml:242-270`, `storage-expiry.yml:114-140` and `i915-sriov-upgrade.yml:112-133` (it keeps the lock when its play schedules the host reboot; post-reboot `i915-acceptance.yml:133-171` releases it, 3.8);
- terraform `apply.yml`, whose apply job can take it twice on a merged PR outside destroy mode: the k3s step (`:195-203`), then the storage step (`:206-215`).

The two storage workflows also work on the runner before they look at the lock. `storage.yml` writes credentials and runs its gauges play (`storage.yml@main:108-115,154-163`), then looks (`:165-174`). `storage-expiry.yml` writes credentials and runs its preflight play (`storage-expiry.yml@main:71-78,88-111`), then looks (`:120-122`). While a lock is held, an hourly `storage.yml` run still does that work, then skips every later step but the cleanup (the `if` at `storage.yml@main:180-182`, `:214`, `:231-233`, `:244-247`, `:258`, `:269`; the cleanup at `:272-274`). Outside a backup window it warns first (`:165-174`). Inside one the warning step is skipped too (`:167`; `scripts/storage_ready.py@main:73-83`). The held lock fails no step, so the run can end green.

These jobs also run on `self-hosted` and ignore the lock (all `@main`, line of `runs-on`):
- ansible: `i915-acceptance.yml:39` (it takes no lock; in post-reboot mode it releases the upgrade's, 3.8), `deploy-preflight.yml:12`, `proxmox-backup.yml:16`, `proxmox-guest-startup.yml:17`, `proxmox-workflow-dispatch.yml:18`, `proxmox-zfs-trim.yml:17`, `ser2net.yml:16`, `storage-bridge.yml:16` and `validate.yml:81`;
- packer: `build.yml:25,55,84` (three jobs);
- terraform: `validate-and-plan.yml:55` (the plan job), `drift.yml:11` (daily 08:00 UTC, `:5`), `apply.yml:246` (the `cleanup` job; a PR closed without merging starts it too);
- apps: `refresh.yaml:15`.

### 2.3 Check that no process of the owner is left

A completed run in GitHub does not prove its container is gone. Main's helper, which CI and this release (4.1) both use, holds its `guard` flock only for the length of one helper call (`maintenance_lock.py:42-45`), so a dead job holds no flock. It also takes `execution.guard` for acquire, advance and release, again only for one call (`maintenance_lock.py:87-112`); if another process holds it, the call fails at once with `Maintenance execution is busy`. No CI path holds `execution.guard` across steps (nothing calls `execution()`). The PIN helper, used before 2026-11-23, had no execution mutex. Node retirement does call main's helper from the deploy checkout (`roles/k3s_node_retirement/tasks/main.yml@main:64-72,139-147`; enabled by `group_vars/all/k3s_node_retirement.yml@main:4`, though the role default `defaults/main.yml:3` and `maintenance-coordination.md:88` still say `false`), but only `verify`, which takes only `guard` (`maintenance_lock.py:141-143`).

Rows (read-only; 2.1 says how to run them):

```json
[
 ["pve","qm guest exec 300 --timeout 30 -- pgrep -a -x Runner.Worker | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(\"exit\", d.get(\"exitcode\"))'",60],
 ["pve","qm guest exec 300 --timeout 30 -- docker ps -a --format '{{.ID}} {{.Image}} {{.Status}} {{.CreatedAt}} {{.Names}}' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(d.get(\"err-data\",\"\")); print(\"exit\", d.get(\"exitcode\"))'",60],
 ["pve","qm guest exec 300 --timeout 30 -- stat -c '%i %U:%G %a %n' /var/lib/homelab-maintenance/guard /var/lib/homelab-maintenance/execution.guard | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(d.get(\"err-data\",\"\"))'",60],
 ["pve","qm guest exec 300 --timeout 30 -- cat /proc/locks | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\"))'",60],
 ["pve","qm guest exec 300 --timeout 30 -- python3 -I -c 'import time; print(\"vm300 boot\", time.strftime(\"%Y-%m-%dT%H:%M:%SZ\", time.gmtime(time.time()-float(open(\"/proc/uptime\").read().split()[0]))))' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(\"exit\", d.get(\"exitcode\"))'",60],
 ["pve","python3 -I -c 'import time; print(\"pve boot\", time.strftime(\"%Y-%m-%dT%H:%M:%SZ\", time.gmtime(time.time()-float(open(\"/proc/uptime\").read().split()[0]))))'",30]
]
```

In Ben's shell, the same checks are `pgrep -a -x Runner.Worker; sudo docker ps -a; stat -c '%i %U:%G %a %n' /var/lib/homelab-maintenance/*guard; cat /proc/locks; uptime -s` (local time).

What you want to see:
- `pgrep` exit 1: no job is running.
- No job container from the owner run, running or exited. Both jobs run in `container:` (`apply.yml@main:107-110`, `deploy.yml@main:75-79`).
- No line in `/proc/locks` with the inode of `guard` or `execution.guard`. The inode is the last number of the `MAJ:MIN:INODE` field.
- `execution.guard` either missing (the first release creates it, root-owned, 0660) or mode `660`. Another owner with another mode makes the release fail with `Execution guard group permissions changed` (`maintenance_lock.py:100-103`): stop and bring it to Ben.

**After a reboot:** if VM300's boot time is later than the record's `created_at`, no process of the owner can exist. A `Runner.Worker` or job container you see then belongs to another job. Wait for it to end; never override the check. If pve's boot time is later than `created_at`, it is the 3.8 shape.

If anything of the owner is still there, stop. The owner is not gone.

### 2.4 Leftover secrets after a dead runner (runner death, SIGKILL, reboot)

Cleanup steps are `if: always()`, which do not run when the runner itself dies:
- deploy writes `private_key.pem` and `.vault_pass` in the workspace and `~/.kube/config` in the container home (`deploy.yml@main:122-129`); it removes them at `:183-185`;
- terraform's `plan.tfplan` and `storage/plan.tfplan` hold prior state (`apply.yml@main:149-150`); they are removed at `:217-219`; `/tmp/kubeconfig` lives in the job container (`apply.yml@main:15,190-192`).

Look for them by name only, never read them. `<work>` is the runner's work directory, shown in the failed run's checkout log (UNVERIFIED: not in any repo):

```json
[
 ["pve","qm guest exec 300 --timeout 60 -- find <work> -maxdepth 6 -name private_key.pem -o -name .vault_pass -o -name plan.tfplan -o -name handoff.enc -o -path '*_github_home/.kube/config' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(d.get(\"err-data\",\"\")); print(\"exit\", d.get(\"exitcode\"))'",90]
]
```

**By hand (Ben OK, each one):** `rm -f` each file found, and `docker rm` the owner's exited container. Keep the runner workspace out of any evidence bundle.

## 3. Reconcile, by failure shape

Rules for every shape:
- Reconcile **while the lock is still held**. Only after every uncertain effect is resolved may the original owner release (`maintenance-coordination.md:164-165`).
- No GUI actions on VMs while you reconcile (`storage-safe-maintenance.md:32`).
- Hold every merge and push to terraform, ansible, packer and apps, every close of a terraform PR, and every manual dispatch of a self-hosted workflow (2.2 list), until section 5 is done. The next deploy, apply or storage run takes the lock straight after a release, and the others ignore it.
- This hold does not stop the `storage.yml` and `storage-expiry.yml` workflows:
  - The repo installs timers on the Proxmox host that dispatch them, hourly at :05 UTC and daily at 10:05 UTC (`group_vars/proxmox_hosts/workflow_dispatch.yml@main:5-13`; `roles/proxmox_workflow_dispatch/tasks/main.yml@main:103-112,147-155`, `templates/homelab-dispatch.sh.j2@main:8-13`). Both workflows also have a GitHub schedule (`storage.yml@main:42-43`, `storage-expiry.yml@main:18-19`).
  - Both take the lock when no record exists (`storage.yml@main:249-254`, `storage-expiry.yml@main:120-125`). So after a release, the next storage run can be the one that takes the lock.
  - Nothing is paused for a reconcile (question 20, settled 2026-12-18). The hold is the lock record: while any record exists, both storage workflows skip green (`storage.yml@main:165-174,249-251`; `storage-expiry.yml@main:120-122`). The pve timers and the GitHub schedules only start those workflows. A skipped run still writes the host gauges (`storage.yml@main:154-163`).
  - When the reconcile runs with the lock free (3.5, 3.7, 3.10), first take a person's lock, as root on VM300, Ben OK: `sh /var/lib/homelab-maintenance/bin/lock.sh acquire reconcile-<run_id> claude-code/reconcile-<run_id>/<UTC ts>`. Release it right before the resume, with `release` and the same two values, because the resume deploy fails at Acquire while any record exists.
  - Do the release and the resume outside :02 to :10 UTC, so no hourly run starts between them. A lock held at 10:05 UTC moves the daily expiry by one day.
  - Stopping `homelab-dispatch@*.timer` on pve is not used: any run of `proxmox-workflow-dispatch.yml` and any pve reboot starts it again, and GitHub's cron stays.
- It does not stop the daily schedule of terraform `drift.yml` either (08:00 UTC, on the runner, `drift.yml@main:5,11`). That job takes no lock and only plans. Close a drift issue it opens during the reconcile.
- Renovate merges no PRs: auto-merge and its windows are off in all five repos (Ben, 2026-12-19; question 26), so every apps merge is a person's. A merge is a push to apps `main`, which starts `refresh.yaml` on the runner (`refresh.yaml@main:4-5,15`). That job takes no lock.
- 2.3 reads a `Runner.Worker` process as a running job. While one exists, the 2.3 `pgrep` check does not pass and the release script refuses with `RUNNER JOB ALIVE` (`maintenance_lock_op.sh@main:41-44`). That a running job always has one is UNVERIFIED (question 27). If it does, a storage, drift or refresh run that the hold does not stop trips both for the minutes it is on the runner.

Which section, by `operation` (2.1):
- `ansible-deploy`: 3.6 and 3.7.
- `terraform-normal`, `terraform-drain`, `terraform-destroy`: 3.2 to 3.4.
- `terraform-storage-normal`: 3.10 (facts in 3.9).
- `terraform-joint`: 3.11.
- `ansible-storage`, `ansible-storage-expiry`: not covered by 3.6 or 3.7. Facts in 3.9.
- `ansible-i915-upgrade`: 3.8 ("The upgrade's own lock").
- 3.8 (a host reboot) goes by boot time, not by `operation`. Its pointer to 3.4 or 3.6 holds for the first two rows only. The `terraform-storage-normal` row and the `ansible-storage` row stay not covered after a reboot.
- No record (2.1 shows `NO LOCK`): 3.5 (a terraform run whose `apply` job succeeded and whose dispatch failed) or 3.7 (a deploy that failed after Release). A terraform run whose k3s step applied and whose storage step then failed is neither: it is 3.10. A terraform run that stopped at one of the refusals in 3.1 that release the lock (adoption gate, new control plane, clone source) is neither too: it released the lock itself before any change. So is a run that failed before acquire (the `Refuse a stale saved plan` step of `apply.yml`, `maintenance_apply.py@main:33-49`, or the `Require the storage plan` step, `apply.yml@main:169-175`): it never held the lock. A refusal in the storage step follows a k3s call that had no changes, because a PR changes one root (`validate-and-plan.yml@main:110,144-147`). After a stale-plan refusal the way on is a fresh PR (question 29).
- "Facts in 3.9" is not a reconcile. For `ansible-storage` and `ansible-storage-expiry` this runbook alone never makes the first line of section 4 ("Only after section 3 is done for the shape") true (3.9).

Read-only checks used below:
- **[P]**: `qm list`, `qm status <id>` and `qm config <id>` on pve (`ssh pve` from `homelab-ws`, or a `pve` row).
- **KUBE**: `k3s kubectl <args>` as root on the master, through a `pve` row running `qm guest exec 200 --timeout 60 -- k3s kubectl <args>` with row timeout 90 (Part 1 convention; storage-migration `part-4.md:27-28`). The k3s VMs are 200 (master), then 201-202 (workers) (terraform `variables.tf@main:23-27` default 200, not overridden in `terraform.tfvars`; `main.tf@main:29,61`; `terraform.tfvars:1,5`).
- Nodes: `KUBE get nodes -o wide`. A cordon shows as `SchedulingDisabled`.
- Pods: `KUBE get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded`. The `!` is not `$`, so it is safe.
- ArgoCD: `KUBE -n argocd get applications`.

### 3.1 How terraform moves the lock

This list describes the k3s call. The same job can then run the script again for the storage root (`apply.yml@main:206-215`; 3.9).

Before the script, and before any lock, the apply job runs the step `Refuse a stale saved plan` (terraform `scripts/apply_preflight.py`). For each root whose saved plan has changes it compares the lineage and serial inside the plan with `terraform state pull`. It stops the job on one of three lines: `Refusing apply: saved plan is stale (root <root>); nothing was changed and no lock was taken`, `Refusing apply: saved plan could not be compared with the current state (<ErrorType>) (root <root>); nothing was changed and no lock was taken`, or `Refusing apply: the saved plans change both roots; a PR changes one root (D25)`. `<root>` is `.` or `storage`. A saved plan without changes is not compared. The script below has no stale-plan check of its own any more. Its `:N` line cites in this runbook are from before that change, so they are some lines off: find the place by the words beside the cite.

`maintenance_apply.py@main`:
- before acquire it refuses with nothing held: an unknown mode, a bad `--chdir`, or a missing or failed `plan.exitcode` or `plan.tfplan` (`:33-45`); and destroy mode with leftover `import` blocks (`:47-49`);
- acquire (`:51`); the nonce is masked (`:52-53`);
- a saved plan with exit code 0 (`:46`) skips everything below (no init, no drain, no advance), releases, and writes `has_changes=false` (`:64`, `:151-160`);
- `terraform init` (`:65`);
- destroy mode: the clone-source check of `k3s_template_vmid` and `TF_VAR_base_vm_name`; on refusal it releases itself (`:66-78`). Destroy mode runs no plan, adoption gate or create check: its apply is a fresh `-auto-approve` plan (`:149`);
- otherwise: `terraform plan` (dispatch only, `:81-82`), then `show` (`:83`);
- the adoption gate; on refusal it releases itself (`:84-90`);
- the new-control-plane check, k3s call only, PR merge and dispatch alike: a plan that creates a control-plane VM (a create or a replace) and keeps a worker VM stops with `Refusing apply: this plan creates a control-plane VM (<master>) and keeps worker VMs (<workers>); a new control plane is a new cluster, so replace every k3s VM together (bump rebuild_nonce)`; it releases itself (terraform `scripts/k3s_replace_guard.py`, `new_master_keeps_workers`). The PR's plan comment shows the same text on a `REFUSED:` line, and that PR saves no plan;
- the clone-source check on every `proxmox_virtual_environment_vm` create; on refusal it releases itself. For k3s it checks the clone VMID and `base_vm_name` (`:93-106`); for storage, the template VMID, name and `virtio0` size (`:107-123`);
- the D41 switch: a normal-mode k3s call whose plan replaces a k3s VM prints `::notice::k3s VM replace: draining first (D41): <addresses>` and goes on in drain mode (`:124-129`). The lock keeps the operation `terraform-normal` it got at acquire (`:51`, `:129`). A replace is a `proxmox_virtual_environment_vm` change under `module.master_nodes[` or `module.worker_nodes[` whose actions hold both delete and create (terraform `scripts/k3s_replace_guard.py@main:13-20`). The storage call (`--chdir`) never switches (`:126`); destroy mode never reaches it;
- drain mode only: `get nodes`, then cordon all nodes, then drain all nodes, workers before masters (`:134-145`);
- `advance acquired -> applying` (`:146`);
- `terraform destroy` (destroy mode, `:147-148`), then `terraform apply` (`:149`). There is no `try` and no restart. bpg asks each replaced or destroyed k3s guest to shut down, and Proxmox force-stops one that outlasts 240 s (`stop_on_destroy = false`, `timeout_shutdown_vm = 240`, `modules/vm/main.tf@main:104-107`; terraform `storage-safe-maintenance.md@main:38-46` calls the force-stop source-read and unproven live);
- `advance applying -> recovering` (`:150`);
- release (`:151`);
- only then write `has_changes` and `drained_nodes` (`:154-160`).

"Drain mode" in this runbook means operation `terraform-drain`, or operation `terraform-normal` with the D41 notice in the k3s step's log. Search the log for the words `k3s VM replace: draining first (D41)`: the raw log shows a workflow command with a `##[...]` prefix in place of `::...::` (seen for `::warning::` in ansible run 47596381664), and the same may hold for `::notice::`. The cordon lines that follow are a second sign. Before the merge, the PR's plan comment names the replaced VMs on a `NOTICE:` line (`validate-and-plan.yml@main:99-100`; `k3s_replace_guard.py@main:24-26`).

There is no `finally` around this. Every failure or cancel after acquire keeps the lock, except the refusals that release it first: the destroy clone-source refusal (`:75-78`), the adoption gate (`:88-90`), the new-control-plane refusal, the k3s clone-source refusal (`:102-106`) and the storage clone-source refusal (`:120-123`). The create clone-source check runs when the plan creates a `proxmox_virtual_environment_vm` (`:91-92`), in both roots. Since terraform #267 the k3s module's VM is that type too (`modules/vm/main.tf@main:9`; storage `storage/main.tf@main:5`).

The nonce lives only in process memory (`:51-53`). After a failure it exists only in `operation.json`.

kubectl output is not captured (`run()` at `:58-60`; only `show` and `get nodes` pass `capture=True`, `:83`, `:134`), so cordon and drain lines reach the Actions log.

### 3.2 terraform failed before drain (stage `acquired`)

The log's last command is `terraform init`, `plan` or `show`, or in drain mode (3.1, a D41 switch included) `kubectl get nodes`. `show` and `get nodes` print nothing to the log (`:83`, `:134`), so a run cut during one of them shows no line of its own. A failed `show` or `get nodes` ends in a Python traceback that names the command. A stale-plan refusal is not this shape: it comes before the lock (3.1). An adoption-gate or clone-source refusal is not this shape: it released the lock (3.1).
- **State:** nothing changed.
- **Check:**
  - [P] `qm list` shows 200-202 running, on the same names as before.
  - `KUBE get nodes`: all `Ready`, and no `SchedulingDisabled` that this run caused.
- **By hand:** nothing.
- **Ben OK:** the release (section 4).
- **Never:** rerun the run before the release. It gets `FileExistsError` and adds noise.

### 3.3 terraform failed during drain (stage `acquired`, operation `terraform-drain`, or `terraform-normal` with the D41 notice)

The log's last command is a `kubectl cordon <node>` or a `kubectl drain <node>`.
- **State:**
  - A cordon failed: the nodes before it are cordoned.
  - A drain failed: **every** node is cordoned, the earlier nodes are drained, and one node is partly drained.
  - Nothing is applied, because `advance` never ran.
- **The lost list:**
  - `drained_nodes` was only in memory. It is written after release (`:154-160`), so it is gone.
  - A later drain run skips nodes that are already cordoned (`:140-141`), so ansible would never uncordon them.
  - Rebuild the list from the log: every node whose line from the cordon loop is not "already cordoned". The loop cordons every node before the first drain (`:142-145`); read only its lines, not what the drains print. The exact kubectl wording is UNVERIFIED.
  - Nodes that were cordoned before the run must stay cordoned.
- **Check:** `KUBE get nodes`, and the pods and ArgoCD checks above.
- **By hand (Ben OK, each node):** `KUBE uncordon <node>` for each node in the rebuilt list. Then wait until the pods and ArgoCD are healthy.
- **Ben OK:** the release.
- **Never:**
  - Release with nodes still cordoned and then rerun drain. That loses the list for good.
  - Guess the list from the current cordons.

### 3.4 terraform failed during or after apply (stage `applying`, or `recovering`)

The log shows `terraform destroy` (destroy mode) or `terraform apply` output (`:147-149`), then an error or a cancel. The script prints no shutdown line: bpg shuts each replaced guest down inside terraform (`modules/vm/main.tf@main:104-107`). Before terraform #267 (2026-12-09) the script printed "Graceful shutdown before Terraform: ..." first.

**Possible states:**
- **Apply failed or was cut during a destroy:** bpg asks each old guest to shut down. Proxmox force-stops a guest that outlasts 240 s (`modules/vm/main.tf@main:104-107`; terraform `storage-safe-maintenance.md@main:38-46`, which calls the force-stop source-read and unproven live).
- Nothing restarts a VM after a failed apply, so VMs can be left stopped, deleted or half-created (terraform `storage-safe-maintenance.md@main:45-46`).
- Each VM's `terraform_data.generation` changes only after that VM's destroy has completed (terraform apply run 48439924637, 2026-12-10). So after a failed destroy the generation is still the old one, and the next plan shows that replace again. Read that plan and bring it to Ben before any merge. The recovery the design names is D50(i), which bumps `rebuild_nonce` (`modules/vm/main.tf@main:1-3`; `storage-safe-maintenance.md@main:48-65`, which sends readers to this section).
- Fresh guests have no k3s (`maintenance_apply.py@main:152`).
- **Destroy mode where destroy succeeded and apply failed:** the VMs are gone.
- **SIGKILL, runner death or host reboot:** VMs may be stopped, deleted or half-created. State may not be saved: the backend has no state locking (terraform `README.md@main:112-113`). UNVERIFIED. Do 2.4.
- **Drain mode** (3.1, a D41 switch included): add everything from 3.3. All nodes are cordoned, and the list is lost.
- **Stage `applying`, but the log shows apply complete:** the run died at `:150`. Treat it like `recovering`.
- **`recovering`:** the apply succeeded but the release failed (`:151`). VMs are fine. No `GITHUB_OUTPUT` was written and no dispatch was sent.

**Check:**
- [P] `qm list`; `qm status 200`, `201` and `202`; and `qm config <id>` (`name`, `smbios1`, disks) for every vmid in the plan.
- [P] `pvesh get /nodes/localhost/tasks --source active` must show no `qmshutdown`, `qmstop` or `qmdestroy` task for 200, 201 or 202. bpg's shutdown is a Proxmox task that can force-stop the guest up to 240 s later (terraform `storage-safe-maintenance.md@main:41-44`), and a cancel of the run does not end it. UNVERIFIED: not seen live. If one is active, wait until it ends and check again before any `qm start`, uncordon or release.
- KUBE may be dead here. The only route is VM 200 (`terraform.tfvars@main:1` has one master), and a new control plane takes every worker, so a control-plane replace takes every node (the workers are destroyed first and created last, `depends_on` in terraform `main.tf`; a plan that creates a master and keeps a worker is refused, 3.1). If KUBE does not answer, use [P] only: `qm list`, `qm config 200|201|202`, and `qm guest exec <id> --timeout 30 -- systemctl is-active k3s k3s-agent` (row timeout 60).
- If KUBE answers: `KUBE get nodes -o custom-columns=NAME:.metadata.name,UUID:.status.nodeInfo.systemUUID,UNSCHED:.spec.unschedulable`, and compare `UUID` with `smbios1` to tell an old VM from a fresh one. A fresh guest has no k3s, so it has no Node yet.
- Pods and ArgoCD, as above, when KUBE answers.
- Do not read terraform state. Get the plan shape from the failed run's log, or from the next PR's plan comment.

**Before any `qm start` of an old VM, check its disks and stop on any doubt:**
- A k3s VM's `qm config` holds only the `virtio0` disk and the `ide2` cloud-init drive (`modules/vm/main.tf@main:45-53,75-77`). Any other drive is unexpected: stop and bring it to Ben.
- Retained volumes never appear in a k3s VM's `qm config`: they are iSCSI from the storage VM (terraform `storage-safe-maintenance.md@main:80-82`). The two-writer risk is now an old worker's iSCSI session. Never reattach storage to an unfenced old writer (`:139-140`), and review current writer holds and generation-retirement evidence first (`:35-36`).

**By hand, each one Ben OK, and only after Ben has read the log:**
- `qm start <id>` for an **old** VM the run left stopped, after the disk check above. Do not start a half-built replacement unless Ben decides to.
- After a failed VM destroy (D50(i), terraform `storage-safe-maintenance.md@main:55-56`): start every old VM the run left stopped, then wait until `KUBE get nodes` shows every node `Ready` before the release.
- In drain mode, rebuild the list as in 3.3 and **write it down** while the lock is held. Then, still under the lock, uncordon each node on the list that survived (old VM, `Ready`) and that the failed run's plan did not replace (the replaced VMs are on the PR plan comment's `NOTICE:` line, `validate-and-plan.yml@main:100`, and, for a D41 switch, on the run's `::notice::k3s VM replace: draining first (D41): <addresses>` line, `maintenance_apply.py@main:128`; a checkbox `terraform-drain` run prints no notice, `:126`; other deletes are only in the PR plan comment). Leave the others for 5.2.
- Nodes that will be replaced need no uncordon: a recreated Node starts schedulable, because deploy's retirement deletes the stale Node first (`k3s.yml@main`, play "Retire verified replaced worker Nodes"; `maintenance-coordination.md@main:80-82`). Check that after the resume deploy (5.2).

**Ben OK:** the release.

**Never:**
- "Re-run" the failed run. A rerun first runs the step `Refuse a stale saved plan` (3.1): if the failed run saved any state, its saved plan is stale, and the rerun stops there with nothing changed and no lock taken. That check does not make a rerun safe: it compares nothing without a saved plan (a dispatch, destroy mode), and it finds no mismatch if the failed run did not change state or its state was not saved (question 5). Past it the rerun takes the lock again. It re-runs the clone-source check (`:66-78` in destroy mode, `:91-123` otherwise) and, outside destroy mode, the adoption gate (`:84-90`), which release on refusal. In drain mode it then re-cordons and re-drains every node (and computes `drained_nodes` as `[]`, because they are all cordoned already, `:140-141`). Then `terraform apply plan.tfplan` re-runs the replace against half-built VMs.
- Run targeted applies.
- Dispatch terraform `apply.yml` after a failed replace (terraform `storage-safe-maintenance.md@main:54`, D50(i) step 1).
- Dispatch ansible by hand after a failed replace. This is the runbook's own rule; D50(i) does not state it.

Resume is in 5.2 (D50(i) steps 4-5, terraform `storage-safe-maintenance.md@main:58-61`, for a failed VM destroy).

### 3.5 Dispatch failed after release (no lock held)

- **What happened:** the `apply` job succeeded, then `trigger-ansible` failed or was cancelled (`apply.yml@main:221-235`).
- **Not this shape:** a dispatch is also not sent when the k3s step applied changes and the storage step of the same job then failed or was cancelled (`apply.yml@main:167-168,206-215`). Then `trigger-ansible` did not run (`apply.yml@main:224-226`), so its log has no `client-payload:` line. The lock is then free, or that run holds it with operation `terraform-storage-normal`, or another run has taken it since. 2.1 shows the owner: a lock with that run's own owner is this case, not the "someone else's" of the check below. The 5.2 rerun rule does not allow a rerun of that run: its k3s step ("Acquire ownership and execute infrastructure operation") ran `terraform apply`, so its log has the apply output (5.2, "The marker"). That shape is 3.10.
- **Check:** section 2.1 shows `NO LOCK`. If a lock is shown, it is someone else's.
- **Payload:** it is in the `trigger-ansible` step log, on the `client-payload:` line (`apply.yml@main:235`), for example `{"drained_nodes": []}` in terraform run 44822075349. Job outputs cannot be read back after the run, so the log is the only copy.
- **By hand (Ben OK):** resend the original payload, unchanged, one quoted string per node:
  ```bash
  cat > /tmp/dispatch.json <<'JSON'
  {"event_type":"infrastructure-changed","client_payload":{"drained_nodes":["kube-worker-01","kube-worker-02"]}}
  JSON
  gh api -X POST repos/Starktastic-Homelab/ansible/dispatches --input /tmp/dispatch.json
  ```
  Use the exact names from the log; for an empty list, use `"drained_nodes":[]`. The dispatched deploy runs ansible `main` as it is now.
- **Never:** rerun drain or apply to rebuild the list (`storage-safe-maintenance.md:27-29`, `maintenance-coordination.md:83-85`).
- Re-running only the failed `trigger-ansible` job may reuse the apply outputs. That is UNVERIFIED. If it does not, it reruns `apply` (see 3.4, Never). Do not use it until it is settled.

### 3.6 ansible deploy failed before Release (stage always `acquired`)

- **Why the lock stays:** deploy never advances (`deploy.yml@main:151-163`), and Release has no `if:`, so any failure after Acquire keeps the lock by design. The step log shows how far it got. A deploy that fails in the step before Acquire (`Install the lock tools on the runner host`, `:133-149`) holds nothing and has changed nothing in the cluster.
- **Find the play:** look up the last play of the run log in `k3s.yml@main`. The names below are its `- name:` lines; read their lines on the day (`grep -n '^- name:' k3s.yml`):
  - "Lab guard", "Wait for SSH availability on all nodes": no change.
  - "Initialize k3s cluster", "Harvest cluster token & VIP check", "Join additional masters": control plane may be half-done.
  - "Upgrade k3s on existing masters": a master may be half-upgraded (binary replaced, restart or readiness failed). Masters are not drained. The roll stops at that node.
  - "Upgrade k3s on existing workers": **a worker may be left cordoned by the role** (it drains the worker first), and half-upgraded. The roll stops at that node. Uncordon only after the failed task is read, with Ben's OK.
  - "Retire verified replaced worker Nodes": live (retirement is enabled, 2.3). Stale Node objects may be deleted.
  - "Join workers": agents may be half-installed.
  - Between the two runs of `k3s.yml` the deploy asks whether the storage VM still needs its first good run (step "Check whether the storage VM needs its first run"). If it does, the step "Prepare a new storage VM before any app starts" runs `storage.yml` under this lock. A failure in either: the cluster is up, **ArgoCD has not started and no app runs**. The storage VM exports a volume only after its checks, so the data is untouched. Read the storage error first (`new-root-create`, `lv-missing`, `vg-missing`: apps `storage-vm-rebuild.md`, "Together with the k3s VMs"). After the fix: release, then rerun the deploy or dispatch it. The new run asks the storage VM again.
    - One exception: the answer turns to "in service" as soon as the volumes were reconciled. If `storage.yml` failed after that (the first boot check, a volume growth), a rerun skips it and starts the apps. The volumes passed their checks, but first fix the cause and get a green dispatch of `storage.yml`.
    - The check also fails when the inventory lists no storage VM, for example after a Proxmox API timeout. Then no app was touched: release and rerun.
  - "Recover nodes drained by Terraform": **drained nodes stay cordoned**.
  - "Bootstrap cluster": nodes are already uncordoned; ArgoCD or helm may be half-applied.
  - The role internals behind these effects were not read.
- **Check:**
  - `KUBE get nodes`, pods, ArgoCD.
  - Helm stuck releases (the warning is at `deploy.yml@main:65-66`): `KUBE get secret -A -l owner=helm,status=pending-upgrade`, then the same with `pending-install` and `pending-rollback`.
- **Know where the cause lives.** A rerun runs the run's own SHA: `deploy.yml@main:92` checks out with no `ref`. So:
  - Cause outside the ansible repo (runner resources, a transient error): no commit is needed.
  - Cause needs an ansible commit: merge the fix while the lock is held (Ben OK; this one merge is the exception to the hold). Its push deploy fails at Acquire (`maintenance_lock.py:57`), which is expected and holds nothing. Do not rerun the original run: it would run the unfixed code.
- Whether a full rerun of `k3s.yml` is safe after every play's failure is UNVERIFIED: the docs only say retirement is a no-op on an unchanged generation (`maintenance-coordination.md:89-91`), and the 11-06 precedent covers one failure in "Run K3s Playbook". Bring the failed play to Ben before the resume.
- **Dispatched runs:**
  - The payload is only on that run. A later push or manual run uses `[]` and never uncordons (`deploy.yml@main:82-84`).
  - Keep the run's `drained_nodes` from the terraform run log (3.5).
- **Ben OK:** the release.
- **Never:** run `ansible-playbook` by hand against the cluster to "finish" a deploy.

### 3.7 ansible deploy failed after Release (no lock held)

- **What happened:** `Encrypt kubeconfig`, `Upload` or the `handoff` job failed (`deploy.yml@main:168-208`). The cluster is deployed, but `KUBECONFIG_RAW` was not rewritten.
- **Check:** 2.1 shows `NO LOCK`.
- **Resume (Ben OK):** `gh run rerun <run_id> -R Starktastic-Homelab/ansible` (the whole run). It takes the lock again and runs all of `k3s.yml`. Do not use `--failed` here: if only `handoff` failed it reruns `handoff` alone, and the artifact it needs is kept 1 day (`deploy.yml@main:181`); whether a new attempt can read it is UNVERIFIED.
- For a dispatched run, send the 3.5 dispatch with its payload instead.
- **Only the `fencer-token` job is red** (`provision` and `handoff` are green): the deploy is complete and `KUBECONFIG_RAW` is written. That job takes no lock and uses nothing `provision` leaves behind. Resume (Ben OK): re-run that job alone, `gh run rerun <run_id> -R Starktastic-Homelab/ansible --job <job_id>`, with the id from `gh run view <run_id> -R Starktastic-Homelab/ansible --json jobs --jq '.jobs[] | select(.name == "fencer-token") | .databaseId'`. Never re-run the whole run for it: that takes the lock and runs all of `k3s.yml` again. Until the job is green the storage VM keeps the token it had; the next `storage.yml` run copies the new one too. A one-job re-run is UNVERIFIED on this repo: GitHub documents that it runs that job and the jobs that need it, and keeps the results of the earlier jobs.

### 3.8 Killed by a host reboot

- **Signs:** pve's boot time (2.3) is later than the record's `created_at`. One known cause was `i915-sriov-upgrade.yml`: its play schedules `shutdown -r +1` (`roles/i915_sriov/handlers/main.yml@main:32-38`, on by default, `defaults/main.yml@main:27`, `tasks/main.yml@main:285-287`), and a job the runner started in that minute died in the reboot. That workflow now holds the lock itself from before its play until after the reboot (`i915-sriov-upgrade.yml@main:112-133`), so a deploy, an apply or a storage run cannot take it in that minute. A record of another owner that is older than the boot still means a job died in a reboot: look for what rebooted the host.
- **The upgrade's own lock** (operation `ansible-i915-upgrade`, stage always `acquired`). The upgrade run takes it before its play and never advances it. Read the run (2.2), then go by what it shows:
  - The run is green and pve's boot time is later than `created_at`: this is the planned state. The play scheduled the reboot, wrote a marker file on the runner (`roles/i915_sriov/handlers/main.yml@main:22-30`), and the step "Release ownership unless the host reboots" kept the lock (`i915-sriov-upgrade.yml@main:127-133`). Until a release, every deploy and terraform apply fails at Acquire, both storage workflows skip green (section 3 rules), and `MaintenanceLockStale` fires after 6 hours. Release: start post-reboot acceptance from `main`, with the run id from the record's owner (Ben OK): `gh workflow run i915-acceptance.yml -R Starktastic-Homelab/ansible -f mode=post-reboot -f installation_run_id=<run_id>`. Its step "Release the installation's maintenance lock" (`i915-acceptance.yml@main:133-171`) runs before the GPU probes and releases only a record whose owner is that run and its latest attempt, whose operation is `ansible-i915-upgrade`, and that is older than the runner's boot. For any other record it prints a warning and leaves it. A failed probe after that step leaves no lock. Never re-run the upgrade run while it holds the lock: the new attempt fails at Acquire, and acceptance then refuses the run.
  - The run is green and pve's boot time is earlier than `created_at`: the reboot has not happened yet (it comes one minute after the play), or it never came. Acceptance started now prints a warning and keeps the lock. Wait two minutes and read the boot time again. If the host still did not reboot, stop and bring it to Ben: do not reboot by hand (`docs/i915-sriov.md`).
  - The run is red at "Run i915 SR-IOV upgrade playbook", or at "Release ownership unless the host reboots": the lock is kept on purpose, as in 3.6. Read which task failed and whether the log shows the handler "Reboot host". Acceptance refuses a run that is not `success` (`i915-acceptance.yml@main:123`), so this lock is released by hand: check the host first (`docs/i915-sriov.md`, "Host-driver recovery and GPU acceptance"), then section 4 with Ben's OK, after the 2.3 boot-time check if the reboot was scheduled.
  - The run is red at "Acquire external maintenance ownership": it never held the lock and changed nothing on the host. The record is another owner's.
  - Acceptance was dispatched from another branch than `main`, or in `current-stack` mode: its release step is skipped and the lock stays. Dispatch it again from `main` in `post-reboot` mode.
  - Not seen live (UNVERIFIED): the first real run of this path is the next host driver bump. The marker handler and both workflow scripts are covered by `scripts/tests/test_i915_lock.py` only.
- **Reconcile:** like 3.4 (or 3.6 for deploy). The k3s VMs come back only by their own onboot setting (`on_boot`, `modules/vm/main.tf@main:15`), after VM 100 (`group_vars/proxmox_hosts/guest_startup.yml@main:7-8`). Do 2.4.
- That onboot start has one retry. `pve-guests` starts each onboot guest once, and refuses one whose storage is not up yet (late NFS). `homelab-guest-autostart.service` (role `proxmox_guest_startup`) then waits up to 30 minutes for `k3s-block` and starts every onboot guest that is still stopped and not locked, once per boot. After that the hourly `health` run reports each onboot guest that is not running (`docs/backup-and-restore.md`, "Checks the backup refuses or flags").

### 3.9 Facts: the storage root and the storage workflows

Facts only. The steps for `terraform-storage-normal` are in 3.10. This runbook has no reconcile or resume steps for the two ansible operations. The release script does not test `operation`: it reads only `owner` and `nonce` from the record (`maintenance_lock_op.sh@main:70-71`), and the helper wants only a non-empty string (`maintenance_lock.py:70-71`). So `verify ok` (4.3) does not show that this runbook covers the lock. Section 4 starts with "Only after section 3 is done for the shape". Section 3 has no steps for the two ansible operations, so this runbook alone never makes that line true for them. What comes before a release of such a lock is in the apps runbook that sent the reader here. For a failed storage apply it is 3.10, with apps `storage-vm-rebuild.md`. Both are below.

**terraform, operation `terraform-storage-normal`:**
- **When:** on a merged PR outside destroy mode, never on a manual dispatch, in the step after the k3s step of the same job (`apply.yml@main:206-215`, `if` at `:208`). Both steps use one owner (`apply.yml@main:116`).
- **What it runs:** normal mode, from the saved plan in `storage/` (`apply.yml@main:215`; `maintenance_apply.py@main:35-37`, `:60`). It makes no plan (`:81-82` runs only without a saved plan) and no drain: it never makes the D41 switch (`:126`, `not workdir`), so it never enters the drain branch (`:130`). Three checks can refuse, and each releases the lock first: the adoption gate (`:84-90`), the storage clone-source check (`:107-123`: first create only, template VMID, name and `virtio0` size) and, for a plan that deletes the storage VM, the delete guard (`scripts/storage_delete_guard.py`, terraform #286).
- **VMs:** the script shuts down and starts no VM in either call, and it prints no VM line. The graceful-shutdown and restart steps were removed with terraform #267. What `terraform apply` does to the storage VM is set in its resource. A destroy hard-stops it (`stop_on_destroy = true`, terraform `storage/main.tf@main:94-95`). While `prevent_destroy = true` is set (`:102`), a plan that destroys or replaces it fails; the plan job lifts it only for the plan of a PR that changes `generation` (terraform `docs/storage-safe-maintenance.md`, "Storage VM rebuild: the lift at plan time"). An offline-only update fails instead of power-cycling it (`reboot_after_update = false`, `:98-99`). What a failed or partial storage apply leaves behind is still UNVERIFIED, so 3.10 reads the state and assumes nothing (question 18).
- **Stage `acquired`:** this call ran no `terraform apply` (`maintenance_apply.py@main:146` comes before `:149`). Either the plan had no changes and the call ended before its release was done (`:64`, `:151`), or the call failed or was cut before or inside the advance at `:146`, for example in `terraform init` or `show` (`:65`, `:83`). An adoption-gate, clone-check or delete-guard refusal releases first and leaves no lock (`:88-90`, `:120-123`). An interrupted advance leaves the old record (`maintenance_lock.py:159-162`).
- **Stage `applying`:** `terraform apply plan.tfplan` in `storage/` (`maintenance_apply.py@main:149`) may have started, failed, been cut or finished. If it finished, the call died at `:150`.
- **Stage `recovering`:** the storage apply finished and the call ended before its release was done (`maintenance_apply.py@main:150-151`).
- **The k3s call ran first and may have applied.** No stage of this lock shows it. Read the k3s step's log ("Acquire ownership and execute infrastructure operation", `apply.yml@main:195`), not the storage step's. Since terraform #267 the script prints no line of its own that marks the apply: nothing comes between the advance to `applying` (`maintenance_apply.py@main:146`) and `terraform destroy` or `apply` (`:147-149`). If the k3s step shows `terraform apply` or `destroy` output (5.2, "The marker"), that call reached its apply. Or read the plan run that uploaded the PR's plan, which prints "Plan generated with Exit Code: <n>" for the k3s root (`validate-and-plan.yml@main:108`): 2 means the k3s plan had changes (`maintenance_apply.py@main:46`).
- **No dispatch was sent** in any of these cases: `trigger-ansible` needs a successful `apply` job (`apply.yml@main:224-226`). No log line prints its values (`maintenance_apply.py@main:154-160`). `has_changes` is true when the k3s plan's exit code was 2 (`:46`, `:159`). `drained_nodes` is `[]` when the k3s call did not drain (`:62`, `:130`). It drained in drain mode when the k3s plan had changes (`:64`); drain mode includes a `terraform-normal` k3s call whose log has the D41 notice (3.1). Then only the cordon and drain lines are in the log, as in 3.3. The operation does not show the mode: in a drain-mode PR the storage call still runs with `--mode normal` (`apply.yml@main:215`), and a switched k3s call keeps `terraform-normal`.
- **Saved plans:** `storage/plan.tfplan` and `storage/plan.exitcode`, under `pr-<N>/<head sha>/storage/` in the plan bucket (`validate-and-plan.yml@main:190-200`; a PR with no storage tfvars removes that prefix, `:154-163`; `apply.yml@main:155-165` downloads `pr-<N>/<head sha>/`, the plans of the PR's head commit and no other).
- Sections 3.2 to 3.4 and the terraform shapes in 5.2 ("By shape") were written for the k3s call and do not cover this lock: see 3.10. The rerun rule in 5.2 ("Rules for every resume") still holds for this run: if either step's log shows that `terraform apply` or `destroy` ran (5.2, "The marker"), or the lock was left at `applying` or `recovering`, that rule does not allow a rerun.
- apps `docs/runbooks/storage-vm-rebuild.md`, section "Undo", has a row for a storage apply that fails with the lock held at `applying`. It says to read the apply log first, to release only with Ben's OK, and that the fix is a new terraform PR. The same list has a row for a clone check that refuses and a row for a delete that failed and left the old VM stopped. Its section "Why drain first" says that bpg hard-stops the storage VM before the destroy (the code agrees: `stop_on_destroy = true`, terraform `storage/main.tf@main:94-95`). apps `docs/runbooks/storage-vm-growth.md` ("Grow a data disk", step 3) says that a stale disk `size` in a terraform PR fails, that a larger one fails too, and that the config is unchanged either way (a lab test). These are docs and lab notes, not code. See question 18.

**ansible, operations `ansible-storage` (the `storage.yml` workflow) and `ansible-storage-expiry` (the `storage-expiry.yml` workflow):**
- **Owner:** the same shape as a deploy, `Starktastic-Homelab/ansible/<run_id>/<attempt>` (`storage.yml@main:77`, `storage-expiry.yml@main:40`).
- **Stage:** always `acquired`. Neither workflow advances (lock steps at `storage.yml@main:242-270`, `storage-expiry.yml@main:114-140`).
- **While a record exists:** a run takes no lock (`storage.yml@main:165-174,249-251`; `storage-expiry.yml@main:120-122`).
- **A run that fails after its lock step keeps the lock.** The release step has no `always()` (`storage.yml@main:267-270`, `storage-expiry.yml@main:137-140`). A run that fails before its lock step holds nothing: only that step takes the lock (`storage.yml@main:253`, `storage-expiry.yml@main:124`).
- **What starts them:** the pve timers and the GitHub schedules (section 3 rules), and a manual dispatch (`storage.yml@main:8`, `storage-expiry.yml@main:8`). The `storage.yml` workflow also starts on the `storage-changed` dispatch from apps (`storage.yml@main:38-39`; apps `.github/workflows/storage-dispatch.yaml@main:18-22`) and on a push to storage paths (`storage.yml@main:45-55`).
- **An adopted lock:** a `storage.yml` run dispatched with `held_lock_owner` adopts a person's restore lock and reconciles under it (`storage.yml@main:178-208,257-258`). It never takes or releases that lock (`:246`, `:269`). The record keeps the person's owner, `claude-code/storage-restore/<UTC ts>` (`:189`), which the release script refuses (`NOT A CI OWNER`, `maintenance_lock_op.sh@main:29-31`).
- This runbook has no reconcile steps for these holders. The apps runbooks cover the storage flows and send the release here: apps `docs/runbooks/storage-vm-bootstrap.md`, `storage-vm-crashed-create.md`, `storage-vm-cutover.md`, `storage-vm-expiry.md`, `storage-vm-fencing.md` and `storage-vm-restore.md`. Each asks for Ben's OK for the release. What comes before the release is in that runbook, not here. Three more describe a kept storage lock and do not link here: apps `storage-vm-growth.md`, `storage-vm-rebuild.md` and `pve-planned-reboot.md`. Two of the six (`storage-vm-crashed-create.md`, `storage-vm-expiry.md`) say the owner shape and the stage match 3.6. Both do match. The play list and the resume in 3.6 do not carry over: they are for `k3s.yml`. See question 19.

### 3.10 The storage root lock, and k3s applied with no dispatch (question 18)

A PR changes one root (terraform `scripts/apply_preflight.py`), so only two shapes exist. The one exception, a joint rebuild, is 3.11. The stage facts are in 3.9.

**A storage PR** (the k3s call had no changes and sent nothing). By stage of the `terraform-storage-normal` lock:
- `acquired`: no storage apply ran. On pve, read-only: `qm status 101` is `running`. Nothing by hand. Release (section 4, Ben OK). Resume: a rerun only if the 5.2 rule allows it, else a fresh PR; for a storage rebuild it must change `generation` again.
- `applying`: read the storage step's log for `Destroying...`, `Creating...` and `Apply complete!`. On pve, read-only: `qm list`, `qm status 101`, `qm config 101`, and `pvesm list k3s-block --vmid 9998` still lists both data images (terraform `storage/terraform.tfvars@main:12-23`). Then apps `storage-vm-rebuild.md`, section "Undo": the old VM left stopped is started, Ben OK; a new or half-created VM is fixed by a new terraform PR that changes `generation` again. Never rerun. During a rebuild the nodes stay cordoned until the export and compare gate passes (D10).
- `recovering`: the apply finished. Release (section 4, Ben OK), then apps `storage-vm-rebuild.md` "After the rebuild".

**A k3s PR** (its storage call is a no-change call: acquire, then release, `maintenance_apply.py@main:46,64,151`). After the k3s step applied, that call can fail three ways: the saved storage plan or its exit code is missing or invalid (`:39-45`, before acquire); a record exists at its acquire, which only a person's `lock.sh` can cause on the one runner; or the runner dies. In each case no dispatch was sent (`apply.yml@main:245-250`) and the new guests have no k3s.
1. Confirm: `gh run view <run> -R Starktastic-Homelab/terraform --attempt <n> --log`. The k3s step shows `Apply complete!`; job `trigger-ansible` did not run.
2. Read the record (2.1). `NO LOCK`: go on. That run's owner with `terraform-storage-normal` at `acquired`: the storage root is untouched; release (section 4, Ben OK). Another owner: that operation comes first.
3. Rebuild `drained_nodes` from the k3s step's cordon lines (3.3 method). A D41 run cordons every node, and the list is every node that was schedulable before (`maintenance_apply.py@main:140-141`). On 2026-12-10 it was `["kube-master-01","kube-worker-01","kube-worker-02"]`.
4. Ben OK, lock free, no run in progress, outside :02 to :10 UTC: send the dispatch with that list, with the command of 3.5. For the list of 2026-12-10 its JSON line is `{"event_type":"infrastructure-changed","client_payload":{"drained_nodes":["kube-master-01","kube-worker-01","kube-worker-02"]}}`. Expected: a `deploy.yml` run with event `repository_dispatch`. It waits for every node, uncordons the listed ones (`k3s.yml@main:156-182`) and bootstraps.
5. Never rerun that terraform run (5.2: its k3s step applied). Never use `gh workflow run deploy.yml` instead when the list is not empty: it sends `[]` (`deploy.yml@main:82-84`). The saved plan stays under `pr-<N>/` (question 13).

### 3.11 A joint rebuild failed (operation `terraform-joint`; no real failure yet)

The joint rebuild itself ran for real on 2026-12-31 (terraform #300, deploy run 52892238686) and succeeded. A failed joint rebuild has never happened: the first attempt, on 2026-12-30, stopped at a download before the lock and before any node was cordoned. So the ways out below are `(not rehearsed)`.

One run and one lock: it checks both saved plans, cordons and drains every node, waits up to 10 minutes until no retained volume is attached, applies `storage/`, then the k3s root. The log shows each part. While any of these is open, **merge nothing in terraform**: `main` already names the new images, so every next plan replaces the k3s VMs.

- **No lock, run red:** a check refused, or a volume stayed attached. Nothing was replaced, and the run uncordoned the nodes that it had cordoned. Fix the cause. A rerun is allowed: the saved plans are still good if the state did not move, and the preflight checks that.
- **`acquired`:** no apply ran. Either the run died before or during the drain, or an uncordon failed (the error names the nodes). On pve all four VMs still run. Ben OK: uncordon the nodes that the log shows as cordoned by this run, release (section 4).
- **`applying`:** the storage apply may have started, failed or finished; no k3s VM was touched. As 3.10 "A storage PR", `applying`. If VM 101 is gone from Proxmox and from the state, the next PR must change the storage root alone: terraform `docs/storage-safe-maintenance.md`, "Merged, but not rebuilt". If `Apply complete!` is there for `storage/`, go on as the next row, "before any k3s destroy".
- **`applying-k3s`:** the storage VM is new, and has exported nothing yet. Read the log for the k3s root's `Destroying...`:
  - **Before any k3s destroy** (all three k3s VMs still run, `kubectl get nodes` answers, all cordoned): the house comes back on the old cluster. Ben OK: release, then finish as a storage day: dispatch `storage.yml`, then apps `storage-vm-rebuild.md` "After the rebuild".
  - **After a k3s destroy:** as 3.4. The fix is a new terraform PR. Its plan changes the k3s root alone, and its deploy prepares the new storage VM before the apps.
- **`recovering`:** both applies finished; no dispatch was sent. Ben OK: release, then send the dispatch as in 3.10 step 4 with an empty list, because every node is new.
- Never rerun a `terraform-joint` run that reached `applying`: its plans are stale, and the preflight refuses them.

## 4. Release

Only after section 3 is done for the shape. 4.1 is prep, 4.3 is a dry check, and 4.4 and 4.5 change the lock. Both routes put `maintenance_lock_op.sh` and `maintenance_lock.py` from one ansible commit in one fresh directory on VM300; the script calls the helper next to itself.

### 4.1 Stage the files (Ben OK: this writes files on VM300)

On the workstation, in bash: start `bash` first (Ben's login shell is fish, where these lines fail) and keep that shell open until the 4.5 cleanup, since it holds `$W`. Write `"${S}:..."` (in zsh `$S:scripts` breaks). `S` is the ansible commit Ben read the two files at. It must be on `origin/main`:

```bash
W=$(mktemp -d)        # 0700
A=~/Projects/homelab/ansible
git -C "$A" fetch origin
S=<sha>               # the commit Ben read; for example: git -C "$A" rev-parse origin/main
if git -C "$A" merge-base --is-ancestor "$S" origin/main; then
  echo "on main"
  for f in maintenance_lock.py maintenance_lock_op.sh; do git -C "$A" show "${S}:scripts/$f" > "$W/$f"; done
  sha256sum "$W"/maintenance_lock.py "$W"/maintenance_lock_op.sh    # write both hashes down
else
  echo "STOP: $S is not on origin/main"
fi
```

- Stop if `on main` is not printed. Unmerged code was not reviewed.
- Take both files from the same commit. The script's test runs it against that commit's helper only.
- The hashes come from the commit, not from this page. VM300 must print the same two (last row below, or Route B's `sha256sum`).
- This is main's helper, not the PIN. It reads and writes the same schema-1 record, takes the same `guard`, and adds `execution.guard` (`maintenance_lock.py:83-126`, `:132`, `:147`, `:156`), so a release also refuses while another process holds execution.

**Route A, rows from the workstation (root over QGA, `/root/lock-release`).** Build the rows file, then run it as 2.1 says:

```bash
python3 -I - "$W" <<'PY'
import base64, json, pathlib, sys
w = pathlib.Path(sys.argv[1])
parse = "python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(d.get(\"err-data\",\"\")); print(\"exit\", d.get(\"exitcode\"))'"
rows = []
for name in ('maintenance_lock.py', 'maintenance_lock_op.sh'):
    b64 = base64.b64encode((w / name).read_bytes()).decode()
    mk = 'os.mkdir("/root/lock-release",0o700); ' if not rows else ''
    code = 'import base64,os; %sopen("/root/lock-release/%s","xb").write(base64.b64decode("%s"))' % (mk, name, b64)
    rows.append(['pve', "qm guest exec 300 --timeout 30 -- python3 -I -c '%s' | %s" % (code, parse), 60])
rows.append(['pve', 'qm guest exec 300 --timeout 30 -- sha256sum /root/lock-release/maintenance_lock.py /root/lock-release/maintenance_lock_op.sh | ' + parse, 60])
assert all(r[1].isascii() and '$' not in r[1] for r in rows)
(w / 'stage-rows.json').write_text(json.dumps(rows, indent=1))
print('rows:', [len(r[1]) for r in rows])
PY
```

- The first row refuses if `/root/lock-release` already exists, and each file is opened with `xb`. So only one operator can be staged at a time on Route A. Route B stages in `~/lock-release`, so exclusivity does not hold across the two routes: one operator at a time is a rule, not a mechanism. If it refuses, either someone else is mid-release (stop and find out who) or your own earlier staging failed half way (clean up as in 4.5, Ben OK, and stage again).
- The last row must print the two hashes you wrote down.
- The helper row is about 10.8 KB (helper at `1eab126`). The QGA argument size limit is UNVERIFIED. If that row fails, nothing ran in the guest; stop and use Route B.

**Route B, Ben's own shell on VM300 (`~/lock-release`).**

```bash
ssh ben@10.9.9.10 'mkdir -m 700 ~/lock-release'      # fails if it exists: stop and ask why
scp "$W"/maintenance_lock.py "$W"/maintenance_lock_op.sh ben@10.9.9.10:lock-release/
ssh ben@10.9.9.10 'sha256sum ~/lock-release/*'
```

- VM300 is `10.9.9.10` (qualification doc `:9`). This SSH route is the one used on 11-06; it is UNVERIFIED for this use.
- Ben runs `sudo` himself in 4.3-4.5. Claude never types a password.

### 4.2 The release script (`scripts/maintenance_lock_op.sh`)

Ben reads it, and its test, at `S` before staging. Usage, as root: `timeout 20 bash <dir>/maintenance_lock_op.sh <expected owner> <expected stage> verify|hold|release`.
- It never prints the nonce, and never passes it in argv or through an inner `sudo env`.
- It turns tracing off first (`set +x`), so `bash -x` or `SHELLOPTS=xtrace` cannot print the nonce (tested), and never uses `cmd && echo ok` (that does not stop under `set -e`).

Exit codes:

| Exit | Output | Meaning |
|---|---|---|
| 0 | `verify ok: ...`, then `advanced to held` or `released: ...` | done |
| 1 | a helper error, `pgrep failed`, `grep failed`, or `not root: run it with sudo` | refused; see the 4.3 stop list |
| 2 | `NOT A CI OWNER`, `unknown action`, `usage` | bad arguments, or a person's lock |
| 3 | `OWNER MISMATCH` | the record is not the run you named |
| 4 | `RUNNER JOB ALIVE`, `OWNER PROCESS ALIVE` | a job, or a process whose env names the owner (a step that outlived `Runner.Worker`), is running; wait, then run again |
| 5 | `HELD BY SOMEONE ELSE` | `held` without your own `held-by-me` marker |
| 6 | `NO LOCK` | no `operation.json` |
| 124 | (none) | `timeout 20` fired, most likely waiting on `guard` |

Why it is shaped like this:
- **The owner and nonce come from the record itself, so the helper's ownership check proves nothing here.** The real gates are:
  - the literal `want_owner`, which Ben copies from `gh run view` (2.2);
  - `verify` at the exact recorded stage;
  - the `held` marker, the runner and owner-process checks, the CI owner shape and the exclusive staging directory (4.1);
  - Ben's OK.
- There is no stage list: `verify --stage` refuses any stage the record does not hold (`maintenance_lock.py:78-79`), including an empty one. Only `held` is special, through the marker. terraform's stages live in terraform `maintenance_apply.py`.
- The owner-process check reads every `/proc/<pid>/environ` for `MAINTENANCE_OWNER=<owner>`, before the script sets that variable itself. An unreadable or vanished entry counts as clear; as root only a vanished pid is unreadable. It does not replace the `docker ps -a` check in 2.3.
- The owner needs no quoting: owners match `[a-zA-Z0-9_./:-]` (`maintenance_lock.py:130`).
- `HOMELAB_RUNNER_INSTANCE` is VM300's own `/sys/class/dmi/id/product_uuid`, lowercased: the value `roles/maintenance_runner/tasks/main.yml:5` checks against the reviewed instance. Every call checks it against `runner-instance` (`maintenance_lock.py:29-31`), and the record's `instance` must match it. Never create a second marker to get past a mismatch (`maintenance-coordination.md:167-168`).
- The root is fixed at `/var/lib/homelab-maintenance` (the role's `maintenance_runner_root`; the test ties the two). The helper's default is the container path `/maintenance` (`maintenance_lock.py:169`).
- Test hooks: `LOCK_OP_TEST_ROOT`, `LOCK_OP_TEST_INSTANCE_FILE` and `LOCK_OP_TEST_WORKER` are read only when the script is not root. As root it ignores them and sets a fixed `PATH`. Not as root, it refuses unless `LOCK_OP_TEST_ROOT` is set, so a run without `sudo` can never report `NO LOCK` for a directory it cannot read. So in production no environment value changes the root, the instance or the runner check. A source test pins the fixed `PATH` and keeps every hook inside the non-root branch.
- It runs as root on both routes, so group membership does not matter. `hold` written by root keeps the group: `_write` sets 0660 (`maintenance_lock.py:56-59`) in the setgid 2770 directory (role `tasks/main.yml@main:21-27`).
- `timeout 20` ends the script and its helper child if the helper waits on `guard` (`maintenance_lock.py:42`); tested.
- The nonce lives only in this root shell's environment and its python children. The shell exits when the script ends.
- If a Python traceback appears, it shows code lines, not values. The helper's error messages never include the owner or the nonce (`maintenance_lock.py:31`, `:75`, `:77`, `:79`, `:99`, `:103`, `:107`).

### 4.3 Dry check (no change)

Route A row (in a rows file of its own; 2.1 says how to run it):

```json
[
 ["pve","qm guest exec 300 --timeout 40 -- timeout 20 bash /root/lock-release/maintenance_lock_op.sh Starktastic-Homelab/<repo>/<run_id>/<attempt> <stage> verify | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(\"out-data\",\"\")); print(d.get(\"err-data\",\"\")); print(\"exit\", d.get(\"exitcode\"))'",90]
]
```

Route B: `sudo timeout 20 bash ~/lock-release/maintenance_lock_op.sh Starktastic-Homelab/<repo>/<run_id>/<attempt> <stage> verify`

Expect `verify ok: ...`. Stop on any other output. Examples:
- `OWNER MISMATCH`, `NOT A CI OWNER`, `HELD BY SOMEONE ELSE`, `RUNNER JOB ALIVE` or `OWNER PROCESS ALIVE` (wait, then retry), `NO LOCK`;
- staged hashes that differ from the ones you wrote down in 4.1 (wrong files staged);
- `Maintenance ownership mismatch`, `Maintenance stage mismatch`, `Corrupt maintenance record`;
- `Maintenance execution is busy` (another process holds `execution.guard`; check `/proc/locks`, 2.3). The dry check never sees this: `verify` takes only `guard` (`maintenance_lock.py:141-143`), so it first shows at 4.4 or 4.5. The 2.3 `/proc/locks` check is what covers it before then. Also `Invalid maintenance execution guard`, `Execution guard group permissions changed` (`maintenance_lock.py:99-107`);
- `pgrep failed`, `grep failed`, `not root: run it with sudo`;
- `Invalid maintenance guard`, `Maintenance guard group permissions changed`, `Maintenance directory must exist without symlink components`, `Expected a regular maintenance file` (`maintenance_lock.py:20,28,37,41`; a symlinked `operation.json` gives the last);
- `Missing or mismatched runner instance; check the host bind mount` (`maintenance_lock.py:31`). Never "fix the marker" (`maintenance-coordination.md:167-168`).

**Timeouts (Route A):**
- `exit None` (no exit code) means the outcome is unknown: `qm` stopped waiting, and the guest process may still be running (UNVERIFIED on real QGA). Re-run the 2.1 read. Never resend a `hold` or `release`.
- `exit 124` means the in-guest `timeout 20` fired, most likely while waiting on `guard`. Check `/proc/locks` (2.3) before trying `verify` again.

### 4.4 Stage handling (optional, Ben OK)

- `release` does not check the stage (`maintenance_lock.py:146-150`). **No advance is needed to release.**
- The doc shows `advance --stage <recorded> --next-stage held` as an optional marker that a person has taken over (`maintenance-coordination.md:159-164`). The 11-06 precedent skipped it.
- Use `hold` only if reconciling will take a long time and you want the record to say so. It also writes `held-by-me` in your staging directory; after that, pass `held` as the stage in 4.5.
- `held` is not a fence. terraform's own checks verify without a stage (`maintenance_apply.py@main:55-56`).
- If `hold` dies between the `advance` and the `touch`, the record says `held` with no marker, and the script refuses it from then on (exit 5). Do not create the marker by hand: bring it to Ben.

Same row or command as 4.3, with `hold` for `verify`.

### 4.5 Release (Ben OK)

Same row or command as 4.3, with `<stage-or-held> release` for `<stage> verify`. Send the Route A row in a rows file of its own. Expect `verify ok`, then `released: operation.json gone`.

- `released; a NEW record exists now` is a success: a queued job took the lock straight after. Read it with 2.1. Do not retry the release.

Clean up (Ben OK):
- Route A: `["pve","qm guest exec 300 --timeout 30 -- rm -rf /root/lock-release | python3 -c 'import json,sys; d=json.load(sys.stdin); print(\"exit\", d.get(\"exitcode\"))'",60]`
- Route B: `ssh ben@10.9.9.10 'rm -rf ~/lock-release'` (on VM300, not the workstation)
- Workstation: `rm -rf "$W"`

## 5. Verify, then resume

### 5.1 Lock free

- Run the row from 2.1 again. Expect `NO LOCK`.
- `runner-instance`, `guard` and `operations/` must still be there. A release unlinks only `operation.json` (`maintenance_lock.py:149`). `execution.guard` may now exist too; leave it.

### 5.2 Resume, by shape

Rules for every resume:
- **One ansible resume deploy, at ansible `main` as it is now.** Each deploy runs the whole `k3s.yml` and the bootstrap at its own SHA (`deploy.yml@main:92,154-160`), so rerunning several old runs can end on an older SHA.
  - If there is a `drained_nodes` payload to deliver: the 3.5 dispatch, with that payload (Ben OK). A dispatch runs current `main`, so it also carries any fix.
  - Otherwise: rerun only the newest failed deploy run whose `headSha` is ansible `main` now (`gh run view <id> --json headSha`): `gh run rerun <id> -R Starktastic-Homelab/ansible --failed` (Ben OK). If `main` has not moved, that is the original run.
  - If no failed deploy run sits at `main` now (for example the fix commit was `[skip ci]`): a manual run on `main`, `gh workflow run deploy.yml -R Starktastic-Homelab/ansible --ref main` (Ben OK; `deploy.yml@main:4`; it carries `[]`, `:82-84`).
  - Every other deploy run that failed at Acquire stays as it is.
- **A terraform run (the failed one, or one that failed at Acquire behind it) may be rerun only if** both of these are true. First: no `apply.yml` run attempt in the window shows that `terraform apply` or `destroy` ran (see "The marker"). The window is every attempt that ended after the `validate-and-plan` run that uploaded that PR's plan started (terraform `CLAUDE.md@main:36-39`; the upload steps are `validate-and-plan.yml@main:178-200`). Second: every other `apply.yml` run has completed when the rerun starts. The script no longer shuts VMs down itself, but terraform does: if the failed run's state was not saved (question 5), the plan is not stale, and the rerun re-applies the replace against whatever now holds those vmids (3.4, Never). A rerun whose saved plan is stale, or cannot be compared with the current state, is refused before the lock by the step `Refuse a stale saved plan` (3.1), in every mode that uses a saved plan: nothing changes and no lock is taken. Otherwise open a fresh PR (Ben OK).
  - **The marker:** since terraform #267 the script prints no line of its own before it changes anything. The advance to `applying` (`maintenance_apply.py@main:146`) is followed directly by `terraform destroy` (destroy mode, `:147-148`) and `terraform apply` (`:149`), and both print to the step log. Count an attempt as applied if its k3s or storage step, after the `terraform init` output (`:65`) and any D41 notice or cordon and drain lines (`:128`, `:143-145`), shows apply or destroy output: per-resource `Destroying...`, `Creating...` or `Modifying...` lines, `Apply complete!`, `Destroy complete!`, or an `Error:` from apply or destroy. `terraform show` prints nothing, because its output is captured (`:83`). On a dispatch run, `terraform plan` (`:82`) prints a plan first; that plan is not an apply. A stale-plan `Error:` from apply changed nothing, but count it anyway. An attempt from before terraform #267 (2026-12-09) printed "Graceful shutdown before Terraform: ..." or "::warning::Graceful shutdown skipped: ..." before every apply or destroy; for those, either line still counts. UNVERIFIED: the apply strings come from terraform, not from this repo. Confirm them on a real log, such as the terraform #264 merge run of 2026-12-09, before relying on them.
  - **Which attempts count:** earlier attempts of the same run too, not only other runs. When the k3s step applied and the storage step failed, the run's own k3s step holds the `terraform apply` output.
  - **When the log does not settle it:** treat the attempt as one that applied. That covers an attempt whose log is missing or cut short. It also covers an attempt that left the lock at `applying` or `recovering`: it passed the advance at `maintenance_apply.py@main:146`, which comes right before `terraform destroy` or `apply` (`:147-149`). terraform `CLAUDE.md@main:38` says "when unsure, count it". Whether GitHub keeps the whole log of a job whose runner died is UNVERIFIED (question 23).
  - **How to read them:** `gh run list -R Starktastic-Homelab/terraform -w apply.yml -L <count> --json databaseId,attempt,status,conclusion,createdAt`, then `gh run view <id> -R Starktastic-Homelab/terraform --attempt <n> --log` for every attempt of each run. The list fetches 20 runs unless `-L` is given (`gh run list --help`). In the list, a run's `attempt` value is the number of its latest attempt, so its attempts are 1 to that number. Without `--attempt`, `--log` shows only the latest attempt. `createdAt` is the start of the first attempt; `gh run view <id> --attempt <n> --json startedAt` gives the start of attempt n. A start is only a lower bound for the end of an attempt. All of this was seen on one run on 2026-12-06 (questions 22 and 24).
  - **One run at a time:** make the whole check again before each rerun, after the one before it has ended. A rerun that waits behind another run starts after it, with a plan that was saved before that run's apply. `apply.yml` sets one group and `queue: max` so that every run waits its turn and a newer run does not cancel a waiting one (`apply.yml@main:18-22`; terraform `CLAUDE.md@main:31-35`). GitHub's docs say that it does. terraform `CLAUDE.md@main:34` says that GitHub does not promise the order. It has not been seen on this repo (question 25). How `gh run list` shows a run that waits in the group is UNVERIFIED (question 21): count every run whose `status` is not `completed`.
- **Never rerun a drain-mode run while a node cordoned by a failed run is still cordoned.** A D41 switch counts as drain mode (3.1).
- **Any uncordon after the release:** right before it, run 2.1 (expect `NO LOCK`) and the 2.2 in-flight check, with merges still held.
- A saved-plan run leaves `pr-<N>/` in the plan bucket when `check-conditions` or the apply failed or was cancelled, or when the run was cancelled before `cleanup` started (`apply.yml@main:240-245`); a failed `trigger-ansible` alone does not keep it. A fresh-PR resume leaves it there: the new PR's `cleanup` deletes only its own prefix (`:262`). For a stale plan, terraform `CLAUDE.md` ("What runs live") says to open a new PR and delete the old prefix (Ben OK); the new PR must change a file outside `*.md` and `docs/`, or its merge applies nothing. There is no tool to remove the prefix by hand (section 7).

By shape:
- The terraform shapes below are for the k3s call (operations `terraform-normal`, `-drain`, `-destroy`). With operation `terraform-storage-normal`, stage `acquired` does not show that k3s state did not move, because the k3s call of the same attempt ran first (`apply.yml@main:195-215`). For that lock see 3.10 (facts in 3.9).
- The ansible rows below (3.6, 3.7) and the "one ansible resume deploy" rule above are for a failed deploy run (`deploy.yml`). They do not cover a lock with operation `ansible-storage` or `ansible-storage-expiry`: the failed run there is a run of the `storage.yml` or `storage-expiry.yml` workflow, not a deploy (3.9, question 19).
- A terraform run whose k3s step applied and whose storage step then failed or was cancelled (3.5 "Not this shape"; if it kept a lock, the operation is `terraform-storage-normal`) is not one of the shapes below either: see 3.10. Outside destroy mode, the fresh PR of the rerun rule above does not send the lost dispatch when the new PR's k3s plan has no changes: `has_changes` is then false and `trigger-ansible` does not run (`maintenance_apply.py@main:46,159`; `apply.yml@main:224-226`). In destroy mode the script gets no `--saved-plan` and `changed` stays true (`apply.yml@main:199-202`; `maintenance_apply.py@main:38-39`).
- **terraform 3.2 (nothing applied):**
  - Ben chooses one of two ways.
  - Re-run the failed run, if the rule above allows it. It gets a new attempt and owner, and re-applies the same saved plan, which is still valid because state did not move.
  - Or open a fresh PR so a new plan is reviewed.
- **terraform 3.3 (drain, nothing applied):** after the uncordons, the same choice as 3.2. The new drain computes a correct list.
- **terraform 3.4 (partial apply):**
  - The k3s root has been bpg since terraform #267 to #269 (`proxmox_virtual_environment_vm`, `modules/vm/main.tf@main:9`). No telmate is left.
  - Do not re-run the failed run.
  - First: did a VM destroy fail? Then follow D50(i) instead of the plain PR below. The generation changes only after the VM's destroy (3.4), so the next plan shows that replace again (`modules/vm/main.tf@main:1-3`): read that plan and bring it to Ben before any merge. The old VM is still there, stopped or running. D50(i) (terraform `storage-safe-maintenance.md@main:48-65`): after 3.4 started the stopped VMs and every node was `Ready` before the release, open a PR that bumps `rebuild_nonce` (`terraform.tfvars@main:15`; it replaces all three VMs), then uncordon by hand after its deploy (with the recheck above). If another VM was already destroyed or recreated, terraform `storage-safe-maintenance.md@main:63-65` applies. A half-built replacement (destroy done, create failed) is that case too: bring it to Ben.
  - Open a new terraform PR. Its `validate-and-plan` plan, made against live state, shows what is left to replace. Ben reviews it and merges it (Ben OK).
  - If that plan replaces a k3s VM, its apply drains first (3.1) and needs the Kubernetes API. With the API down, `kubectl get nodes` fails before any Terraform mutation and the lock is kept (terraform `storage-safe-maintenance.md@main:105-106`). 3.4 says KUBE may be dead here. That case is not covered (question 28).
  - For a new control plane, the leftover worker work is designed to replan. The workers are destroyed before the master and created after it (`depends_on` in terraform `main.tf`), so an apply that stops in between leaves the workers out of the state, and the next plan creates them. No worker stores anything about the master any more: each VM's `terraform_data.generation` holds the template name and `rebuild_nonce` (terraform `modules/vm/main.tf`), and a generation change replaces the VM (`replace_triggered_by`). A plan that creates a master and keeps a worker is refused (3.1); the way out is a PR that bumps `rebuild_nonce`.
  - After its deploy, check that replaced nodes came back schedulable, and uncordon by hand (Ben OK, with the recheck above) each node from the 3.4 list that is still `SchedulingDisabled`.
- **terraform `recovering`, or `applying` with apply done:**
  - Nothing to re-apply.
  - Rebuild `drained_nodes` from the log: `[]` only if the run did not drain; the 3.3 method if it did. A `terraform-normal` run drained if its log has the D41 notice (3.1).
  - Send the 3.5 dispatch (Ben OK).
- **3.5:** the dispatch was the resume. Watch the deploy run.
- **ansible 3.6:** the one resume deploy from the rules above. With a fix commit, that is the fix's push run (it failed at Acquire), not the original.
- **ansible 3.7:** the whole-run rerun in 3.7.
- **Never use `workflow_dispatch` on `apply.yml` as a shortcut.** It plans and applies in one step, without review, and always dispatches (`apply.yml@main:44-47`, `maintenance_apply.py@main:38`, `:81-82`, terraform `README.md@main:122-123`). The adoption gate, the clone check and the D41 drain still apply to a dispatch (`maintenance_apply.py@main:84-129`; terraform `CLAUDE.md@main:45-48`). Use it only if Ben chooses it. Never after a failed replace (3.4 Never; D50(i) step 1, terraform `storage-safe-maintenance.md@main:54`).

### 5.3 Done when

- There is no `operation.json`.
- The resume run is green.
- `KUBE get nodes` shows every node `Ready`, with no unexpected `SchedulingDisabled`.
- ArgoCD is healthy.
- The staging directories (4.5) and any 2.4 leftovers are gone.
- Record what was done, in one or two lines, for the next incident.

## 6. Never

- `cat`, `tee`, copy or upload `operation.json`. An evidence bundle must leave it out or redact the nonce. Keep the runner workspace out too (2.4).
- Pass the nonce in argv, through `sudo env NONCE=...`, under `set -x` or `bash -x`, or in a row sent to pve.
- Release while the owner run, its container or `Runner.Worker` is still alive.
- Release because the lock is old, on a timer, or to unblock a merge.
- Release before reconciling (no cordons left unexplained, no VM left stopped unexplained).
- Remove `operation.json` by any means other than the helper's `release`. That includes a corrupt record: bring it to Ben.
- Resend a `hold` or `release` after `exit None`.
- Create a second `runner-instance` marker, or edit the existing one.
- Re-run a terraform run that failed at `applying` or `recovering`.
- Rerun drain or apply to rebuild `drained_nodes`.
- Use `workflow_dispatch` on `apply.yml` or a targeted apply to "finish" a failed apply.
- Stage `maintenance_lock_op.sh` and `maintenance_lock.py` from different commits, from a commit not on `origin/main`, or from a copy of this page.

## 7. Open questions and unverified items

1. **What exactly does kubectl print for an already-cordoned node?** The output does reach the Actions log (3.1). Settle: read a past drain-mode `apply.yml` log, or run `kubectl cordon` twice on a lab node. UNVERIFIED still: the terraform #264 merge run of 2026-12-09 replaced all three k3s VMs, so it ran a D41 drain. Its k3s step log may settle this if a node was already cordoned then. It was not read for this pass.
2. **Does "Re-run" of a `repository_dispatch` run keep `client_payload`?** No longer needed by 5.2 (a dispatched resume uses a fresh dispatch). Settle: GitHub docs.
3. **Does re-running only a failed `trigger-ansible` job reuse the `apply` job outputs, or rerun `apply`?** Settle: GitHub docs on re-running a single job with `needs`. Until then, use the `gh api` dispatch.
4. **Does a GitHub cancel reach `maintenance_apply.py` inside the container as SIGINT (giving `restart_vms`) or as SIGTERM or SIGKILL (no restart)?** Settled 2026-12-10: moot since terraform #267. `maintenance_apply.py` has no `restart_vms`, no `try` or `finally` around the destroy and apply (`:146-150`) and no signal handler. Whatever the signal, a cancel after acquire restarts no VM and keeps the lock at the stage it reached (`maintenance_apply.py@main:51-151`). Treat a cancel like 3.2 to 3.4, by stage.
5. **Does terraform save state when killed mid-apply?** Settle: the next PR's plan comment. Do not read state.
6. **Route checks on VM300:** does `ssh ben@10.9.9.10` work from the workstation, and does `sudo` there want a password (Ben types it)? Is QGA happy with an 11 KB argument? Does `qm guest exec --timeout` leave the guest process running? Settle: a harmless `qm guest exec 300 -- python3 -I -c '<11 KB comment>'` and a `sleep 60` with `--timeout 5`, read-only, Ben OK.
7. **Where is the runner's work directory on VM300?** Needed for 2.4. Settle: the "Checkout repository" log of any self-hosted run.
8. **Is a full `k3s.yml` rerun safe after a failure in each play?** Settle: read `roles/k3s_init`, `k3s_masters`, `k3s_node_retirement`, `k3s_workers` and `bootstrap_cluster` for non-idempotent steps. Retirement is live (2.3), so it is in scope.
9. **Does telmate replan an unfinished replace other than master-then-workers after a failed apply?** Settled 2026-12-10 by design under bpg (terraform #267 and #268); no telmate is left. A replace whose VM destroy failed shows up again in the next plan: each VM's `terraform_data.generation` changes only after its destroy has completed (terraform apply run 48439924637, 2026-12-10). The recovery the design names is still a `rebuild_nonce` bump (`modules/vm/main.tf@main:1-3`; D50(i), 5.2); read the next plan and bring it to Ben before any merge. A new control plane with workers still to come replans because the workers are destroyed first and created last (`depends_on` in terraform `main.tf`): the next plan creates the missing workers, and a plan that creates a master and keeps a worker is refused (terraform `scripts/k3s_replace_guard.py`; 3.1). Neither case has been seen in production yet.
10. **Can a new attempt of a deploy run read the `kubeconfig-handoff` artifact an earlier attempt uploaded?** Matters only for 3.7 with `--failed`; 3.7 uses a whole-run rerun until then. Settle: GitHub docs.
11. **How long does GitHub take to mark a run `completed` after its runner died?** Until then, 2.3's boot-time rule is the way past a reboot.
12. **Should `i915-sriov-upgrade.yml` (and other self-hosted writers) take the maintenance lock?** Settled 2026-12-18 (Ben) for the upgrade: it takes the lock as `ansible-i915-upgrade` before its play and keeps it across the host reboot; post-reboot acceptance releases it (3.8). The other self-hosted jobs of the 2.2 list still take none. Not seen live yet: the first real run is the next host driver bump.
13. **With what tool should a stale `pr-<N>/` plan be removed from the bucket after a fresh-PR resume?** terraform `CLAUDE.md@main:25-27` says to delete it by hand. A rerun of that old run would read it. Ben decides.
14. **Can pve's `meta: ctime=` in `qm config` date a VM's creation**, as a KUBE-free way to tell old from new? Not proven from code.
15. **Who held the lock on 09-29 and 09-30?** Deploys 36618663331 and 36767121240 failed at Acquire (per research, not re-checked). Not needed for this runbook, but it shows a hand-held lock blocked CI with no record of who held it. Settle: Codex-era notes, if any.
16. **Should a hand release leave a receipt in `operations/`?** The role creates that directory as "durable operation evidence" (role `tasks/main.yml:62-68`), and the helper never writes there. Ben decides.
17. **Does `execution.guard` exist on VM300, and with what owner and mode?** The retired executor took execution exclusion and was installed on VM300 (`maintenance-executor.md:10-11,30-31`), so it probably exists at 0660. Settle: the 2.3 `stat` row.
18. **What are the reconcile and the resume for a lock with operation `terraform-storage-normal`, and for the shape "the k3s step applied, the storage step failed, no dispatch was sent"?** Settled 2026-12-18: 3.10. It reads the state of the storage VM and assumes nothing, so the part below stays open as a fact, not as a blocker. 3.9 has the facts. What a failed or partial storage apply leaves of the storage VM is not proven from code. Settle that part: a lab apply of the storage root, or the plan comment of the next terraform PR after a real failure. 3.9 names the apps texts found that bear on a failed storage apply, in `storage-vm-rebuild.md` and `storage-vm-growth.md`. The search may have missed others. Whether those texts are the reconcile for this runbook is part of the question. Ben decides.
19. **Should this runbook get reconcile sections for `ansible-storage` and `ansible-storage-expiry`, or do the apps storage runbooks stay the place?** apps `storage-vm-crashed-create.md@main:24-25` and `storage-vm-expiry.md@main:18-19` still say this doc has no section for the storage workflows and point to 3.6; they do not know 3.9. Ben decides. Until then the apps storage runbooks stay the place for what comes before such a release, and this runbook gives only the facts of 3.9 and the release of section 4 (no reconcile section was added on 2026-12-22, so that this choice stays Ben's).
20. **Should the pve dispatch timers and the GitHub schedules of the `storage.yml` and `storage-expiry.yml` workflows be held during a reconcile, and how?** Settled 2026-12-18: nothing is paused, the lock record is the hold (section 3 rules). The section 3 hold does not stop them. It does not stop the daily schedule of terraform `drift.yml` either. For the planned host reboot Ben accepted that a cron run can start in the last minutes before it, and no cron or timer is paused there (apps `docs/runbooks/pve-planned-reboot.md@main:116-117`, 2026-11-25).
21. **How does `gh run list` show an `apply.yml` run that waits in the `terraform-apply` group?** The 2.2 loop lists only `in_progress` and `queued`. The same is not known for the other concurrency groups (ansible `deploy.yml@main:67-69`, `storage.yml@main:57-60`, `storage-expiry.yml@main:21-24`; apps `refresh.yaml@main:8-10`). Settle: GitHub docs on concurrency groups, or `gh run list -R Starktastic-Homelab/terraform -w apply.yml` while one run waits behind another. Until then, 5.2 counts every run whose `status` is not `completed`.
22. **Which attempt does `gh run view <id> --log` show without `--attempt`?** Settled on 2026-12-06 with gh 2.100.0: only the latest one. terraform run 47594155082 has two attempts. Its log without `--attempt` was identical to the log of `--attempt 2` (187 lines; `--attempt 1` has 202). So 5.2 passes `--attempt` for every attempt.
23. **Does GitHub keep the whole log of a job whose runner died?** If it does not, an attempt that applied can lack the `terraform apply` output that 5.2 uses as the marker. Settle: GitHub docs, or the log of a past job that a host reboot killed (3.8). Until then, 5.2 treats an attempt whose log is missing or cut short as one that applied.
24. **Does `gh run list` show every `apply.yml` run, and how can the number of attempts of a run be seen?** Settled on 2026-12-06 with gh 2.100.0. The list fetches 20 runs unless `-L <count>` is given (`gh run list --help`; seen: 20 runs without it, 40 with `-L 40`). `attempt` is a JSON field of `gh run list` and `gh run view`. In the list, and in the view without `--attempt`, it holds the number of the run's latest attempt (seen: 2 for terraform run 47594155082, which has two attempts). With `gh run view --attempt <n>` it holds n. On that run the list's `createdAt` and the `startedAt` of attempt 1 were both 2026-12-06T01:39:00Z, and the `startedAt` of attempt 2 was 01:40:13Z. The 5.2 check is still only as complete as the list: `-L` must reach back past the window.
25. **Does `queue: max` make every `apply.yml` run wait its turn, so that a newer run does not cancel a waiting one?** The workflow's comment and terraform `CLAUDE.md` say so (`apply.yml@main:21-22`; `CLAUDE.md@main:31-32`). GitHub's docs say so too: its concurrency docs, its workflow syntax page and its changelog entry of 2026-05-07 were read on 2026-12-06 for terraform #261. It has not been seen on this repo. Settle: `gh run list -R Starktastic-Homelab/terraform -w apply.yml` at a time when two runs wait, or when a newer run arrives while one waits and the older one is not cancelled. Until then, 5.2 allows one rerun at a time and counts every run that is not `completed`.
26. **Does Renovate merge apps PRs with nobody acting?** Settled on 2026-12-09: yes. `gh pr list --json mergedBy` shows `app/renovate` as the merger of 79 apps PRs from 2026-10-10 to 12-09 (42 of them since 11-04), and `autoMergeRequest` is null on them: Renovate merges by API, not through GitHub auto-merge. Moot since 2026-12-19: Ben turned auto-merge off in all five repos, so Renovate merges nothing (the apps `automergeSchedule` windows and the freeze PR are gone).
27. **Does a job on the runner have a `Runner.Worker` process for as long as it runs?** The 2.3 line "`pgrep` exit 1: no job is running" and the section 3 rule about storage, drift and refresh runs rest on it. The code shows only that the release script looks for that process name (`maintenance_lock_op.sh@main:11,41-44`); its comment says a step can outlive it (`:49`). Settle: the 2.3 `pgrep` row while a job is on the runner (read-only), or the GitHub runner docs.
28. **How is a 3.4 partial apply resumed when the Kubernetes API does not answer?** Since terraform #263 the fresh PR of 5.2 drains first when its plan replaces a k3s VM (3.1), and a drain needs the API. With the API down that call fails before any Terraform mutation, and the lock is kept (terraform `storage-safe-maintenance.md@main:105-106`). Destroy mode never switches to drain (3.1). Settle: Ben decides how to resume in that case.
29. **What comes after a stale-plan refusal?** Settled by terraform's plan-integrity change: a fresh PR. The refusal now comes before the lock, from the step `Refuse a stale saved plan` (3.1): the run changed nothing and took no lock, and its message no longer says "re-run the PR plan". terraform `CLAUDE.md` ("What runs live") gives the way on. A plan that could not be compared (an S3 or init error): re-run the failed job. A stale plan: open a new PR and delete the old prefix by hand (Ben OK); the new PR must change a file outside `*.md` and `docs/`, or its merge applies nothing. 5.2 ("Rules for every resume") says the same.

## Review notes

Findings not taken, or taken in part:
- **Correctness I1, the reason the 11-06 precedent worked** ("its fix was outside the ansible tree"): taken in part. Both attempts ran `1a21268`, so any fix between them was outside the repo; but the named helm-diff fix #304 (`902db94`, 08:53Z) is an ansible commit that landed after attempt 2 passed (01:48Z). Whether a by-hand change came between the attempts was not checked. The mechanism (a rerun keeps the old SHA) is taken.
- **Safety I2, a person-owned lock around late uncordons:** not taken. It needed nonce handling at a terminal. The recheck before each uncordon (5.2) is used instead. Since 2026-12-18 `lock.sh` needs none, and the section 3 rules take a person's lock for a reconcile that runs with the lock free; the recheck stays.
- **Safety I3, a `held-by-me` marker alone:** in a shared `/root/lock-release` it cannot tell two QGA operators apart. Taken together with the staging directory that refuses to exist twice (4.1); that holds within one route only.
- **Correctness M5, `gh run rerun --failed` for a failure after Release:** if only `handoff` failed, `--failed` reruns `handoff` alone, not `provision`. 3.7 uses a whole-run rerun instead.
- **Correctness M8, "remove `pr-<N>/` from the bucket (Ben OK)" as a step:** no repo tool does this by hand. Recorded in 5.2 and question 13 instead.
- **Operability C1, "Section 4 cannot be run":** taken as a second route. Route B (Ben's own shell) stays, since this runbook is for Ben.
- **Operability M1, group membership settled from code:** the qualification proves it for 09-21 only. It is moot now: the script runs as root on both routes.
