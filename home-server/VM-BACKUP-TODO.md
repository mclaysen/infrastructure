# VM backup and storage TODO

Backups of the home server's VMs are paused. This lists what must be resolved
before they are re-enabled, and the follow-up checks from the incidents that
led to it.

## What happened

- The old nightly cron job (a shell script, since replaced by
  [vm_backup.py](files/vm_backup.py), which
  [setup_vm_backup.yml](tasks/setup_vm_backup.yml) deploys) ran
  `virsh backup-begin` for all three VMs at 00:30. It writes straight to the NAS over a hard NFS mount
  (`/mnt/truenas_shares/vm`) and takes one to three hours.
- When the NAS stalls, the backup fails and the guest's disk writes fail with
  it. On Nov 9 this stopped Home Assistant's recorder (`unable to open database
  file`, `disk I/O error`) until the VM was restarted, and history from Nov 9
  to the restart was lost.
- container-manager logged XFS and disk I/O errors in the same way on Nov 27 and
  Nov 29. Backups failed on Nov 9, 11, 12, 14, 16, 20, 21, 26, 27 and 29, mostly
  for container-manager.
- The cron job was disabled on Nov 29 (host crontab entry commented out and
  `disabled: true` in the task). The containers, databases and Immich integrity
  check looked healthy afterwards, but the filesystem has not been checked
  offline.

## Do first

- [x] **Check the container-manager filesystem.** With the VM stopped and
  booted from rescue media, run `xfs_repair -n` on `vda4` (read-only), then
  repair if it reports problems. Do this in a planned downtime.
  **Done Dec 3: `xfs_repair -n` on `vda4` was clean (exit code 0), no repair needed.**
- [ ] **Look at the NAS.** The host logged NFS stalls (hung tasks) at about
  00:48 on Nov 7 and 00:44 on Nov 9. Check TrueNAS for pool scrubs, snapshot or
  replication tasks, cloud sync jobs, and disk or network errors around 00:30 to
  01:30. `192.168.86.200` also uploaded about 118 GB in an hour to a cloud
  provider on Nov 29; confirm that job is expected and when it runs.
- [ ] **Keep the cron job disabled** until the new backup is tested. Do not
  merge a change that re-enables it.

## Rework the backup

Goal: a NAS stall or slow write must never reach the guest's disk.

- [x] **Install [`virtnbdbackup`](https://github.com/abbbi/virtnbdbackup) from
  EPEL** with Ansible (`epel-release`, then the `virtnbdbackup` package). EPEL 10
  has 2.47; newer versions (2.55 so far) sit in `epel-testing` until promoted. The
  wrapper script calls its CLI (`virtnbdbackup`, `virtnbdrestore`).
  **Done Dec 4: installed with `--tags vm_backup`; the `qcow2` disks are all
  `compat: 1.1`, and a full plus incremental backup of `proxy-prod` worked on
  2.47 (and earlier on the upstream 2.55 RPM).**
  - The package declares its dependencies (`python3-libvirt`, `python3-libnbd`,
    `python3-lxml`, `python3-tqdm`, `python3-lz4`, `python3-paramiko`,
    `python3-colorlog`, `qemu-img`, `nbdkit` packages and others). Several of
    these (colorlog, lz4, paramiko, tqdm) come from EPEL, so the repo is required.
  - Updates arrive with normal `dnf` updates, so re-run the `proxy-prod` test
    after a `virtnbdbackup` upgrade before trusting it.  - Confirm it works on AlmaLinux 10 (libvirt 12.5.0, QEMU 10.1.0). Fallback is a
    venv with `--system-site-packages` and `pip install` from the release
    tarball (never `pip install nbd`, which is a different project), then
    `virsh backup-begin` in pull mode with an NBD export.
  - Incremental backups need qcow2 **v3** disks. The domain templates use
    qcow2, but check `qemu-img info` on each disk (`compat: 1.1`) and convert
    with `qemu-img convert -O qcow2 -o compat=1.1` if any is v2.
- [x] **Use pull mode with checkpoints.** A full backup once a week plus nightly
  incrementals (`-l full` into a new weekly directory, `-l inc` into the same
  one). There is no `--quiesce` flag: `virtnbdbackup` freezes through the guest
  agent automatically (`-F` limits the mount points), and a failed freeze is only
  a warning.
  The container-manager disk is about 463 GB, so only the full backup is large;
  incrementals are small. Check how a new full chain interacts with the existing
  libvirt checkpoints.
- [x] **Keep guest writes off the NAS.** Backup data goes straight to the NAS, but
  pull mode sends the guest's writes made during the backup to the local
  `--scratchdir`. A stalled NFS mount can then only stall the backup reader, not
  the VM. Staging the data locally and copying afterwards is not needed (and the
  container-manager disk would not fit). The wrapper checks free space before
  starting and aborts if scratch fills.
- [x] **Run one VM at a time** instead of all three at 00:30. **Done: the wrapper
  backs up each VM in turn under a lock file.**
- [x] **Pre-flight check of the NAS** before each run (mounted, responds within a
  short timeout, enough free space). Skip the run and alert if it fails, rather
  than hanging. **Done in the wrapper (unit-tested). The failure case has not been
  tried against the real NAS.**
- [x] **Timeouts and failure handling.** Exit non-zero on any failure, abort the
  backup job cleanly, and do not leave a running backup job after an error.
  **Done in the wrapper (unit-tested). Not yet tried on a real VM.**
- [x] **Retention by chain.** Keep a full backup with its incrementals together,
  and delete a whole chain only after the next full backup is verified. **Done:
  `vm_backup_keep_chains: 2`; a chain is pruned only after the new full verifies.**
- [x] **Move the work out of the shell template** into a tested Python script,
  deployed by [setup_vm_backup.yml](tasks/setup_vm_backup.yml).
  It writes metrics for each run (see Monitoring and alerting).
  **Done: [vm_backup.py](files/vm_backup.py) with unit tests
  (`python3 -m unittest discover -s home-server/tests`), configured from
  [vm_backup.json.j2](templates/vm_backup.json.j2). Run only this part with
  `--tags vm_backup`.**
- [ ] **Alert on failure** (not only logs), and on a backup that has not
  succeeded within the expected window. See Monitoring and alerting.

### container-manager specifics

It is the largest VM (450 GB virtual disk at
`/var/lib/libvirt/images-bulk/container-manager.qcow2`, PCI passthrough device
attached) and the one that failed most often.

- [ ] **Guest agent rollout.** The three domain templates now have the
  `org.qemu.guest_agent.0` virtio channel; `container-manager.yml` and
  `proxy-playbook.yml` install `qemu-guest-agent`, and the container-manager and
  proxy cloud-init seeds include it for rebuilds. Home Assistant OS should ship
  the agent, so it only needs the channel. A running VM only picks up the channel
  after a full `virsh shutdown` and start; a reboot from inside the guest keeps
  the same QEMU process and does not. Each VM's tagged play in the home-server
  playbook rewrites the seed ISO (attached as a CD-ROM), redefines the VM and
  starts it if it is stopped, so shut the VM down first and let the playbook
  start it. Cloud-init does not rerun on existing VMs (the `instance-id` is
  unchanged). Never leave a guest frozen; the wrapper must always thaw on
  failure. Run the commands as follows. On the Mac, from the repo root:

  `ansible-playbook home-server-playbook.yml --limit home_server --tags <tag> --vault-password-file ./.vault_pass`

  with `<tag>` `reverse_proxy_vm`, `container_manager_vm` or `home_assistant_vm`.
  On the home server (`ssh -i ~/.ssh/home-server ansible@192.168.86.198`), use
  `sudo virsh ...`. VM names: `proxy-prod`, `container-manager-prod`,
  `home-assistant-prod`. Do the VMs in this order, finishing and validating each
  before the next:

  1. [x] **proxy-prod**
     - [x] Install the agent in the guest:
       `ansible-playbook proxy-playbook.yml --vault-password-file ./.vault_pass`.
     - [x] `sudo virsh shutdown proxy-prod`, then wait until
       `sudo virsh domstate proxy-prod` says `shut off`.
     - [x] Run the home-server playbook with `--tags reverse_proxy_vm`.
     - [x] `sudo virsh dumpxml proxy-prod | grep -A3 channel` shows the channel.
     - [x] `systemctl status qemu-guest-agent` is active in the guest.
     - [x] `sudo virsh qemu-agent-command proxy-prod '{"execute":"guest-ping"}'`
       works.
     - [x] `sudo virsh domfsfreeze proxy-prod` then `sudo virsh domfsthaw
       proxy-prod` work.
  2. [x] **container-manager**: schedule downtime. The restart stops every stack
     on it (monitoring, Proton Mail Bridge, Immich, Ghost and others).
     - [x] Install and enable the agent in the guest:
       `ansible-playbook container-manager.yml --tags packages --vault-password-file ./.vault_pass`.
     - [x] `sudo virsh shutdown container-manager-prod` and allow plenty of time.
       Only consider `virsh destroy` as a last resort, because a forced stop
       risks more XFS damage.
     - [x] With the VM shut off, run the `xfs_repair -n` check from "Do first"
       (from rescue media, or read-only through `qemu-nbd`). The playbook starts
       the VM, so do this before the next step.
     - [x] Run the home-server playbook with `--tags container_manager_vm`, then
       confirm the stacks come back.
     - [x] `sudo virsh dumpxml container-manager-prod | grep -A3 channel` shows
       the channel.
     - [x] `systemctl status qemu-guest-agent` is active in the guest.
     - [x] `sudo virsh qemu-agent-command container-manager-prod
       '{"execute":"guest-ping"}'` works.
     - [x] `sudo virsh domfsfreeze container-manager-prod` then `sudo virsh
       domfsthaw container-manager-prod` work, and the containers recover.
  3. [x] **Home Assistant** (backup tested Dec 7; the shutdown retry is still open)
     - [x] Take a Home Assistant backup first (done Dec 3, stored in 3 locations).
     - [x] `sudo virsh shutdown home-assistant-prod` and wait much longer than you
       think necessary (the Nov 29 graceful shutdown hung). Only force it as a
       last resort, because it risks the recorder database.
     - [x] Run the home-server playbook with `--tags home_assistant_vm`.
     - [x] `sudo virsh dumpxml home-assistant-prod | grep -A3 channel` shows the
       channel.
     - [x] `guest-ping` works. If it does not, the agent is missing or disabled in
       HAOS; fix that rather than the template.
     - [x] `sudo virsh domfsfreeze home-assistant-prod` then `sudo virsh
       domfsthaw home-assistant-prod` work, and the recorder keeps writing.
       HAOS runs an fsfreeze hook that asks Home Assistant Core to pause first.
       It refuses with `system is not running - startup` until Core has finished
       booting (seen Dec 4, right after the VM started), so wait until the UI
       loads before retrying. The backup wrapper must treat a failed freeze
       explicitly and never leave the guest frozen.
     - [x] Retry `sudo virsh shutdown home-assistant-prod` once the agent works to
       see whether it now completes (the "QEMU guest handling" item). Dec 7: shut
       off in about 50 s. After `virsh start` the UI answered in about 1.5 min,
       the agent immediately, and the freeze hook was accepted about 2.5 min
       after start.
- [x] **Scratch directory** on local storage with enough free space for all the
  data the guest changes during a backup (`--scratchdir`, default `/var/tmp`).
  Check free space on `images-bulk` and on root; the plan's 98 GB figure is for
  root. Size it from the guest's write rate times the full backup duration.
  **Done: `vm_backup_scratch_dir` and per-VM limits are in
  [vars.yml](../group_vars/home_server/vars.yml); the container-manager limit
  (40 GiB) still needs tuning after its first full backup.**
- [x] **Weekly directory per chain** on the NAS, for example
  `container-manager/<ISO year>-W<week>`, with `-l auto`: the first run in an
  empty directory is the full, later runs are incrementals. The full goes
  straight to the NAS, because the disk is too big to stage locally. **Done: the
  wrapper names chains `<vm>/<ISO year>-W<week>` and picks full or incremental.**
- [x] **Watchdog in the wrapper.** While `virtnbdbackup` runs, watch scratch
  usage, output growth and a hard timeout. On a limit, run
  `virsh domjobabort container-manager`, stop the process, remove the scratch
  files, and report failure. A process stuck on a hung NFS write may stay
  unkillable until the NAS returns; aborting the job frees the guest. **Done
  (unit-tested with fakes); `domjobabort` on a real pull job is still unverified.**
- [ ] **Test scratch exhaustion** on `proxy-prod` with a tiny scratch directory
  while writing in the guest, and confirm the guest keeps writing. Upstream does
  not document what happens when scratch fills, so do not assume it.
- [x] **Verify each chain** with `virtnbdrestore -i <dir> -o verify` (checksums)
  and `-o dump` (metadata) before deleting the previous chain. **Done: each new
  full is verified with `-o verify` before the old chain can be pruned.**
- [x] **NAS space for two chains** (current and previous), each a full plus
  incrementals. `--compress` (lz4) reduces this at some CPU cost. **The wrapper
  checks free space on each run, and the NAS has about 25 TB free.**

## Monitoring and alerting

Metrics go to Prometheus and alerts go through Alertmanager, all deployed by
Ansible. Alertmanager sends every alert and resolved notice by email, through the
existing Proton Mail Bridge container, and to Discord. Discord keeps working when
the Bridge needs a re-login or is down. A self-hosted Healthchecks on the VPS
watches a Watchdog heartbeat and notifies Discord if it stops. Grafana shows a
summary dashboard.

Independent of the backup rework, so it can ship first:

- [x] **Add Alertmanager** to the monitoring stack
  ([monitoring.yml.j2](../container-manager/stacks/monitoring.yml.j2)) on
  `monitoring-network` and the external `protonmail-network`, with a data volume
  for silences. Start it after the `protonmail_bridge` stack.
- [x] **Alertmanager config template.** SMTP via `{{ email_domain }}:{{ email_port }}`
  (`protonmail-bridge:25`), no TLS, authenticating as `email_user`. Put the
  password in a separate secret file (`root:root`, `0600`) and use
  `smtp_auth_password_file`. Group by `alertname` and `vm`, send resolved
  notifications, repeat every 12h or so.
- [x] **Discord receiver.** Add a `discord_configs` receiver next to the email one
  and send all alerts and resolved notices to both (`continue: true`). Keep the
  webhook URL in a secret file (`root:root`, `0600`) and use the file option
  supported by the pinned Alertmanager version. Use one Discord server with
  `#alerts` and `#heartbeat` channels.
- [x] **Prometheus config.** Add `alerting`, `rule_files`, and scrape jobs for
  Alertmanager and the hypervisor. Validate with `promtool check config` and
  `promtool check rules` (and `amtool check-config`) in Ansible.
- [x] **Add Alertmanager as a Grafana datasource** so active alerts and silences
  show next to the dashboards. **Done Dec 5 in
  [grafana.yml](../container-manager/playbooks/grafana.yml).**
- [x] **Send a test alert** (`amtool alert add`) and confirm the email arrives.
  **Done Dec 5: a test alert posted to the API reached Discord and email.**
- [ ] **Self-host Healthchecks on the VPS.** One `healthchecks/healthchecks`
  container with SQLite on a persistent volume, in a new
  `docker-compose-healthchecks.yml` in `vps-tunnel` deployed by
  [pangolin.yml](../vps-tunnel/tasks/pangolin.yml) like Dozzle and Loki. Pin the
  image version in `group_vars/tunnel_hosts/vars.yml`.
  - Config: `SITE_ROOT`, `ALLOWED_HOSTS`, `SECRET_KEY`, `DB=sqlite`,
    `REGISTRATION_OPEN=False`, `DEBUG=False`. Keep `SECRET_KEY` and the Discord
    webhook URL in vault-backed secret files (`root:root`, `0600`).
  - Create the admin account once with `manage.py createsuperuser` (no email
    needed).
  - Notify Discord with a Webhook integration posting to the `#heartbeat`
    webhook (for example `{"content": "$NAME is $STATUS"}`) on both down and up,
    instead of the Discord OAuth integration. Confirm the body template and the
    Discord webhook format. The VPS has no email path, so Discord is its only
    notification channel.
  - Create one check for the home heartbeat (about 5 min period, 10 min grace).
    Keep its ping URL (`/ping/<uuid>`) in the vault.
  - Publish it through Pangolin and Traefik with TLS. Restrict the public route
    to `/ping/` and keep the dashboard private; the UUID is the secret. Check how
    the VPS Traefik dynamic config publishes services first.
  - Nothing watches the VPS itself. Consider an external check on it later.
- [ ] **Watchdog heartbeat.** An always-firing `Watchdog` alert routed to a
  `webhook_configs` receiver that pings the Healthchecks URL, so you hear about
  Prometheus, Alertmanager, the Bridge or the container-manager VM being down.
  Test by stopping Alertmanager and confirming the `#heartbeat` notice.
- [x] **Alert on the Proton Mail Bridge** container not running, using the
  cAdvisor metrics already scraped. **Done Dec 5
  ([containers.yml](../container-manager/files/prometheus_rules/containers.yml)),
  with a `CAdvisorDown` companion. It only detects the container being gone, not
  a Bridge that is running but logged out. Live test Dec 7: stopping the Bridge
  fired the alert after about 8 minutes (cAdvisor keeps a stopped container for
  about 5 minutes, then `for: 3m`), and Discord got the firing and resolved
  notices. The first email test needed `smtp_require_tls: true` to stop
  intermittent `plainAuth: unencrypted connection` failures.**

Needs the hypervisor to expose metrics:

- [x] **Install node_exporter on the home-server host** (role
  `geerlingguy.node_exporter`, version already in `group_vars/home_server/vars.yml`)
  with `--collector.textfile.directory`, and add a `hypervisor` scrape job. This
  also provides the filesystem metrics for scratch and NAS space, and the NIC and
  bridge metrics in the main README TODO.
  **Done Dec 5: [setup_node_exporter.yml](tasks/setup_node_exporter.yml)
  (`--tags monitoring`) installs it, and a firewalld rich rule allows only the
  container-manager VM on 9100. The `hypervisor` job is in
  [prometheus_config.yml.j2](../container-manager/stacks/prometheus_config.yml.j2)
  and `vm_backup_*` series are in Prometheus.**
- [x] **Backup metrics.** The script writes `vm_backup_*` metrics atomically
  (temp file, then `mv`): last run and last success timestamps, status, duration,
  bytes, full or incremental, guest agent state and failure reason per VM, plus
  target and scratch pre-flight state and free space.
- [x] **More backup metrics:** `vm_backup_last_full_success_timestamp_seconds`,
  `vm_backup_running`, `vm_backup_run_started_timestamp_seconds` and
  `vm_backup_run_timeout_seconds` per VM. **Done Dec 5; checked with a forced full
  of `proxy-prod`.**
- [x] **Alert rules** ([vm_backup.yml](../container-manager/files/prometheus_rules/vm_backup.yml)
  deployed Dec 5): backup failed, no success in 30h, no full in 8 days, run past
  its time limit, guest agent down, target unavailable, NAS and scratch space low,
  hypervisor down and textfile error.
- [x] **"VM Backups" dashboard** ([vm_backups.json](../container-manager/grafana_dashboards/vm_backups.json)
  deployed Dec 5): status, time since last success, chain age, running state,
  duration, size, space and active alerts.

## Verify before re-enabling

- [ ] Test on `proxy-prod` first, then Home Assistant, then container-manager.
  - [x] `proxy-prod` to a local directory (Dec 4): full backup 6.3 min, 12.9 GB,
    freeze about 1 s, verified; incremental 23 MB; no SELinux denials; restore
    of the chain mounted read-only and read fine. `e2fsck -n` shows only
    orphaned inodes, which is normal for a live filesystem.
  - [x] `proxy-prod` to the NAS (Dec 4, 2.47): full 12.9 GB in 2.7 min plus 1.9 min
    verify, incremental 20 MB in 3 s, freeze under 1 s, no new NFS messages,
    guest still running. Chain is in
    `/mnt/truenas_shares/vm/virtnbdbackup/proxy-prod/2026-W49`.
  - [ ] Failure paths on `proxy-prod`: tiny scratch limit and short max runtime.
  - [x] Home Assistant to the NAS (Dec 7, wrapper with `--force-full`): full of
    the 80 GB disk in 13 min, verify 12 min (25 min total, 58 GB on the NAS),
    freeze and thaw succeeded for all 3 filesystems within 1 s, scratch peaked
    near 65 MB, the UI kept answering HTTP 200 in about 30 ms, no SELinux
    denials. Incremental 6 s, 135 MB. Enabled in `vm_backup_vms`. Chain is in
    `/mnt/truenas_shares/vm/virtnbdbackup/home-assistant-prod/2026-W50`.
  - [ ] container-manager.
- [ ] **Restore test** for each VM from a full backup plus incrementals, onto a
  separate VM or disk, and confirm it boots and the data is intact.
- [ ] Simulate a NAS stall (for example by making the mount unavailable) and
  confirm the guest is unaffected.
- [ ] Time a full backup of container-manager and an incremental, and confirm
  the run fits the maintenance window.
- [ ] Re-enable the cron job by removing `disabled: true`, and watch the first
  runs.

## Related follow-up

- [ ] **Home Assistant alert** when the recorder is not writing, so an outage like
  Nov 9 is noticed in minutes rather than days.
- [ ] **Confirm Home Assistant's own backups** keep succeeding and are stored in
  all three locations. This has worked since the VM was restarted.
- [x] **QEMU guest handling.** A graceful shutdown of the Home Assistant VM did
  not complete on Nov 29. With the guest agent installed it now shuts down in
  about 50 s (retested Dec 7).
- [ ] **Firewall** for the container-manager host is tracked in the
  [main README](../README.md).
