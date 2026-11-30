# VM backup and storage TODO

Backups of the home server's VMs are paused. This lists what must be resolved
before they are re-enabled, and the follow-up checks from the incidents that
led to it.

## What happened

- The nightly cron job (`/usr/local/bin/backup_vm.sh`, created by
  [setup_vm_backup.yml](tasks/setup_vm_backup.yml) from
  [backup_vm.sh.j2](templates/backup_vm.sh.j2)) runs `virsh backup-begin` for
  all three VMs at 00:30. It writes straight to the NAS over a hard NFS mount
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

- [ ] **Check the container-manager filesystem.** With the VM stopped and
  booted from rescue media, run `xfs_repair -n` on `vda4` (read-only), then
  repair if it reports problems. Do this in a planned downtime.
- [ ] **Look at the NAS.** The host logged NFS stalls (hung tasks) at about
  00:48 on Nov 7 and 00:44 on Nov 9. Check TrueNAS for pool scrubs, snapshot or
  replication tasks, cloud sync jobs, and disk or network errors around 00:30 to
  01:30. `192.168.86.200` also uploaded about 118 GB in an hour to a cloud
  provider on Nov 29; confirm that job is expected and when it runs.
- [ ] **Keep the cron job disabled** until the new backup is tested. Do not
  merge a change that re-enables it.

## Rework the backup

Goal: a NAS stall or slow write must never reach the guest's disk.

- [ ] **Confirm `virtnbdbackup` is available** for AlmaLinux 10 (libvirt 12.5.0,
  QEMU 10.1.0). If it is not, use `virsh backup-begin` in pull mode with an
  NBD export, or decide on another tool.
- [ ] **Use pull mode with checkpoints.** A full backup once a week plus nightly
  incrementals. The container-manager disk is about 463 GB, so only the first
  full backup is large; incrementals are small.
- [ ] **Write backups to local scratch first** and copy to the NAS afterwards, so
  a stalled NFS mount cannot block the VM. Check free space before starting and
  abort if there is not enough. The host root has about 98 GB free, and the
  home-assistant disk is about 80 GB, so local staging only works for the
  smaller VMs and incrementals.
- [ ] **Run one VM at a time** instead of all three at 00:30.
- [ ] **Pre-flight check of the NAS** before each run (mounted, responds within a
  short timeout, enough free space). Skip the run and alert if it fails, rather
  than hanging.
- [ ] **Timeouts and failure handling.** Exit non-zero on any failure, abort the
  backup job cleanly, and do not leave a running backup job after an error.
- [ ] **Retention by chain.** Keep a full backup with its incrementals together,
  and delete a whole chain only after the next full backup is verified. Retention
  is currently 5 days.
- [ ] **Move the work out of the shell template** into a tested script, deployed
  by [setup_vm_backup.yml](tasks/setup_vm_backup.yml).
- [ ] **Alert on failure** (not only logs), and on a backup that has not
  succeeded within the expected window.

## Verify before re-enabling

- [ ] Test on `proxy-prod` first, then Home Assistant, then container-manager.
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
- [ ] **QEMU guest handling.** A graceful shutdown of the Home Assistant VM did
  not complete on Nov 29; investigate guest agent and shutdown behavior before
  relying on it.
- [ ] **Firewall** for the container-manager host is tracked in the
  [main README](../README.md).
