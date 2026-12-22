"""Lifecycle transitions are ordered and proven, not assumed (F-045/F-050).

Offline: the HTTP layer is a fake session, red's SSH helpers are mocked, the comp dir is a
tmpdir state document. What is pinned:
  * freeze/end stop red FIRST and a failed hold aborts the transition instead of warning;
  * `ended` is recorded only after the hold is proven, and a re-run retries the hold even
    when Quotient 400s the pause POST as "already paused";
  * resume refuses a finished event;
  * injects anchor at the recorded T0, not at the re-run's wall clock.
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from estate import state as estate_state  # noqa: E402
from quotient import lifecycle_ops as ops  # noqa: E402

BASE = "http://10.0.0.9"


class Resp:
    def __init__(self, status=200, payload=None):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class Session:
    def __init__(self, engine=None, order=None):
        self.engine = engine or {"competition_started": True, "running": True}
        self.order = order if order is not None else []

    def post(self, url, json=None, timeout=None):
        if url.endswith("/api/login"):
            return Resp(200, {"ok": True})
        if url.endswith("/api/engine/pause"):
            self.order.append("pause")
            return Resp(200)
        self.order.append("clock")
        return Resp(200, {"status": "success"})

    def get(self, url, timeout=None):
        if url.endswith("/api/engine"):
            return Resp(200, dict(self.engine))
        return Resp(200, [])


def _args():
    return SimpleNamespace(engine_ip=BASE, scoring_password=None)


def _comp(tmp, state, injects=()):
    comp = Path(tmp)
    estate_state.write_flat(comp, {"scoring_password": "pw", **state})
    for i, inj in enumerate(injects):
        sub = comp / "injects" / f"i{i}"
        sub.mkdir(parents=True)
        (sub / "inject.json").write_text(json.dumps(inj))
    return comp


def _hold(order, fails=False):
    def fake_hold(key, red_ip):
        order.append("red")
        if fails:
            raise RuntimeError("ssh to red01 down")
        return {"ok": True}

    return fake_hold


class FreezeStopsRedFirst(unittest.TestCase):
    def _freeze(self, hold_fails=False):
        order = []
        session = Session(order=order)
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp, {"red": {"red_ip": "10.0.0.242"}, "engine_unpaused": True})
            with mock.patch.object(ops, "login", return_value=session), \
                    mock.patch("estate.config.ssh_key_path", return_value="/k"), \
                    mock.patch("red.tlaloc_ops.hold_unit",
                               side_effect=_hold(order, hold_fails)):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = ops.cmd_freeze(_args(), comp, pause=True)
            return rc, order, estate_state.load_flat(comp)

    def test_freeze_holds_red_before_it_freezes_the_engine(self):
        rc, order, state = self._freeze()
        self.assertEqual(rc, 0)
        self.assertEqual(order, ["red", "pause"])
        self.assertTrue(state["red_loop_held"])
        self.assertFalse(state["engine_unpaused"])
        self.assertNotIn("red_hold_failed", state)

    def test_a_failed_hold_aborts_the_freeze_and_is_recorded(self):
        rc, order, state = self._freeze(hold_fails=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("pause", order)        # the engine was left scoring, not frozen blind
        self.assertTrue(state["engine_unpaused"])
        self.assertFalse(state["red_loop_held"])
        self.assertIn("ssh to red01 down", state["red_hold_failed"])

    def test_a_failed_c3rberus_stop_also_aborts_the_freeze(self):
        order = []
        session = Session(order=order)
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp, {"red": {"red_ip": "10.0.0.242"}, "engine_unpaused": True})
            with mock.patch.object(ops, "login", return_value=session), \
                    mock.patch("estate.config.ssh_key_path", return_value="/k"), \
                    mock.patch("red.tlaloc_ops.hold_unit", side_effect=_hold(order)), \
                    mock.patch("red.c3rberus_ops.selected", return_value=True), \
                    mock.patch("red.c3rberus_ops.end", side_effect=RuntimeError("c3 down")):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = ops.cmd_freeze(_args(), comp, pause=True)
            state = estate_state.load_flat(comp)
        self.assertEqual(rc, 1)
        self.assertNotIn("pause", order)
        self.assertIn("c3 down", state["red_hold_failed"])


class EndRequiresTheHold(unittest.TestCase):
    def _end(self, hold_fails=False, end_event_rc=0, engine=None):
        order = []
        session = Session(engine=engine or {"running": False}, order=order)
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp, {"red": {"red_ip": "10.0.0.242"}, "engine_unpaused": True})
            with mock.patch.object(ops, "login", return_value=session), \
                    mock.patch.object(ops, "end_event", return_value=end_event_rc) as end, \
                    mock.patch("estate.config.ssh_key_path", return_value="/k"), \
                    mock.patch("red.tlaloc_ops.hold_unit",
                               side_effect=_hold(order, hold_fails)):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = ops.cmd_end(_args(), comp)
            return rc, order, estate_state.load_flat(comp), end, session

    def test_end_does_not_record_ended_when_the_hold_fails(self):
        rc, order, state, end, _session = self._end(hold_fails=True)
        self.assertEqual(rc, 1)
        self.assertFalse(state.get("ended"))
        self.assertIn("ssh to red01 down", state["red_hold_failed"])
        end.assert_not_called()                 # the clock is not frozen under attacking red

    def test_end_records_ended_only_after_holding_red(self):
        rc, order, state, end, _session = self._end()
        self.assertEqual(rc, 0)
        self.assertTrue(state["ended"])
        self.assertFalse(state["engine_unpaused"])
        end.assert_called_once()

    def test_a_rerun_retries_the_hold_when_the_engine_is_already_paused(self):
        # The first end died before the pause was recorded; Quotient now 400s the stale pause
        # POST (end_event returns 1) but the live GET proves the engine is already paused.
        rc, order, state, _end_event, _session = self._end(
            end_event_rc=1, engine={"running": False})
        self.assertEqual(rc, 0)
        self.assertEqual(order, ["red"])        # the hold was retried, not skipped
        self.assertTrue(state["ended"])
        self.assertTrue(state["red_loop_held"])

    def test_end_fails_loudly_while_the_engine_still_scores(self):
        rc, _order, state, _end_event, _session = self._end(
            end_event_rc=1, engine={"running": True})
        self.assertEqual(rc, 1)
        self.assertFalse(state.get("ended"))


class ResumeRefusesFinishedEvent(unittest.TestCase):
    def test_resume_after_end_refuses_before_touching_the_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp, {"ended": True})
            with mock.patch.object(ops, "login") as login, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                rc = ops.cmd_freeze(_args(), comp, pause=False)
        self.assertEqual(rc, 1)
        login.assert_not_called()
        self.assertIn("ended", out.getvalue())


class StartRecordsT0(unittest.TestCase):
    def test_the_clock_start_records_t0_and_a_rerun_reuses_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp, {})
            with mock.patch.object(ops, "utc_now_rfc3339",
                                   return_value="2030-01-01T00:00:00Z"), \
                    mock.patch.object(ops, "login",
                                      return_value=Session(engine={
                                          "competition_started": False, "running": False})), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ops.cmd_start(_args(), comp), 0)
                self.assertEqual(estate_state.load_flat(comp)["t0"],
                                 "2030-01-01T00:00:00Z")
            # A re-run against an engine whose clock already started keeps that anchor.
            with mock.patch.object(ops, "utc_now_rfc3339",
                                   return_value="2031-02-02T00:00:00Z"), \
                    mock.patch.object(ops, "login",
                                      return_value=Session(engine={
                                          "competition_started": True, "running": True})), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ops.cmd_start(_args(), comp), 0)
                self.assertEqual(estate_state.load_flat(comp)["t0"],
                                 "2030-01-01T00:00:00Z")

    def test_created_injects_anchor_at_the_recorded_t0(self):
        captured = {}
        injects = [{"title": "Inject one", "open_offset_min": 5,
                    "due_offset_min": 60, "close_offset_min": 90}]
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp, {"t0": "2026-12-01T10:00:00Z"}, injects=injects)
            with mock.patch.object(ops, "login", return_value=Session()), \
                    mock.patch.object(ops, "create_injects",
                                      side_effect=lambda *a, **kw: captured.update(
                                          injects=a[2]) or (1, [])), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ops.cmd_start(_args(), comp), 0)
        created = captured["injects"][0]
        self.assertEqual(created["open_time"], "2026-12-01T10:05:00Z")
        self.assertEqual(created["due_time"], "2026-12-01T11:00:00Z")
        self.assertEqual(created["close_time"], "2026-12-01T11:30:00Z")


class InjectAnchorHelper(unittest.TestCase):
    def test_offsets_resolve_from_the_anchor(self):
        injects = [{"title": "i", "open_offset_min": 0, "due_offset_min": 30,
                    "close_offset_min": 45}]
        ops.resolve_inject_times_at(injects, "2026-12-01T10:00:00Z")
        self.assertEqual(injects[0]["open_time"], "2026-12-01T10:00:00Z")
        self.assertEqual(injects[0]["due_time"], "2026-12-01T10:30:00Z")
        self.assertEqual(injects[0]["close_time"], "2026-12-01T10:45:00Z")

    def test_an_unrecorded_t0_falls_back_to_now(self):
        injects = [{"title": "i", "open_offset_min": 0, "due_offset_min": 30,
                    "close_offset_min": 45}]
        before = datetime.now(timezone.utc) - timedelta(minutes=1)
        ops.resolve_inject_times_at(injects, None)
        opened = datetime.strptime(injects[0]["open_time"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
        self.assertGreaterEqual(opened, before)


class EndPausesEveryVM(unittest.TestCase):
    def test_a_failed_vm_pause_is_retried_without_an_engine_login(self):
        session = Session(engine={"running": False})
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp, {"run_id": "run-abc12345", "engine_unpaused": True})
            with mock.patch.object(ops, "login", return_value=session) as login, \
                    mock.patch.object(ops, "end_event", return_value=0) as end, \
                    mock.patch.object(ops, "_pause_all_vms",
                                      side_effect=[RuntimeError("api down"), []]) as pause:
                with contextlib.redirect_stdout(io.StringIO()):
                    first = ops.cmd_end(_args(), comp)
                    second = ops.cmd_end(_args(), comp)
            state = estate_state.load_flat(comp)
        self.assertEqual((first, second), (1, 0))
        self.assertEqual(login.call_count, 1)
        self.assertEqual(end.call_count, 1)
        self.assertEqual(pause.call_count, 2)
        self.assertTrue(state["ended"])
        self.assertNotIn("ending", state)

    def test_resume_refuses_an_unfinished_vm_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp, {"ending": True})
            with mock.patch.object(ops, "login") as login, \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = ops.cmd_freeze(_args(), comp, pause=False)
        self.assertEqual(rc, 1)
        login.assert_not_called()


if __name__ == "__main__":
    unittest.main()
