"""Tests for vm_backup.py. Run with: python3 -m unittest discover -s home-server/tests

virsh, virtnbdbackup and virtnbdrestore are replaced by small shell scripts
whose behaviour is chosen through environment variables.
"""
import datetime as dt
import fcntl
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "files"))
import vm_backup as vb  # noqa: E402

FAKE_VIRSH = """#!/bin/bash
shift 2
echo "virsh $*" >> "$FAKE_LOG"
case "$1" in
  domstate) if [ -e "$FAKE_LOG.paused" ]; then echo "paused (I/O error)"; else echo "${FAKE_DOMSTATE:-running}"; fi ;;
  resume) rm -f "$FAKE_LOG.paused" ;;
  domjobinfo) echo "Job type:         ${FAKE_JOB:-None}" ;;
  qemu-agent-command) [ "${FAKE_AGENT:-ok}" = ok ] || exit 1; echo '{"return":{}}' ;;
esac
"""

FAKE_BACKUP = """#!/bin/bash
while [ $# -gt 0 ]; do
  case "$1" in -l) level=$2; shift;; -o) out=$2; shift;; --scratchdir) scratch=$2; shift;; esac
  shift
done
echo "virtnbdbackup $level $(basename "$out")" >> "$FAKE_LOG"
case "${FAKE_MODE:-ok}" in
  fail) mkdir -p "$out"; echo partial > "$out/partial"; exit 1 ;;
  hang) mkdir -p "$out"; exec sleep 30 ;;
  fill) dd if=/dev/urandom of="$scratch/scratch.img" bs=1M count=4 status=none; exec sleep 30 ;;
  pause) touch "$FAKE_LOG.paused"; exec sleep 30 ;;
  *) mkdir -p "$out"; echo data > "$out/vda.$level.data" ;;
esac
"""

FAKE_RESTORE = """#!/bin/bash
echo "virtnbdrestore $*" >> "$FAKE_LOG"
[ "${FAKE_VERIFY:-ok}" = ok ]
"""

NOW = dt.datetime(2026, 12, 4, 0, 30)  # ISO week 2026-W49


def write_script(path: Path, body: str) -> str:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.fake_log = self.tmp / "calls.log"
        self.fake_log.touch()
        env = mock.patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)})
        env.start()
        self.addCleanup(env.stop)
        self.vm = vb.VmConfig(
            "proxy-prod",
            scratch_limit_bytes=1024 * 1024,
            scratch_min_free_bytes=1,
            nas_min_free_bytes=1,
            max_runtime_seconds=60,
        )
        self.cfg = vb.Config(
            backup_root=self.tmp / "backups",
            scratch_dir=self.tmp / "scratch",
            state_file=self.tmp / "state.json",
            lock_file=self.tmp / "lock",
            log_dir=self.tmp / "logs",
            metrics_file=self.tmp / "vm_backup.prom",
            poll_seconds=0.1,
            preflight_timeout_seconds=10,
            virsh=write_script(self.tmp / "virsh", FAKE_VIRSH),
            virtnbdbackup=write_script(self.tmp / "virtnbdbackup", FAKE_BACKUP),
            virtnbdrestore=write_script(self.tmp / "virtnbdrestore", FAKE_RESTORE),
            vms=[self.vm],
        )
        self.cfg.scratch_dir.mkdir()
        self.state = {}
        self.host = {}

    def calls(self):
        return self.fake_log.read_text().splitlines()

    def backup(self, now=NOW, **kwargs):
        """Run one backup and fold the result into the state, like main() does."""
        started = time.time()
        outcome = vb.backup_vm(self.cfg, self.vm, self.state, self.host, now=now, **kwargs)
        vb.apply_outcome(self.state, outcome, started, time.time())
        return outcome


class ChainPlanning(unittest.TestCase):
    def test_plan(self):
        week = "2026-W49"
        self.assertEqual(vb.plan_chain([], NOW, False), (week, "full"))
        self.assertEqual(vb.plan_chain([week], NOW, False), (week, "inc"))
        new = vb.plan_chain([week], NOW, True)
        self.assertEqual(new, (f"{week}-20261204T003000", "full"))
        # Later runs the same week continue the replacement chain.
        self.assertEqual(vb.plan_chain([week, new[0]], NOW, False), (new[0], "inc"))
        # A chain from an earlier week means a new full this week.
        self.assertEqual(vb.plan_chain(["2026-W48"], NOW, False), (week, "full"))

    def test_prune_keeps_newest(self):
        with tempfile.TemporaryDirectory() as tmp:
            vm_dir = Path(tmp)
            for name in ("2026-W47", "2026-W48", "2026-W49"):
                (vm_dir / name).mkdir()
                (vm_dir / name / "vda.full.data").write_text("x")
            (vm_dir / "notes").mkdir()
            self.assertEqual(vb.prune_chains(vm_dir, 2), ["2026-W47"])
            self.assertEqual(vb.list_chains(vm_dir), ["2026-W48", "2026-W49"])
            self.assertTrue((vm_dir / "notes").exists())


class LogPruning(unittest.TestCase):
    def test_old_logs_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = Path(tmp) / "old.log", Path(tmp) / "new.log"
            old.write_text("x")
            new.write_text("x")
            aged = time.time() - (vb.LOG_RETENTION_DAYS + 1) * 86400
            os.utime(old, (aged, aged))
            vb.prune_logs(Path(tmp))
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())


class Subprocesses(unittest.TestCase):
    def test_run_gives_up_after_the_deadline(self):
        start = time.monotonic()
        result = vb.run(["sleep", "5"], 0.3)
        self.assertEqual(result.rc, 124)
        self.assertLess(time.monotonic() - start, 3)


class BackupFlow(Base):
    def test_full_then_incremental(self):
        self.assertTrue(self.backup().ok)
        later = NOW + dt.timedelta(days=1)
        outcome = self.backup(now=later)
        self.assertTrue(outcome.ok)
        self.assertEqual(
            [c for c in self.calls() if c.startswith("virtnbdbackup")],
            ["virtnbdbackup full 2026-W49", "virtnbdbackup inc 2026-W49"],
        )
        # Only the full backup is verified.
        self.assertEqual(len([c for c in self.calls() if c.startswith("virtnbdrestore")]), 1)
        self.assertEqual(self.state["verified"], ["2026-W49"])
        self.assertEqual(list(self.cfg.scratch_dir.iterdir()), [])

    def test_failed_incremental_starts_a_new_chain(self):
        self.backup()
        with mock.patch.dict(os.environ, {"FAKE_MODE": "fail"}):
            outcome = self.backup()
        self.assertFalse(outcome.ok)
        self.assertTrue(self.state["needs_new_chain"])
        self.assertIn("virsh domfsthaw proxy-prod", self.calls())

        outcome = self.backup()
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.level, "full")
        self.assertEqual(outcome.chain, "2026-W49-20261204T003000")
        self.assertFalse(self.state["needs_new_chain"])
        # The next run continues the new chain.
        self.assertEqual(self.backup().chain, "2026-W49-20261204T003000")

    def test_failed_full_leaves_no_partial_chain(self):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "fail"}):
            self.assertFalse(self.backup().ok)
        self.assertEqual(vb.list_chains(self.cfg.backup_root / "proxy-prod"), [])
        self.assertFalse((self.cfg.backup_root / "proxy-prod" / "2026-W49").exists())

    def test_partial_chain_that_cannot_be_removed_forces_a_new_chain(self):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "fail"}), \
                mock.patch.object(vb, "remove_chain", return_value=False):
            outcome = self.backup()
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.chain_bad)
        self.assertTrue(self.state["needs_new_chain"])
        self.assertEqual(self.backup().chain, "2026-W49-20261204T003000")

    def test_failed_verification_marks_the_chain_bad(self):
        with mock.patch.dict(os.environ, {"FAKE_VERIFY": "bad"}):
            outcome = self.backup()
        self.assertFalse(outcome.ok)
        self.assertIn("verify failed", outcome.reason)
        self.assertTrue(self.state["needs_new_chain"])
        self.assertEqual(self.state["verified"], [])

    def test_timeout_aborts_the_job_and_thaws(self):
        self.vm.max_runtime_seconds = 1
        with mock.patch.dict(os.environ, {"FAKE_MODE": "hang"}):
            outcome = self.backup()
        self.assertFalse(outcome.ok)
        self.assertIn("timed out", outcome.reason)
        self.assertIn("virsh domjobabort proxy-prod", self.calls())
        self.assertIn("virsh domfsthaw proxy-prod", self.calls())
        self.assertEqual(list(self.cfg.scratch_dir.iterdir()), [])

    def test_scratch_growth_aborts_the_job(self):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "fill"}):
            outcome = self.backup()
        self.assertFalse(outcome.ok)
        self.assertIn("scratch usage", outcome.reason)
        self.assertIn("virsh domjobabort proxy-prod", self.calls())
        self.assertEqual(list(self.cfg.scratch_dir.iterdir()), [])

    def test_guest_paused_by_an_io_error_is_resumed(self):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "pause"}):
            outcome = self.backup()
        self.assertFalse(outcome.ok)
        self.assertIn("paused by an I/O error", outcome.reason)
        self.assertIn("virsh domjobabort proxy-prod", self.calls())
        self.assertIn("virsh resume proxy-prod", self.calls())
        self.assertFalse(Path(f"{self.fake_log}.paused").exists())

    def test_a_running_guest_is_not_resumed(self):
        self.backup()
        self.assertNotIn("virsh resume proxy-prod", self.calls())


class Preflight(Base):
    def reason(self, **env):
        with mock.patch.dict(os.environ, env):
            return vb.preflight(self.cfg, self.vm, self.host)

    def test_passes(self):
        result = self.reason()
        self.assertTrue(result.ok)
        self.assertTrue(result.guest_agent_ok)
        self.assertEqual(self.host["nas_ok"], 1)

    def test_domain_must_be_running(self):
        result = self.reason(FAKE_DOMSTATE="shut off")
        self.assertFalse(result.ok)
        self.assertIn("not running", result.reason)

    def test_active_job_blocks_the_run(self):
        self.assertIn("active job", self.reason(FAKE_JOB="Unbounded").reason)

    def test_missing_guest_agent_only_warns(self):
        result = self.reason(FAKE_AGENT="down")
        self.assertTrue(result.ok)
        self.assertFalse(result.guest_agent_ok)

    def test_unwritable_target_fails(self):
        blocker = self.tmp / "file"
        blocker.write_text("x")
        self.cfg.backup_root = blocker / "backups"
        result = self.reason()
        self.assertFalse(result.ok)
        self.assertEqual(self.host["nas_ok"], 0)

    def test_unmounted_nas_fails(self):
        self.cfg.nas_mount = self.tmp / "not-a-mount"
        self.assertIn("not mounted", self.reason().reason)

    def test_low_target_space_fails(self):
        self.vm.nas_min_free_bytes = 1 << 62
        self.assertIn("free space", self.reason().reason)


class StateAndMetrics(Base):
    def test_failure_keeps_the_last_success_timestamp(self):
        self.backup()
        success = self.state["last_success"]
        with mock.patch.dict(os.environ, {"FAKE_MODE": "fail"}):
            self.backup()
        text = vb.render_metrics(self.cfg, {"proxy-prod": self.state})
        self.assertIn('vm_backup_last_run_success{vm="proxy-prod"} 0', text)
        self.assertIn(f'vm_backup_last_success_timestamp_seconds{{vm="proxy-prod"}} {int(success)}', text)
        self.assertIn('vm_backup_last_failure_info{vm="proxy-prod",reason="virtnbdbackup exited with code 1"} 1', text)
        self.assertEqual(text.count("# TYPE vm_backup_last_run_success"), 1)

    def test_full_success_timestamp_only_moves_on_a_successful_full(self):
        self.backup()
        full = self.state["last_full_success"]
        self.backup()
        self.assertEqual(self.state["last_full_success"], full)
        text = vb.render_metrics(self.cfg, {"proxy-prod": self.state})
        self.assertIn(f'vm_backup_last_full_success_timestamp_seconds{{vm="proxy-prod"}} {int(full)}', text)

    def test_running_vm_exposes_start_time_and_timeout(self):
        state = {"proxy-prod": {"running": True, "run_started": 1000.0}}
        text = vb.render_metrics(self.cfg, state)
        self.assertIn('vm_backup_running{vm="proxy-prod"} 1', text)
        self.assertIn('vm_backup_run_started_timestamp_seconds{vm="proxy-prod"} 1000', text)
        timeout = self.vm.max_runtime_seconds + self.vm.verify_timeout_seconds + 600
        self.assertIn(f'vm_backup_run_timeout_seconds{{vm="proxy-prod"}} {timeout}', text)
        self.assertNotIn("vm_backup_last_run_success", text)

    def test_idle_vm_reports_not_running_without_a_start_time(self):
        self.backup()
        text = vb.render_metrics(self.cfg, {"proxy-prod": self.state})
        self.assertIn('vm_backup_running{vm="proxy-prod"} 0', text)
        self.assertNotIn("vm_backup_run_started_timestamp_seconds", text)


class Main(Base):
    def write_config(self):
        raw = {
            "backup_root": str(self.cfg.backup_root),
            "scratch_dir": str(self.cfg.scratch_dir),
            "state_file": str(self.cfg.state_file),
            "lock_file": str(self.cfg.lock_file),
            "log_dir": str(self.cfg.log_dir),
            "metrics_file": str(self.cfg.metrics_file),
            "poll_seconds": 0.1,
            "virsh": self.cfg.virsh,
            "virtnbdbackup": self.cfg.virtnbdbackup,
            "virtnbdrestore": self.cfg.virtnbdrestore,
            "vms": [
                {"name": "proxy-prod", "scratch_limit_bytes": 1048576,
                 "scratch_min_free_bytes": 1, "nas_min_free_bytes": 1},
                {"name": "other", "enabled": False},
            ],
        }
        path = self.tmp / "config.json"
        path.write_text(json.dumps(raw))
        return str(path)

    def test_runs_enabled_vms_and_writes_state_and_metrics(self):
        self.assertEqual(vb.main(["--config", self.write_config()]), 0)
        state = json.loads(self.cfg.state_file.read_text())
        self.assertEqual(state["proxy-prod"]["last_status"], 1)
        self.assertNotIn("other", state)
        self.assertIn("vm_backup_last_run_success", self.cfg.metrics_file.read_text())

    def test_unfinished_previous_run_forces_a_new_chain(self):
        self.assertEqual(vb.main(["--config", self.write_config()]), 0)
        state = json.loads(self.cfg.state_file.read_text())
        state["proxy-prod"]["running"] = True
        self.cfg.state_file.write_text(json.dumps(state))
        self.assertEqual(vb.main(["--config", self.write_config()]), 0)
        levels = [c for c in self.calls() if c.startswith("virtnbdbackup")]
        self.assertEqual([l.split()[1] for l in levels], ["full", "full"])

    def test_second_run_is_refused_while_the_lock_is_held(self):
        with open(self.cfg.lock_file, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(vb.main(["--config", self.write_config()]), 3)

    def test_unknown_vm_is_a_config_error(self):
        self.assertEqual(vb.main(["--config", self.write_config(), "--vm", "nope"]), 2)

    def test_missing_config_is_a_config_error(self):
        self.assertEqual(vb.main(["--config", str(self.tmp / "missing.json")]), 2)


if __name__ == "__main__":
    unittest.main()
