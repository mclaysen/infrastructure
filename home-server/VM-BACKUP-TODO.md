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
- [x] **Look at the NAS.** The host logged NFS stalls (hung tasks) at about
  00:48 on Nov 7 and 00:44 on Nov 9. Check TrueNAS for pool scrubs, snapshot or
  replication tasks, cloud sync jobs, and disk or network errors around 00:30 to
  01:30. `192.168.86.200` also uploaded about 118 GB in an hour to a cloud
  provider on Nov 29; confirm that job is expected and when it runs.
  **Found Dec 7 in Loki (all times local): the cause is a NIC transmit hang on
  TrueNAS, not the pool.** The kernel logged `r8169 enp5s0: NETDEV WATCHDOG:
  transmit queue 0 timed out` at 00:44 and 00:54 on Nov 7 and 00:52 on Nov 9.
  Every NFS client (`.78`, `.202`, `.198`) then detached and reattached, and
  TrueNAS's own logs and its 10-minute cron job paused for about 8 to 10
  minutes. The same message appears on 20 occasions from Nov 1 to Nov 29,
  including every failed backup night, and never after Nov 29. The Dec 4 to 7
  test backups did not trigger it. TrueNAS's own `dmesg` (checked Dec 8)
  confirms the same watchdog times and shows nothing after Nov 29. It also
  shows link flaps on Nov 17 (down at 03:04, then up and down three times
  between 03:07:08 and 03:07:29, with flow control rx/tx on the first link-up
  and off afterwards), which Loki missed because the NIC was down and could not
  forward syslog; check the cable and the switch port too. TrueNAS cron job 1 (a PhotoPrism `rsync` between two
  directories on the same pool) runs every 10 minutes all day, so it is not the
  trigger. The NIC is a Realtek RTL8168h (rev 15) on the in-kernel `r8169`
  driver; TSO is already off and GSO is forced off. Still to do on TrueNAS: try
  turning off flow control, EEE, ASPM (`pcie_aspm=off`) and the remaining tx
  offloads. **Decision Dec 8: buy an Intel I210 single-port gigabit adapter**
  (in-kernel `igb` driver) and move TrueNAS's `192.168.86.200` address to it.
  - [x] (bought and installed by Dec 14) Buy a genuine Intel I210-T1 (counterfeits exist; use a reputable
    seller) with the right bracket for the case, and check for a free PCIe slot.
  - [x] (Dec 14: in use for network access; NFS from the hypervisor and SNMP recovered after a brief stall at 18:04) Install it, confirm it shows as a new interface, and move the static IP
    and NFS/SMB/SNMP services to it in the TrueNAS UI (use the network "test
    changes" rollback). Keep the IP the same so NFS clients, Prometheus and the
    SNMP targets need no changes.
  - [ ] Remove the Realtek interface from the config and unplug it, then watch
    `dmesg` and Loki for `r8169` and link messages for a week or more. (The
    backup cron job was re-enabled Dec 19, before this week of watching.)
  - [x] **The Nov 29 upload is explained (Dec 20).** The TrueNAS Cloud Sync
    task "ApplicationBackup" pushes `/mnt/philbert/application_backup` (which
    includes `vm/`) to Backblaze B2 in Sync mode every day at 00:00 (the other
    tasks are two hourly OneDrive tasks and daily "Home", "Media" and "NVR").
    The old job rewrote whole VM images each night, so the 00:00 sync
    re-uploaded about 118 GB. Loki shows the cron triggers (`cloudsync.sync` for
    six tasks).
  - [x] Adjust for the new backups (Dec 20). The new chains are append-only, so
    only new files upload: about 2 GB a day, and about 433 GiB after the Monday
    full (roughly 4 hours at the observed 118 GB per hour).
    - [x] Moved the "ApplicationBackup" sync to 06:00, after the backup window
      (the full ends about 04:35).
    - [x] B2 bucket lifecycle is "Keep only the last version", so pruned chains
      are removed instead of hidden. The rule runs daily, so it is not
      immediate. The bucket held about 34 TB (650,079 files) on Dec 20, of
      which 30.3 TB was the `vm` folder.
    - [ ] Recheck the B2 `vm` folder size on Dec 22. On Dec 20 it showed 30.3 TB
      (`archive` 14.1 TB, `current` 12.6 TB), but the NAS copy is only 2.9 TB, so
      most of it is hidden old versions that the new lifecycle rule should purge
      within a day or two. Do not delete the B2 folder. A forced re-upload
      would be 2.9 TB for no gain.
    - [ ] Once the size settles, decide whether to delete `vm/archive/` (2.3 TB)
      and `vm/current/` (66 GB) on the NAS. They are leftovers from the old
      nightly job. Delete on the NAS, not in B2, because Sync mirrors the
      deletion. Then remove the "Create VM backup current and archive
      directories" task in `home-server/tasks/mount_vm_share.yml`. Keep
      `vm/virtnbdbackup/`, the only restorable VM backups.
    - [ ] Watch the first Monday-full upload (Dec 21: the full ends about 04:35,
      the sync starts 06:00) and confirm the sync finishes and the bucket size
      stays flat after pruning.
- [x] **Keep the cron job disabled** until the new backup is tested. All three
  VMs were tested and the job was re-enabled on Dec 19.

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
- [x] **Alert on failure** (not only logs), and on a backup that has not
  succeeded within the expected window. **Done: Alertmanager rules route to
  email and Discord, and the Watchdog heartbeat goes to Healthchecks.** See
  Monitoring and alerting.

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
  (unit-tested with fakes); `domjobabort` on a real pull job was verified on
  Dec 19 (see the failure-path tests below).**
- [x] **Test scratch exhaustion** on a throwaway copy of `proxy-prod` (restored
  from the NAS chain, no network), with the scratch on a 64 MiB tmpfs. Dec 19
  results, which settle what upstream does not document:
  - When scratch really fills, QEMU **pauses the whole guest** with
    `paused (I/O error)`; guest writes are not failed. The backup job keeps
    streaming from the NAS, and `domjobabort` ends the job but **leaves the
    guest paused**. `virsh resume` brings it back intact: the guest's 3 GB
    write finished with no I/O errors in its kernel log.
  - The wrapper now also treats a guest paused by an I/O error as an abort
    reason and resumes it after every run. This is unit-tested.
  - Pre-flight needs scratch free space above the limit, so in normal use the
    cap fires first: with a 20 MiB cap the guest's writes put 206 MB in scratch
    within a poll, the job was aborted at that point, and the guest kept running.
    Because a busy guest can fill scratch in seconds to minutes, keep
    `scratch_min_free_gib` well above `scratch_limit_gib` and nothing else
    writing to that filesystem.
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
- [x] **Self-host Healthchecks on the VPS.** **Deployed Dec 19 (v5.1,
  `healthchecks/healthchecks`, SQLite on the `healthchecks_data` volume, secret
  key in the vault); published through the Pangolin blueprint at
  `healthchecks.mclaysen.com` with SSO, except `/ping/*`. DNS A
  record added by hand (no wildcard). Superuser, `#heartbeat` webhook
  integration and the "Home heartbeat" check (5 min period, 10 min grace) done Dec 19.** One `healthchecks/healthchecks`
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
- [x] **Watchdog heartbeat.** **Done Dec 19: pings reach Healthchecks every ~4 min (rule `watchdog.yml`, route in the Alertmanager template, URL in the vault); stopping Alertmanager gave "Home heartbeat is down" in `#heartbeat` 13 min later (10 min grace after the last ping) and "is up" on restart.** An always-firing `Watchdog` alert routed to a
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

- [x] Test on `proxy-prod` first, then Home Assistant, then container-manager.
  - [x] `proxy-prod` to a local directory (Dec 4): full backup 6.3 min, 12.9 GB,
    freeze about 1 s, verified; incremental 23 MB; no SELinux denials; restore
    of the chain mounted read-only and read fine. `e2fsck -n` shows only
    orphaned inodes, which is normal for a live filesystem.
  - [x] `proxy-prod` to the NAS (Dec 4, 2.47): full 12.9 GB in 2.7 min plus 1.9 min
    verify, incremental 20 MB in 3 s, freeze under 1 s, no new NFS messages,
    guest still running. Chain is in
    `/mnt/truenas_shares/vm/virtnbdbackup/proxy-prod/2026-W49`.
  - [x] Failure paths (Dec 19, on a throwaway copy of `proxy-prod`): a 20 s max
    runtime aborted the job through `domjobabort` after 20 s, the guest was
    thawed, the partial chain and scratch were removed, no process was left, and
    the next full backup succeeded (12.96 GB, verified) even though libvirt kept
    the aborted run's checkpoint. A 20 MiB scratch limit with the guest writing
    3 GB aborted the same way and the guest finished its writes. The guest agent
    did not answer for about 8 s around an abort until the thaw.
  - [x] Home Assistant to the NAS (Dec 7, wrapper with `--force-full`): full of
    the 80 GB disk in 13 min, verify 12 min (25 min total, 58 GB on the NAS),
    freeze and thaw succeeded for all 3 filesystems within 1 s, scratch peaked
    near 65 MB, the UI kept answering HTTP 200 in about 30 ms, no SELinux
    denials. Incremental 6 s, 135 MB. Enabled in `vm_backup_vms`. Chain is in
    `/mnt/truenas_shares/vm/virtnbdbackup/home-assistant-prod/2026-W50`.
  - [x] container-manager full to the NAS (Dec 18, wrapper with `--force-full`,
    over the new Intel NIC): 433 GiB (465 GB) in 1 h 40 min (about 77 MB/s) plus
    1 h 24 min verify, 3 h 4 min in total. Freeze and thaw of 2 filesystems
    within 1 s, scratch peaked near 130 MB, Grafana kept answering HTTP 200 in
    about 10 ms, no NFS "not responding" messages, no SELinux denials. Chain is
    in `/mnt/truenas_shares/vm/virtnbdbackup/container-manager-prod/2026-W51`.
    Incremental (Dec 19, about 19 h later): 75 s, 2.0 GB, freeze and thaw
    within 1 s, scratch empty afterwards, no NFS messages. Still to do: tune the
    limits and enable it in `vm_backup_vms`.
- [x] **Restore test** for each VM from a full backup plus incrementals, onto a
  separate VM or disk, and confirm it boots and the data is intact.
  - [x] Home Assistant (Dec 13): `virtnbdrestore -i <chain> -o <dir>` replayed the
    full and the incremental into an 80 GiB qcow2 on `images-bulk` in about 20
    min (75 GB read from the NAS at up to 110 MB/s, no NFS stall). `qemu-img
    check` was clean. A throwaway VM with no network and no USB passthrough
    booted from it: the guest agent answered, the Supervisor, add-ons and Core
    started, and Core logged only network errors. `PRAGMA integrity_check` on
    the recorder database was `ok` (1.63 M state rows, newest 23:06:03 on Dec 7,
    the incremental's start). Test VM, disk and copies were removed afterwards.
    Notes for a real restore: the backed-up VM config passes three USB devices
    through (Zigbee/Z-Wave); the restored disk is named `home-assistant.qcow2`,
    so point the VM definition at it; `SQLite` over `qemu-nbd` is very slow, so
    copy the database out before checking it.
  - [x] `proxy-prod` (Dec 14): the `2026-W49` chain (full plus incremental) was
    restored in 3 min to a 13 GB qcow2; `qemu-img check` clean. A throwaway
    BIOS VM with no network booted, the guest agent answered after 20 s,
    `systemctl` reported `running` with no failed units or journal errors, and
    `nginx -t` passed with the certificates present. Test VM and disk removed.
  - [x] container-manager (Dec 19): a full restore needs about 433 GiB and no
    hypervisor volume has that free, so the chain (full plus incremental) was
    mapped with `virtnbdmap -n -f vda.full.data,vda.inc.virtnbdbackup.1.data`
    (it refuses `-r` with incrementals and keeps writes in a copy-on-write
    layer) in about 2 min as `/dev/nbd0`. The partition table and 4 partitions
    were intact; the root XFS mounted, `/var/log/messages` ended at the
    incremental's start (19:38:48), so the incremental was applied; the Grafana
    database passed `integrity_check` (16 dashboards). `xfs_repair -n` of the
    unreplayed image showed only disconnected inodes (the dirty log from the
    frozen snapshot); after mounting once to replay the log it was clean. Not
    tested: booting the VM, and a full `virtnbdrestore` of this size. The
    mapping and mount were removed afterwards.
- [x] Simulate a NAS stall (for example by making the mount unavailable) and
  confirm the guest is unaffected. Done Dec 19 on a throwaway VM: an `nft` rule
  dropped TCP 2049 to the NAS 30 s into a full backup (hard mount, 90 s max
  runtime), while the guest wrote 20 MB with `fdatasync` every second.
  - The guest was unaffected: the longest write took 1.4 s over about 200 s, and
    the guest agent kept answering. Blocking the NFS mount alone, with no backup
    running, had no effect either. One earlier run showed 8 to 32 s write gaps
    that did not reappear in two instrumented reruns, so they are unexplained.
  - The watchdog aborted the job at the max runtime. The `virtnbdbackup` process
    stays in D state until the NAS returns (`kill -9` does nothing), and the
    wrapper logs it as unkillable and moves on. Scratch was cleared and the
    guest thawed.
  - Found and fixed: the wrapper hung in `shutil.rmtree` of the partial chain on
    the stalled mount, so the failure was never recorded, the lock stayed held
    and `vm_backup_running` stayed 1 until the NAS returned. Chains are now
    removed with a bounded `rm -rf` (60 s); if it does not finish the chain is
    marked bad so the next run starts a new chain. Retested: the wrapper ended
    about 3 min after the block with `last_status 0`, reason "timed out", and
    `needs_new_chain` set.
  - A stalled NAS inflates the hypervisor load average (D-state tasks) without
    CPU load, so do not alert on load for this.
- [ ] Time a full backup of container-manager and an incremental, and confirm
  the run fits the maintenance window. The full takes about 3 h 4 min and the
  incremental about 75 s. Confirm the window once the schedule is set.
- [x] Re-enable the cron job. **Done Dec 19: `30 1 * * *`, after the TrueNAS
  jobs that start at 00:30.** The first run (Dec 20, 01:30) succeeded for all
  three: full backups of proxy-prod and home-assistant-prod (their chains were
  from W49) and an incremental of container-manager-prod. The first container-manager
  full is Monday Dec 21 (about 3 h 4 min).
- [ ] Watch the first runs: Dec 20 (incremental) and Dec 21 (the weekly full), in
  the "VM Backups" dashboard and the alerts.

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
