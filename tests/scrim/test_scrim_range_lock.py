"""One scrim per resolved range workspace.

Two scrims of one range ran concurrently once: both stopped nginx for the fire test, both
logged in as the same Quotient
accounts, and the second bad-auto deploy reconfigured the first's live red01. The engine
flock does not cover a --skip-deploy scrim, so the range's own workspace takes a flock.
"""

import fcntl
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scrim import lock_ops


class ScrimRangeLock(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = mock.patch.dict(os.environ, {"HOME": tmp.name})
        home.start()
        self.addCleanup(home.stop)
        self.comp = Path(tmp.name) / "competitions" / "scrim-one-light"
        self.comp.mkdir(parents=True)

    def tearDown(self):
        for fh in lock_ops._LOCKS.values():
            fh.close()
        lock_ops._LOCKS.clear()

    def test_a_second_scrim_of_the_range_is_refused_with_the_holder_named(self):
        path = lock_ops.scrim_lock_path(self.comp)
        path.parent.mkdir(parents=True, exist_ok=True)
        holder = open(path, "a+")
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        holder.write("pid 4242 — run-agent-scrim.py")
        holder.flush()

        with self.assertRaises(SystemExit) as raised:
            lock_ops.acquire_scrim_lock(self.comp)
        msg = str(raised.exception)
        self.assertIn("pid 4242", msg)
        self.assertIn(path.name, msg)
        self.assertIn("already running", msg)
        # the refusal read the holder's line back, so the open before the flock must not
        # truncate it (the engine lock's "w" mode would have wiped it)
        self.assertIn("pid 4242", path.read_text())

    def test_acquire_is_idempotent_per_process(self):
        lock_ops.acquire_scrim_lock(self.comp)
        lock_ops.acquire_scrim_lock(self.comp)          # second call is a no-op
        import json
        written = json.loads(lock_ops.scrim_lock_path(self.comp).read_text())
        self.assertEqual(written["pid"], os.getpid())

    def test_a_different_workspace_takes_its_own_lock(self):
        other = self.comp.parent / "amongus-cde"
        other.mkdir()
        lock_ops.acquire_scrim_lock(self.comp)
        lock_ops.acquire_scrim_lock(other)
        self.assertNotEqual(lock_ops.scrim_lock_path(self.comp),
                            lock_ops.scrim_lock_path(other))


if __name__ == "__main__":
    unittest.main()


class TeardownSeesTheScrimLock(unittest.TestCase):
    """A live scrim is the range's only in-flight marker that outlives the dashboard's run
    store (live: run-f44496fd's destroy erased a range mid-event)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = mock.patch.dict(os.environ, {"HOME": tmp.name})
        home.start()
        self.addCleanup(home.stop)
        self.comp = Path(tmp.name) / "comp"
        self.comp.mkdir()

    def tearDown(self):
        for fh in lock_ops._LOCKS.values():
            fh.close()
        lock_ops._LOCKS.clear()

    def test_a_free_range_has_no_holder(self):
        self.assertIsNone(lock_ops.lock_holder(self.comp))

    def test_a_held_range_names_its_holder(self):
        lock_ops.acquire_scrim_lock(self.comp)
        holder = lock_ops.lock_holder(self.comp)
        self.assertIsInstance(holder, dict)
        self.assertEqual(holder["pid"], os.getpid())
        self.assertEqual(holder["comp"], str(self.comp.resolve()))

    def test_the_lock_is_released_when_the_scrim_exits(self):
        lock_ops.acquire_scrim_lock(self.comp)
        lock_ops._LOCKS.pop(str(lock_ops.scrim_lock_path(self.comp))).close()
        self.assertIsNone(lock_ops.lock_holder(self.comp))

    def test_teardown_engine_refuses_when_another_process_holds_scrim_lock(self):
        from types import SimpleNamespace
        from infra.ownership import Refusal
        from teardown.engine import TeardownEngine

        ctx = SimpleNamespace(comp_dir=self.comp, ownership=SimpleNamespace(run_id="run-1"))
        plan = SimpleNamespace(gates=[], steps=[])
        engine = TeardownEngine(ctx, log=lambda *a: None, journal=False)
        with mock.patch.object(lock_ops, "lock_holder",
                               return_value={"pid": os.getpid() + 99999, "started": "2026-12-02"}):
            with self.assertRaises(Refusal) as raised:
                engine.execute(plan)
            self.assertIn(str(os.getpid() + 99999), str(raised.exception))
        # In-process teardown from the owning scrim itself is permitted.
        with mock.patch.object(lock_ops, "lock_holder",
                               return_value={"pid": os.getpid(), "started": "2026-12-02"}):
            self.assertEqual(engine.execute(plan), [])


class RangeIdentityLock(unittest.TestCase):
    """A lock on the workspace path alone let two copies of ONE deployed range scrim at once:
    each copy has the same run id/engine/red01 but a different lock file (F-075)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = mock.patch.dict(os.environ, {"HOME": tmp.name})
        home.start()
        self.addCleanup(home.stop)
        self.root = Path(tmp.name)
        self.comp = self.root / "worktree-a" / "competitions" / "live-range"
        self.copy = self.root / "worktree-b" / "competitions" / "live-range"
        for comp in (self.comp, self.copy):
            comp.mkdir(parents=True)
            from estate import state as estate_state
            document = estate_state.EstateState.load(comp)
            document.absorb({"run_id": "run-abc12345", "comp_name": "live-range"})
            document.save()

    def tearDown(self):
        for fh in lock_ops._LOCKS.values():
            fh.close()
        lock_ops._LOCKS.clear()

    def test_a_copy_of_the_same_range_shares_the_identity_lock(self):
        lock_ops.acquire_scrim_lock(self.comp)
        # drop this process's idempotency cache so the copy opens fresh fds, as a second
        # scrim process would; the held fhs stay open (and locked) below.
        held = list(lock_ops._LOCKS.values())
        lock_ops._LOCKS.clear()
        try:
            with self.assertRaises(SystemExit) as raised:
                lock_ops.acquire_scrim_lock(self.copy)
        finally:
            for fh in lock_ops._LOCKS.values():
                fh.close()
            lock_ops._LOCKS.clear()
            for fh in held:
                fh.close()
        self.assertIn("RANGE", str(raised.exception))

    def test_the_identity_lock_keeps_the_path_lock_as_an_extra_guard(self):
        self.assertNotEqual(lock_ops.scrim_lock_path(self.comp),
                            lock_ops.scrim_lock_path(self.copy))
        self.assertEqual(lock_ops.range_lock_path(self.comp),
                         lock_ops.range_lock_path(self.copy))


class LiveEventGuard(unittest.TestCase):
    """--skip-deploy against a live event stops red, moves every inject window and destroys the
    range; the state document must refuse it unless the operator says so explicitly (F-075)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.comp = Path(tmp.name) / "competitions" / "live"
        self.comp.mkdir(parents=True)

    def _state(self, **flat):
        from estate import state as estate_state
        document = estate_state.EstateState.load(self.comp)
        document.absorb(flat)
        document.save()

    def test_an_armed_but_paused_range_is_the_scrims_own_starting_point(self):
        self._state(hold_start=True, seeded=True, engine_unpaused=False)
        lock_ops.refuse_live_event(self.comp)          # must not raise

    def test_a_live_event_is_refused_with_the_override_named(self):
        self._state(started=True, engine_unpaused=True)
        with self.assertRaises(SystemExit) as raised:
            lock_ops.refuse_live_event(self.comp)
        msg = str(raised.exception)
        self.assertIn("live", msg)
        self.assertIn("--allow-live-range", msg)

    def test_an_ended_event_is_refused(self):
        self._state(ended=True)
        with self.assertRaises(SystemExit):
            lock_ops.refuse_live_event(self.comp)

    def test_the_explicit_override_accepts_a_live_range(self):
        self._state(started=True, engine_unpaused=True)
        lock_ops.refuse_live_event(self.comp, allow=True)

    def test_a_resume_of_this_events_own_t0_is_allowed(self):
        from datetime import datetime, timezone
        t0 = datetime(2026, 12, 11, 19, 0, 0, tzinfo=timezone.utc)
        self._state(started=True, engine_unpaused=True,
                    t0=t0.strftime("%Y-%m-%dT%H:%M:%SZ"))
        lock_ops.refuse_live_event(self.comp, run_t0=t0.timestamp() + 20)
        with self.assertRaises(SystemExit):
            lock_ops.refuse_live_event(self.comp, run_t0=t0.timestamp() + 3600)

    def test_no_state_means_nothing_to_refuse(self):
        lock_ops.refuse_live_event(self.comp)


class EngineLockForNoDeployScrims(unittest.TestCase):

    def test_the_range_engine_lock_is_taken_with_its_recorded_vmid(self):
        from nakonops import nakon_lock_ops
        from estate import state as estate_state
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            document = estate_state.EstateState.load(comp)
            document.absorb({"run_id": "run-abc12345", "scoring_vm_id": 1234})
            document.save()
            with mock.patch.object(nakon_lock_ops, "acquire_engine_lock") as gate:
                lock_ops.acquire_range_engine_lock(comp)
            gate.assert_called_once_with(1234)

    def test_a_gcp_range_uses_the_platform_run_scope(self):
        from nakonops import nakon_lock_ops
        from estate import state as estate_state
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            document = estate_state.EstateState.load(comp)
            document.absorb({"platform": "gcp", "run_id": "run-abc12345",
                             "scoring_vm_id": 1234})
            document.save()
            with mock.patch.object(nakon_lock_ops, "acquire_engine_lock") as gate:
                lock_ops.acquire_range_engine_lock(comp)
            gate.assert_called_once_with(1234, scope="gcp-run-abc12345")
