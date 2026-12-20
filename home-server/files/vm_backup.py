#!/usr/bin/python3
"""Pull-mode libvirt VM backups with virtnbdbackup.

Each VM gets a weekly chain directory (a full backup, then incrementals) under
<backup_root>/<vm>/<ISO year>-W<week>. The script never lets a slow or hung
backup target hold the guest hostage: a watchdog aborts the libvirt backup job
on a timeout or when the scratch (fleecing) space grows too large.

Exit codes: 0 all backups succeeded, 1 at least one failed, 2 bad
configuration, 3 another run holds the lock.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

LOG = logging.getLogger("vm_backup")
GIB = 1024**3
CHAIN_RE = re.compile(r"^\d{4}-W\d{2}(-\d{8}T\d{6})?$")
LOG_RETENTION_DAYS = 30
REMOVE_TIMEOUT = 60
STOP = threading.Event()


@dataclasses.dataclass
class VmConfig:
    name: str
    enabled: bool = True
    max_runtime_seconds: int = 7200
    # The backup is aborted when its scratch files exceed scratch_limit_bytes or
    # the scratch filesystem has less than scratch_min_free_bytes free.
    scratch_limit_bytes: int = 10 * GIB
    scratch_min_free_bytes: int = 10 * GIB
    nas_min_free_bytes: int = 50 * GIB
    compress: bool = False
    verify_timeout_seconds: int = 21600


@dataclasses.dataclass
class Config:
    backup_root: Path
    scratch_dir: Path
    state_file: Path
    lock_file: Path
    log_dir: Path
    metrics_file: Path | None = None
    nas_mount: Path | None = None
    keep_chains: int = 2
    preflight_timeout_seconds: int = 30
    poll_seconds: float = 5.0
    virsh: str = "virsh"
    virtnbdbackup: str = "virtnbdbackup"
    virtnbdrestore: str = "virtnbdrestore"
    vms: list[VmConfig] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Outcome:
    ok: bool
    level: str = ""
    chain: str = ""
    reason: str = ""
    bytes_written: int = 0
    guest_agent_ok: bool | None = None
    chain_bad: bool = False


class ConfigError(Exception):
    pass


def load_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text())
        paths = {
            k: Path(raw[k])
            for k in ("backup_root", "scratch_dir", "state_file", "lock_file", "log_dir")
        }
        optional = {
            k: Path(raw[k]) if raw.get(k) else None
            for k in ("metrics_file", "nas_mount")
        }
        scalars = {
            k: raw[k]
            for k in (
                "keep_chains",
                "preflight_timeout_seconds",
                "poll_seconds",
                "virsh",
                "virtnbdbackup",
                "virtnbdrestore",
            )
            if k in raw
        }
        vms = [VmConfig(**vm) for vm in raw["vms"]]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ConfigError(f"cannot load {path}: {exc!r}") from exc
    cfg = Config(**paths, **optional, **scalars, vms=vms)
    if cfg.keep_chains < 1:
        raise ConfigError("keep_chains must be at least 1")
    return cfg


# Subprocess helpers


@dataclasses.dataclass
class CmdResult:
    rc: int
    out: str


def run(cmd: list[str], timeout: float) -> CmdResult:
    """Run a command with a deadline.

    After a timeout the child is killed but not waited for: a process stuck in
    uninterruptible I/O on a hung NFS mount ignores SIGKILL, and waiting for it
    would hang this script too.
    """
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except OSError as exc:
        return CmdResult(127, str(exc))
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        return CmdResult(124, f"timed out after {timeout}s")
    return CmdResult(proc.returncode, out or "")


def virsh(cfg: Config, *args: str, timeout: float = 30) -> CmdResult:
    return run([cfg.virsh, "-c", "qemu:///system", *args], timeout)


def paused_by_io_error(cfg: Config, name: str) -> bool:
    """QEMU pauses the guest when the backup's scratch file cannot take a write."""
    state = virsh(cfg, "domstate", "--reason", name)
    return state.out.strip().startswith("paused") and "I/O error" in state.out


def stop_process(proc: subprocess.Popen, grace: float = 30) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        LOG.error("process %s is unkillable (likely stuck on the NFS mount); moving on", proc.pid)


def supervise(cmd, log_path, max_runtime, poll, check, on_abort, grace: float = 30) -> str:
    """Run cmd, aborting it when check() returns a reason, on timeout or on STOP.

    Returns an empty string on success, otherwise the failure reason.
    """
    started = time.monotonic()
    with open(log_path, "ab") as log:
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
            )
        except OSError as exc:
            return f"cannot start {cmd[0]}: {exc}"
        while True:
            try:
                rc = proc.wait(timeout=poll)
            except subprocess.TimeoutExpired:
                pass
            else:
                return "" if rc == 0 else f"{os.path.basename(cmd[0])} exited with code {rc}"
            if STOP.is_set():
                reason = "terminated by signal"
            elif time.monotonic() - started > max_runtime:
                reason = f"timed out after {max_runtime}s"
            else:
                reason = check() or ""
            if reason:
                break
        LOG.error("aborting %s: %s", cmd[0], reason)
        on_abort()
        stop_process(proc, grace)
        return reason


# Filesystem helpers


def dir_usage(path: Path) -> int:
    """Allocated bytes under path (sparse files count only their real blocks)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_blocks * 512
            except OSError:
                pass
    return total


def written_since(path: Path, since: float) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            if st.st_mtime >= since - 1:
                total += st.st_size
    return total


def prune_logs(log_dir: Path) -> None:
    cutoff = time.time() - LOG_RETENTION_DAYS * 86400
    if not log_dir.is_dir():
        return
    for entry in log_dir.glob("*.log"):
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            pass


def is_mounted(mountpoint: Path) -> bool:
    # Reading mountinfo never touches the (possibly hung) mount itself.
    target = str(mountpoint).rstrip("/") or "/"
    try:
        with open("/proc/self/mountinfo") as fh:
            return any(line.split()[4] == target for line in fh)
    except OSError:
        return False


# Chains


def chain_name(now: dt.datetime) -> str:
    iso = now.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def list_chains(vm_dir: Path) -> list[str]:
    if not vm_dir.is_dir():
        return []
    return sorted(
        e.name
        for e in vm_dir.iterdir()
        if CHAIN_RE.match(e.name) and e.is_dir() and any(e.iterdir())
    )


def plan_chain(chains: list[str], now: dt.datetime, new_chain: bool) -> tuple[str, str]:
    """Pick the chain directory and backup level (full or inc) for this run."""
    base = chain_name(now)
    latest = chains[-1] if chains else None
    current = latest if latest and (latest == base or latest.startswith(base + "-")) else None
    if current is None:
        return base, "full"
    if new_chain:
        return f"{base}-{now:%Y%m%dT%H%M%S}", "full"
    return current, "inc"


def remove_chain(path: Path) -> bool:
    """Delete a chain directory without hanging on a stalled NFS mount.

    Returns False when the removal failed or did not finish in time.
    """
    result = run(["rm", "-rf", "--", str(path)], REMOVE_TIMEOUT)
    if result.rc != 0:
        LOG.error("could not remove %s: %s", path, result.out.strip())
    return result.rc == 0


def prune_chains(vm_dir: Path, keep: int) -> list[str]:
    chains = list_chains(vm_dir)
    removed = chains[:-keep] if len(chains) > keep else []
    for name in removed:
        LOG.info("removing old chain %s", vm_dir / name)
        remove_chain(vm_dir / name)
    return removed


# Pre-flight


@dataclasses.dataclass
class Preflight:
    ok: bool
    reason: str = ""
    guest_agent_ok: bool | None = None


# Everything that touches the backup target runs in a child with a deadline.
TARGET_PROBE = (
    'mkdir -p "$1" && f="$1/.vm-backup-probe.$$" && '
    'dd if=/dev/zero of="$f" bs=1M count=1 conv=fsync status=none && rm -f "$f" && '
    'df -Pk "$1" | tail -n 1'
)


def preflight(cfg: Config, vm: VmConfig, host: dict) -> Preflight:
    timeout = cfg.preflight_timeout_seconds
    state = virsh(cfg, "domstate", vm.name, timeout=timeout)
    if state.rc != 0 or state.out.strip() != "running":
        return Preflight(False, f"domain not running: {state.out.strip()[:80]}")

    job = virsh(cfg, "domjobinfo", vm.name, timeout=timeout)
    job_type = next((l for l in job.out.splitlines() if l.startswith("Job type:")), "")
    if job.rc != 0 or "None" not in job_type:
        return Preflight(False, f"domain has an active job: {job_type or job.out.strip()[:80]}")

    ping = virsh(cfg, "qemu-agent-command", vm.name, '{"execute":"guest-ping"}', timeout=timeout)
    agent_ok = ping.rc == 0
    if not agent_ok:
        LOG.warning("%s: guest agent not responding; the backup will be crash-consistent", vm.name)

    scratch_free = shutil.disk_usage(cfg.scratch_dir).free
    host["scratch_free_bytes"] = scratch_free
    needed = vm.scratch_limit_bytes + vm.scratch_min_free_bytes
    if scratch_free < needed:
        return Preflight(False, f"scratch free space {scratch_free} below {needed}", agent_ok)

    if cfg.nas_mount and not is_mounted(cfg.nas_mount):
        host["nas_ok"] = 0
        return Preflight(False, f"{cfg.nas_mount} is not mounted", agent_ok)
    probe = run(["sh", "-c", TARGET_PROBE, "sh", str(cfg.backup_root)], timeout)
    if probe.rc != 0:
        host["nas_ok"] = 0
        return Preflight(False, f"backup target check failed: {probe.out.strip()[:80]}", agent_ok)
    try:
        nas_free = int(probe.out.strip().splitlines()[-1].split()[3]) * 1024
    except (IndexError, ValueError):
        host["nas_ok"] = 0
        return Preflight(False, f"cannot read free space from: {probe.out.strip()[-80:]}", agent_ok)
    host["nas_ok"] = 1
    host["nas_free_bytes"] = nas_free
    if nas_free < vm.nas_min_free_bytes:
        return Preflight(False, f"backup target free space {nas_free} below {vm.nas_min_free_bytes}", agent_ok)
    return Preflight(True, guest_agent_ok=agent_ok)


# Backup


def backup_vm(cfg: Config, vm: VmConfig, vm_state: dict, host: dict,
              force_full: bool = False, now: dt.datetime | None = None) -> Outcome:
    now = now or dt.datetime.now()
    pre = preflight(cfg, vm, host)
    if not pre.ok:
        LOG.error("%s: pre-flight failed: %s", vm.name, pre.reason)
        return Outcome(False, reason=pre.reason, guest_agent_ok=pre.guest_agent_ok)

    vm_dir = cfg.backup_root / vm.name
    chain, level = plan_chain(
        list_chains(vm_dir), now, force_full or bool(vm_state.get("needs_new_chain"))
    )
    chain_dir = vm_dir / chain
    stamp = f"{now:%Y%m%dT%H%M%S}"
    scratch = cfg.scratch_dir / f"{vm.name}-{stamp}"
    scratch.mkdir(parents=True, exist_ok=True)
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    outcome = Outcome(False, level=level, chain=chain, guest_agent_ok=pre.guest_agent_ok)

    cmd = [cfg.virtnbdbackup, "-d", vm.name, "-l", level, "-o", str(chain_dir),
           "--scratchdir", str(scratch)]
    if vm.compress:
        cmd.append("--compress")
    LOG.info("%s: starting %s backup into %s", vm.name, level, chain_dir)
    started_wall = time.time()

    def check() -> str | None:
        used = dir_usage(scratch)
        if used > vm.scratch_limit_bytes:
            return f"scratch usage {used} exceeded limit {vm.scratch_limit_bytes}"
        free = shutil.disk_usage(scratch).free
        if free < vm.scratch_min_free_bytes:
            return f"scratch filesystem has only {free} bytes free"
        if paused_by_io_error(cfg, vm.name):
            return "guest paused by an I/O error (scratch full?)"
        return None

    try:
        reason = supervise(cmd, cfg.log_dir / f"{vm.name}-{stamp}.log", vm.max_runtime_seconds,
                           cfg.poll_seconds, check,
                           lambda: virsh(cfg, "domjobabort", vm.name))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    # Aborting the job does not unpause a guest that QEMU paused on a scratch write error.
    if paused_by_io_error(cfg, vm.name):
        LOG.error("%s: guest was paused by an I/O error; resuming it", vm.name)
        virsh(cfg, "resume", vm.name)

    if reason:
        LOG.error("%s: backup failed: %s", vm.name, reason)
        # An aborted run may have left the guest filesystems frozen.
        virsh(cfg, "domfsthaw", vm.name)
        # A partial chain that is still there would be extended as if it were good.
        if level == "full" and not remove_chain(chain_dir):
            outcome.chain_bad = True
        outcome.reason = reason
        return outcome

    outcome.bytes_written = written_since(chain_dir, started_wall)
    if level == "full":
        LOG.info("%s: verifying the new full backup", vm.name)
        verify_reason = supervise(
            [cfg.virtnbdrestore, "-i", str(chain_dir), "-o", "verify"],
            cfg.log_dir / f"{vm.name}-{stamp}-verify.log",
            vm.verify_timeout_seconds, cfg.poll_seconds, lambda: None, lambda: None)
        if verify_reason:
            LOG.error("%s: verification failed: %s", vm.name, verify_reason)
            outcome.reason = f"verify failed: {verify_reason}"
            outcome.chain_bad = True
            return outcome
    outcome.ok = True
    LOG.info("%s: %s backup finished, %d bytes written", vm.name, level, outcome.bytes_written)
    return outcome


def apply_outcome(vm_state: dict, outcome: Outcome, started: float, finished: float) -> None:
    vm_state.update(
        running=False,
        last_run=finished,
        last_status=int(outcome.ok),
        last_duration=finished - started,
        last_level=outcome.level,
        last_chain=outcome.chain,
        last_bytes=outcome.bytes_written,
        last_reason=outcome.reason,
        guest_agent_ok=outcome.guest_agent_ok,
    )
    vm_state.setdefault("verified", [])
    if outcome.ok:
        vm_state["last_success"] = finished
        if outcome.level == "full":
            vm_state["last_full_success"] = finished
            vm_state["needs_new_chain"] = False
            vm_state["verified"].append(outcome.chain)
    elif outcome.level == "inc" or outcome.chain_bad:
        vm_state["needs_new_chain"] = True


# State and metrics


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        LOG.warning("state file %s is corrupt; starting fresh", path)
        return {}


def atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def render_metrics(cfg: Config, state: dict) -> str:
    families: dict[str, tuple[str, list[str]]] = {}

    def add(name: str, help_text: str, labels: str, value) -> None:
        families.setdefault(name, (help_text, []))[1].append(f"{name}{labels} {value}")

    for vm in cfg.vms:
        s = state.get(vm.name)
        if not s:
            continue
        lab = f'{{vm="{label(vm.name)}"}}'
        add("vm_backup_running", "1 while a backup of the VM is in progress.", lab, int(bool(s.get("running"))))
        if s.get("running") and s.get("run_started"):
            add("vm_backup_run_started_timestamp_seconds", "Unix time the current backup started.", lab, int(s["run_started"]))
            # The wrapper aborts a backup at its own limits; this bound only trips if it hangs or dies.
            timeout = vm.max_runtime_seconds + vm.verify_timeout_seconds + 600
            add("vm_backup_run_timeout_seconds", "Longest a backup of the VM can legitimately take.", lab, timeout)
        if "last_run" not in s:
            continue
        add("vm_backup_last_run_timestamp_seconds", "Unix time of the last backup attempt.", lab, int(s["last_run"]))
        add("vm_backup_last_run_success", "1 if the last attempt succeeded, 0 if it failed.", lab, s["last_status"])
        add("vm_backup_last_run_duration_seconds", "Duration of the last attempt.", lab, round(s["last_duration"], 1))
        add("vm_backup_last_run_bytes", "Bytes written by the last attempt.", lab, s["last_bytes"])
        add("vm_backup_last_run_full", "1 if the last attempt was a full backup.", lab, int(s["last_level"] == "full"))
        if s.get("last_success"):
            add("vm_backup_last_success_timestamp_seconds", "Unix time of the last successful backup.", lab, int(s["last_success"]))
        if s.get("last_full_success"):
            add("vm_backup_last_full_success_timestamp_seconds", "Unix time of the last successful full backup.", lab, int(s["last_full_success"]))
        if s.get("guest_agent_ok") is not None:
            add("vm_backup_guest_agent_ok", "1 if the guest agent answered before the backup.", lab, int(s["guest_agent_ok"]))
        if s["last_status"] == 0:
            add("vm_backup_last_failure_info", "Reason for the last failed attempt.",
                f'{{vm="{label(vm.name)}",reason="{label(s["last_reason"][:120])}"}}', 1)

    host = state.get("_host", {})
    for key, name, text in (
        ("nas_ok", "vm_backup_target_ok", "1 if the backup target passed its last pre-flight check."),
        ("nas_free_bytes", "vm_backup_target_free_bytes", "Free bytes on the backup target at the last pre-flight."),
        ("scratch_free_bytes", "vm_backup_scratch_free_bytes", "Free bytes in the scratch directory at the last pre-flight."),
    ):
        if key in host:
            add(name, text, "", host[key])

    lines = []
    for name, (help_text, samples) in families.items():
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge", *samples]
    return "\n".join(lines) + "\n"


# Entry point


def setup_logging() -> None:
    if LOG.handlers:
        return
    stream = logging.StreamHandler()
    stream.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(stream)
    LOG.setLevel(logging.INFO)
    if os.path.exists("/dev/log"):
        syslog = logging.handlers.SysLogHandler(address="/dev/log")
        syslog.ident = "vm_backup: "
        syslog.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        LOG.addHandler(syslog)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=Path("/etc/vm-backup.json"))
    parser.add_argument("--vm", action="append", help="back up only this VM (repeatable); runs it even if disabled")
    parser.add_argument("--force-full", action="store_true", help="start a new chain with a full backup")
    parser.add_argument("--backup-root", type=Path, help="override backup_root (and skip the NFS mount check), for testing")
    args = parser.parse_args(argv)

    setup_logging()
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        LOG.error("%s", exc)
        return 2
    if args.backup_root:
        cfg.backup_root = args.backup_root
        cfg.nas_mount = None

    known = {vm.name: vm for vm in cfg.vms}
    unknown = [n for n in args.vm or [] if n not in known]
    if unknown:
        LOG.error("unknown VM(s): %s", ", ".join(unknown))
        return 2
    selected = [known[n] for n in args.vm] if args.vm else [v for v in cfg.vms if v.enabled]

    cfg.lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock = open(cfg.lock_file, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        LOG.error("another backup run holds %s", cfg.lock_file)
        return 3

    STOP.clear()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())

    # Holding the lock means nothing else is using the scratch directory.
    cfg.scratch_dir.mkdir(parents=True, exist_ok=True)
    for stale in cfg.scratch_dir.iterdir():
        shutil.rmtree(stale, ignore_errors=True)

    prune_logs(cfg.log_dir)
    state = load_state(cfg.state_file)
    host = state.setdefault("_host", {})
    for name, s in state.items():
        if name != "_host" and s.get("running"):
            LOG.warning("%s: the previous run did not finish; the next backup starts a new chain", name)
            s.update(running=False, needs_new_chain=True)

    def save() -> None:
        atomic_write(cfg.state_file, json.dumps(state, indent=2), 0o600)
        if cfg.metrics_file:
            atomic_write(cfg.metrics_file, render_metrics(cfg, state))

    failures = 0
    for vm in selected:
        if STOP.is_set():
            LOG.error("skipping %s: terminated by signal", vm.name)
            failures += 1
            continue
        vm_state = state.setdefault(vm.name, {})
        started = time.time()
        vm_state.update(running=True, run_started=started)
        save()
        outcome = backup_vm(cfg, vm, vm_state, host, args.force_full)
        apply_outcome(vm_state, outcome, started, time.time())
        if outcome.ok and outcome.chain in vm_state["verified"]:
            prune_chains(cfg.backup_root / vm.name, cfg.keep_chains)
            existing = set(list_chains(cfg.backup_root / vm.name))
            vm_state["verified"] = [c for c in vm_state["verified"] if c in existing]
        save()
        failures += 0 if outcome.ok else 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
