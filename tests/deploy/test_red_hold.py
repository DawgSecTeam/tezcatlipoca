"""A4 — a held range sleeps; nothing attacks before the event.

run-14ac7f14 deployed --hold-start at 17:06 and tlaloc began cycling immediately,
uninstalling the Universal Forwarders provisioned minutes earlier. Now: phase 7 leaves
the loop HELD (marker in state), competition-ops start releases it, and scrim's
telemetry.ensure.sh hook runs only while the red director is stopped."""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))

from deploy_lib.phases import final  # noqa: E402
from quotient import lifecycle_ops  # noqa: E402
from scrim import telemetry_ensure  # noqa: E402


def _ctx(tmp, hold):
    state = {"hold_start": hold} if hold else {}
    return SimpleNamespace(state=state, save_state=lambda: None,
                           comp_dir=Path(tmp), ssh_key="/k")


class HoldKeepsRedSleeping(unittest.TestCase):
    def test_held_deploy_defers_arming_and_the_loop(self):
        # A held range is prepared, not armed: no implant is on a box, so nothing is
        # compromised and competition-ops.py start is what deploys them.
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, hold=True)
            with mock.patch("red.tlaloc_ops.deploy_implants") as di, \
                 mock.patch("red.tlaloc_ops.start_director") as sd:
                final.begin_red_after_delivery(ctx, {"red_ip": "10.0.0.242"})
            di.assert_not_called()
            sd.assert_not_called()
            self.assertTrue(ctx.state["red_loop_held"])

    def test_unheld_deploy_arms_then_starts_the_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, hold=False)
            order = []
            with mock.patch("red.tlaloc_ops.deploy_implants",
                            side_effect=lambda *a, **k: order.append("implants")), \
                 mock.patch("red.tlaloc_ops.start_director",
                            side_effect=lambda *a: order.append("loop")):
                final.begin_red_after_delivery(ctx, {"red_ip": "10.0.0.242"})
            self.assertEqual(order, ["implants", "loop"])
            self.assertTrue(ctx.state["red_deployed"])
            self.assertNotIn("red_loop_held", ctx.state)

    def test_no_red_summary_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _ctx(tmp, hold=True)
            final.begin_red_after_delivery(ctx, None)
            self.assertNotIn("red_loop_held", ctx.state)


class ReleaseOnStart(unittest.TestCase):
    def test_release_starts_director_and_clears_marker(self):
        state = {"red_loop_held": True, "red": {"red_ip": "10.0.0.242"}}
        with mock.patch("red.tlaloc_ops.start_director") as sd, \
             mock.patch("red.tlaloc_ops.unit_active", return_value=False), \
             mock.patch("estate.config.ssh_key_path", return_value="/k"):
            rc = lifecycle_ops.release_held_red(state)
        self.assertEqual(rc, 0)
        sd.assert_called_once_with("/k", "10.0.0.242")
        self.assertFalse(state["red_loop_held"])

    def test_a_live_unit_is_already_released_whatever_the_marker_says(self):
        # A crash between systemctl start and the state write leaves the marker set; the live
        # unit is the evidence, so no second start is attempted.
        state = {"red_loop_held": True, "red": {"red_ip": "10.0.0.242"}}
        with mock.patch("red.tlaloc_ops.start_director") as sd, \
             mock.patch("red.tlaloc_ops.unit_active", return_value=True), \
             mock.patch("estate.config.ssh_key_path", return_value="/k"):
            rc = lifecycle_ops.release_held_red(state)
        self.assertEqual(rc, 0)
        sd.assert_not_called()
        self.assertFalse(state["red_loop_held"])

    def test_an_inactive_unit_is_started_from_the_marker(self):
        state = {"red_loop_held": True, "red": {"red_ip": "10.0.0.242"}}
        with mock.patch("red.tlaloc_ops.start_director") as sd, \
             mock.patch("red.tlaloc_ops.unit_active", return_value=False), \
             mock.patch("estate.config.ssh_key_path", return_value="/k"):
            rc = lifecycle_ops.release_held_red(state)
        self.assertEqual(rc, 0)
        sd.assert_called_once()

    def test_a_deployed_but_stopped_red_is_re_armed_without_the_marker(self):
        # The hold marker is state, and state can be lost; a resume/start over a deployed red
        # that is not live means red must be started (a quiet red is not a resumed event).
        state = {"red_deployed": True, "red": {"red_ip": "10.0.0.242"}}
        with mock.patch("red.tlaloc_ops.start_director") as sd, \
             mock.patch("red.tlaloc_ops.unit_active", return_value=False), \
             mock.patch("estate.config.ssh_key_path", return_value="/k"):
            rc = lifecycle_ops.release_held_red(state)
        self.assertEqual(rc, 0)
        sd.assert_called_once()

    def test_no_marker_is_a_no_op(self):
        state = {}
        with mock.patch("red.tlaloc_ops.start_director") as sd:
            self.assertEqual(lifecycle_ops.release_held_red(state), 0)
        sd.assert_not_called()

    def test_an_unreadable_unit_state_refuses_to_claim_a_release(self):
        state = {"red_loop_held": True, "red": {"red_ip": "10.0.0.242"}}
        with mock.patch("red.tlaloc_ops.start_director") as sd, \
             mock.patch("red.tlaloc_ops.unit_active", side_effect=OSError("ssh down")), \
             mock.patch("estate.config.ssh_key_path", return_value="/k"):
            rc = lifecycle_ops.release_held_red(state)
        self.assertEqual(rc, 1)
        sd.assert_not_called()

    def test_failure_to_release_returns_rc1_for_the_operator(self):
        state = {"red_loop_held": True}          # no red_ip — can't dial
        with mock.patch("red.tlaloc_ops.start_director"):
            rc = lifecycle_ops.release_held_red(state)
        self.assertEqual(rc, 1)
        self.assertTrue(state["red_loop_held"])  # marker stays: fix state and re-start

    def test_a_failed_start_is_recorded_in_state(self):
        state = {"red_loop_held": True, "red": {"red_ip": "10.0.0.242"}}
        with mock.patch("red.tlaloc_ops.start_director",
                        side_effect=RuntimeError("not active")), \
             mock.patch("red.tlaloc_ops.unit_active", return_value=False), \
             mock.patch("estate.config.ssh_key_path", return_value="/k"):
            rc = lifecycle_ops.release_held_red(state)
        self.assertEqual(rc, 1)
        self.assertTrue(state["red_loop_held"])
        self.assertIn("not active", state["red_hold_failed"])


class LiveUnitDecidesTheHold(unittest.TestCase):
    """A hold that only ran `systemctl stop` is not a hold; the unit is asked afterwards."""

    def test_hold_is_verified_in_the_same_ssh_call(self):
        seen = {}

        def fake_ssh(key, ip, remote, **kw):
            seen["remote"] = remote
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        from red import tlaloc_ops as to
        with mock.patch.object(to, "_ssh_run", fake_ssh):
            to.hold_unit("/k", "10.0.0.241")
        self.assertIn("systemctl stop tlaloc.service", seen["remote"])
        self.assertIn("systemctl disable tlaloc.service", seen["remote"])
        self.assertIn("systemctl is-active tlaloc.service", seen["remote"])

    def test_a_surviving_unit_makes_the_hold_fail(self):
        from red import tlaloc_ops as to
        with mock.patch.object(to, "_ssh_run",
                               return_value=SimpleNamespace(returncode=1, stdout="",
                                                            stderr="active")):
            with self.assertRaises(RuntimeError) as cm:
                to.hold_unit("/k", "10.0.0.241")
        self.assertIn("still active or not stopped", str(cm.exception))

    def test_install_disabled_stops_a_running_loop(self):
        from red import tlaloc_ops as to
        seen = {}

        def fake_ssh(key, ip, remote, **kw):
            seen["remote"] = remote
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(to, "_ssh_run", fake_ssh):
            to.install_unit("/k", "10.0.0.241", enable=False)
        self.assertIn("systemctl disable tlaloc.service", seen["remote"])
        self.assertIn("systemctl stop tlaloc.service", seen["remote"])
        self.assertIn("is-active --quiet tlaloc.service", seen["remote"])

    def test_install_disabled_fails_when_the_loop_survives(self):
        from red import tlaloc_ops as to
        with mock.patch.object(to, "_ssh_run",
                               return_value=SimpleNamespace(returncode=1, stdout="",
                                                            stderr="active")):
            with self.assertRaises(RuntimeError):
                to.install_unit("/k", "10.0.0.241", enable=False)


class EnsureHook(unittest.TestCase):
    def _args(self, tmp):
        return SimpleNamespace(run_dir=str(tmp))

    def test_undeclared_comp_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(telemetry_ensure.run_if_declared(self._args(tmp), Path(tmp)))

    def test_declared_script_runs_with_comp_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp)
            (comp / "telemetry.ensure.sh").write_text("#!/bin/bash\ntrue\n")
            seen = {}

            def fake_run(cmd, cwd=None, env=None, timeout=None, check=True, tail=None):
                seen["cmd"], seen["env"] = cmd, env
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            with mock.patch("scrim.telemetry_ensure.procs.run", fake_run):
                telemetry_ensure.run_if_declared(self._args(tmp), comp)
            self.assertEqual(seen["env"]["TEZ_COMP_DIR"], str(comp))
            self.assertEqual(seen["cmd"][0], "bash")

    def test_failing_script_refuses_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp)
            (comp / "telemetry.ensure.sh").write_text("#!/bin/bash\nfalse\n")
            with mock.patch("scrim.telemetry_ensure.procs.run",
                            return_value=SimpleNamespace(returncode=3, stdout="", stderr="boom")):
                with self.assertRaises(RuntimeError):
                    telemetry_ensure.run_if_declared(self._args(tmp), comp)


if __name__ == "__main__":
    unittest.main()
