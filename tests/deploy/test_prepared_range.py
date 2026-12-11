"""The prepared-range seam: a range is built and armed one stage, then reset whole.

Two properties are load-bearing and cheap to break:
  * no implant is on a box at the prepared restore point (`deploy_implants_now=False`),
  * a reset is range-atomic — boxes, red01 and the engine share one restored moment,
  * the event start arms the range before the clock, never after.
"""

import contextlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from quotient import lifecycle_ops  # noqa: E402
from redeploy import redeploy_reset_ops as ro  # noqa: E402
from redeploy.redeploy_context import RedeployContext  # noqa: E402

BOX = {"team_key": "team1", "vm_name": "team1-web01", "vmid": 2001, "node": "pve",
       "box": {"name": "web01"}}


def _rctx(comp, state, teams=None, boxes=None):
    return RedeployContext(comp_dir=comp, name="c", comp_name="c", node="pve",
                           teams=teams if teams is not None else {"team1": {"identifier": 152}},
                           boxes=boxes if boxes is not None else [{"name": "web01"}],
                           difficulty=None, state=state, state_path=None,
                           ctx={"scoring_engine_ip": "10.0.0.9", "ssh_key_path": "/k"})


class PreparedReset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.comp = Path(self.tmp.name)

    def test_it_rolls_every_vm_class_back_to_one_moment(self):
        state = {"scoring_vm_id": 1000, "node": "pve",
                 "red": {"red_ip": "10.0.0.241", "vmid": 1690, "node": "pve"},
                 "injects_created": True, "injects_fingerprint": "f",
                 "engine_unpaused": True, "started": True, "red_deployed": True}
        rctx = _rctx(self.comp, state)
        with mock.patch.object(ro, "list_snapshots", return_value={ro.SNAP_READY}), \
                mock.patch.object(ro, "rollback_snapshot") as rollback, \
                mock.patch.object(ro.pipeline_api, "wait_for_boxes_ssh"), \
                mock.patch.object(ro, "wait_for_http"), \
                mock.patch("red.tlaloc_ops.hold_unit") as hold, \
                mock.patch("red.sliver_ops.sliver_enabled", return_value=False), \
                mock.patch("prepared.fingerprint.check", return_value=[]) as check, \
                mock.patch.object(ro.estate_state, "write_flat"):
            done, _levels = ro.mode_prepared([BOX], rctx)
        self.assertEqual(sorted(c.args[1] for c in rollback.call_args_list),
                         [1000, 1690, 2001])
        self.assertEqual(done, [BOX])
        # The rollback reboots red01: the reset holds the loop itself instead of trusting
        # whatever enablement the restore point carries (a prepared range is an unarmed one).
        hold.assert_called_once_with("/k", "10.0.0.241")
        check.assert_called_once()
        # The rollback took the inject windows with it: start must recreate them at now.
        self.assertNotIn("injects_created", state)
        self.assertNotIn("injects_fingerprint", state)
        self.assertFalse(state["engine_unpaused"])
        self.assertTrue(state["red_staged"])
        self.assertNotIn("red_deployed", state)

    def _reset(self, diffs, sliver=False):
        state = {"scoring_vm_id": 1000, "node": "pve",
                 "red": {"red_ip": "10.0.0.241", "vmid": 1690, "node": "pve"}}
        rctx = _rctx(self.comp, state)
        with mock.patch.object(ro, "list_snapshots", return_value={ro.SNAP_READY}), \
                mock.patch.object(ro, "rollback_snapshot"), \
                mock.patch.object(ro.pipeline_api, "wait_for_boxes_ssh"), \
                mock.patch.object(ro, "wait_for_http"), \
                mock.patch("red.tlaloc_ops.hold_unit"), \
                mock.patch("red.tlaloc_ops.bring_up_listeners") as listen, \
                mock.patch("red.sliver_ops.sliver_enabled", return_value=sliver), \
                mock.patch("prepared.fingerprint.check", return_value=diffs):
            ro.mode_prepared([BOX], rctx)
        return listen

    def test_a_field_the_rollback_did_not_restore_refuses_the_reset(self):
        with self.assertRaises(SystemExit) as cm:
            self._reset([".red01.listeners.8888: at-snapshot='main' after-rollback='build:31338'"])
        self.assertIn("did not restore", str(cm.exception))

    def test_a_c2_range_gets_its_listeners_reconciled_before_being_measured(self):
        self._reset([], sliver=True).assert_called_once_with("/k", "10.0.0.241")

    def test_the_reset_leaves_the_engine_rules_to_the_arm(self):
        # The restore point carries the range-red-firewall script and its enabled timer, so the
        # kernel chains come back from the timer, not from the reset — a reset that installed
        # them too would hide a broken timer behind its own work.
        with mock.patch("red.tlaloc_ops.install_red_rules") as rules:
            self._reset([])
        rules.assert_not_called()

    def test_a_range_with_no_reference_refuses_the_reset(self):
        with self.assertRaises(SystemExit) as cm:
            self._reset(["reference: no prepared-point reference exists for this range, so "
                         "the rollback cannot be verified"])
        self.assertIn("cannot be verified", str(cm.exception))

    def test_a_partial_selection_is_refused(self):
        rctx = _rctx(self.comp, {}, teams={"team1": {}, "team2": {}})
        with mock.patch.object(ro, "list_snapshots", return_value={ro.SNAP_READY}):
            with self.assertRaises(SystemExit) as cm:
                ro.mode_prepared([BOX], rctx)
        self.assertIn("WHOLE range", str(cm.exception))

    def test_a_range_without_prepared_points_is_refused_by_name(self):
        rctx = _rctx(self.comp, {})
        with mock.patch.object(ro, "list_snapshots", return_value=set()):
            with self.assertRaises(SystemExit) as cm:
                ro.mode_prepared([BOX], rctx)
        self.assertIn("team1-web01", str(cm.exception))


class StartArmsTheRange(unittest.TestCase):
    def _start(self, state, order):
        args = SimpleNamespace(engine_ip="10.0.0.9", scoring_password=None)

        class Session:
            def post(self, url, json=None, timeout=None):
                order.append("unpause" if "pause" in url else "clock")
                return SimpleNamespace(status_code=200,
                                       raise_for_status=lambda: None)

        # A real (temp) comp dir: the state writer fails closed on an unopenable lock path.
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(lifecycle_ops, "load_state", return_value=state), \
                mock.patch.object(lifecycle_ops, "login", return_value=Session()), \
                mock.patch.object(lifecycle_ops, "engine_status",
                                  return_value={"competition_started": False,
                                                "running": False}), \
                mock.patch.object(lifecycle_ops, "load_injects", return_value=[]), \
                mock.patch.object(lifecycle_ops, "release_held_red", return_value=0), \
                mock.patch.object(lifecycle_ops.estate_state, "EstateState") as doc, \
                mock.patch("estate.config.ssh_key_path", return_value="/k"), \
                mock.patch("red.tlaloc_ops.deploy_implants",
                           side_effect=lambda *a, **k: order.append("implants")
                           or {"red_ip": "10.0.0.242"}):
            lifecycle_ops.cmd_start(args, Path(tmp))
        return doc

    def test_implants_deploy_before_the_clock(self):
        state = {"red_staged": True, "red": {"red_ip": "10.0.0.242"},
                 "scoring_password": "pw"}
        order = []
        doc = self._start(state, order)
        self.assertEqual(order[0], "implants")
        self.assertIn("clock", order)
        self.assertTrue(state["red_deployed"])
        self.assertNotIn("red_staged", state)
        self.assertGreaterEqual(doc.load.call_count, 1)

    def test_an_armed_range_is_not_re_armed(self):
        state = {"red_deployed": True, "red": {"red_ip": "10.0.0.242"},
                 "scoring_password": "pw"}
        order = []
        self._start(state, order)
        self.assertNotIn("implants", order)


class Phase8PreparedPoint(unittest.TestCase):
    def test_it_snapshots_the_whole_range_before_arming(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from _deploy_patch import dpatch
        from deploy_lib.phases import seed as dl_seed

        order = []

        class Ctx:
            from_phase, comp_dir, scoring_ip = 1, Path("/nonexistent"), "10.0.0.9"
            teams, admin_password, injects = {}, "a", []
            boxes, box_creds = [], {}   # falsy: the event.conf drift branch is not under test
            all_targets = [{"vm_name": "team1-web01", "vmid": 2001, "node": "pve",
                            "box": {"name": "web01", "template": "base-debian13-lite"}}]
            engine_vmid, node, ssh_key = 1000, "pve", "/k"
            state = {"seeded": False,
                     "red": {"red_ip": "10.0.0.242", "vmid": 1690, "node": "pve"}}

            def save_state(self):
                pass

        def note(name, value=None):
            def _f(*a, **k):
                order.append(name)
                return value
            return _f

        # snap_prepared pairs each target with its result and re-raises a failed snapshot,
        # so run_concurrent's mock owes it one non-error result per target.
        with dpatch("wait_for_http"), dpatch("engine_paused", return_value=False), \
                dpatch("timed", side_effect=lambda *a, **k: contextlib.nullcontext()), \
                dpatch("seed_teams", side_effect=note("seed")), \
                dpatch("start_competition_clock"), \
                dpatch("unpause_engine", side_effect=note("unpause")), \
                dpatch("snap_engine", side_effect=note("snap_engine")), \
                dpatch("snap_red", side_effect=note("snap_red")), \
                dpatch("run_concurrent",
                       side_effect=lambda tgts, *a, **k: order.append("snap_boxes") or [None] * len(tgts)), \
                dpatch("list_snapshots", return_value=set()), \
                dpatch("record_fingerprint", side_effect=note("fingerprint")), \
                dpatch("deploy_portal", side_effect=note("portal")), \
                mock.patch("red.tlaloc_ops.deploy_implants",
                           side_effect=note("arm", {"red_ip": "10.0.0.242"})), \
                mock.patch("red.tlaloc_ops.start_director", side_effect=note("loop")):
            dl_seed.phase8_seed(Ctx())

        # The portal must already exist when the points are taken: a reset restores what
        # the deploy left, and a portal deployed after the snapshot is absent after a reset.
        self.assertLess(order.index("portal"), order.index("snap_engine"))
        # One prepared moment for every VM class, then arming, then red attacks.
        self.assertLess(order.index("snap_boxes"), order.index("arm"))
        self.assertLess(order.index("snap_red"), order.index("arm"))
        self.assertLess(order.index("snap_engine"), order.index("arm"))
        # The reading of the range is taken with the points it describes, never after arming.
        for name in ("snap_boxes", "snap_red", "snap_engine"):
            self.assertLess(order.index(name), order.index("fingerprint"))
        self.assertLess(order.index("fingerprint"), order.index("arm"))
        self.assertEqual(order[-2:], ["arm", "loop"])


class RestorePointIsFingerprinted(unittest.TestCase):
    """The snapshots alone do not prove a reset: the reading of the range at that moment does."""

    def setUp(self):
        from prepared import fingerprint
        self.ref = fingerprint.REFERENCE

    def _snap(self, comp):
        from deploy_lib.phases import _snapshots
        ctx = SimpleNamespace(comp_dir=comp, node="pve", all_targets=[], state={},
                              engine_vmid=1000)
        # the listing is the PROVIDER's (a pve snapshot listing was the gcp 500)
        from providers.proxmox import pipeline as pve
        with mock.patch.object(pve, "restore_points_list", return_value={"tz-ready"}), \
                mock.patch.object(_snapshots, "record_fingerprint") as rec:
            _snapshots.snap_prepared(ctx)
        return rec

    def test_the_deploy_records_the_point(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._snap(Path(tmp.name)).assert_called_once_with(Path(tmp.name))

    def test_a_resume_keeps_the_reading_taken_by_the_attempt_that_made_the_point(self):
        # tz-ready is taken once, by whoever took it: re-reading the range after a resume would
        # fingerprint a disk an earlier attempt already armed.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        (Path(tmp.name) / self.ref).write_text("{}")
        self._snap(Path(tmp.name)).assert_not_called()


if __name__ == "__main__":
    unittest.main()


class EngineRulesSettle(unittest.TestCase):
    """The reset's claim is the whole rule set; the engine's filter chains return before nat."""

    REF = {"engine": {"rules": [
        "-A FORWARD -j RANGE-RED-FWD",
        "-A RANGE-RED-DNAT -d 192.168.152.1/32 -p tcp -m tcp --dport 8888 "
        "-j DNAT --to-destination 10.200.0.10:8888"]}}

    def test_it_waits_for_the_reference_set_not_just_a_non_empty_one(self):
        from prepared import fingerprint
        partial = {"rules": ["-A FORWARD -j RANGE-RED-FWD"]}      # Docker has wiped nat
        with mock.patch.object(fingerprint, "_engine",
                               side_effect=[partial, self.REF["engine"]]), \
                mock.patch.object(fingerprint.time, "sleep"):
            got = fingerprint._settle({"any": "spec"}, self.REF)
        self.assertEqual(got["rules"], self.REF["engine"]["rules"])

    def test_it_gives_up_and_lets_the_comparison_report_the_delta(self):
        from prepared import fingerprint
        with mock.patch.object(fingerprint, "_engine", return_value={"rules": []}), \
                mock.patch.object(fingerprint.time, "sleep"):
            got = fingerprint._settle({"any": "spec"}, self.REF, timeout=0.05)
        self.assertEqual(got["rules"], [])


class GcpPreparedReset(unittest.TestCase):
    """A gcp range resets through the provider: a machine image restores by recreating the
    instance, and the platform's instance stems are not the role words."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.comp = Path(self.tmp.name)

    def _rctx(self, comp_dir):
        return SimpleNamespace(state={"platform": "gcp", "run_id": "run-abc",
                                      "red": {"vmid": 1690}, "scoring_vm_id": 1000},
                               comp_dir=comp_dir, node="us-central1-a")

    def test_points_and_rollback_come_from_the_provider(self):
        from redeploy import redeploy_reset_ops as ro
        points, rolls = [], []

        class Impl:
            @staticmethod
            def restore_points_list(ctx, target):
                points.append(target["vm_name"])
                return {"tz-ready"}

            @staticmethod
            def restore_point_rollback(ctx, target, name):
                rolls.append((target["vm_name"], name))

        with mock.patch.object(ro.providers, "resolve", return_value=Impl):
            rctx = self._rctx(Path("/tmp/does-not-matter"))
            self.assertIn("tz-ready", ro._points(rctx, {"vm_name": "team1-web01", "vmid": 1010}))
            ro._rollback(rctx, {"vm_name": "team1-web01", "vmid": 1010}, "tz-ready")
        self.assertEqual(points, ["team1-web01"])
        self.assertEqual(rolls, [("team1-web01", "tz-ready")])

    def test_a_gcp_range_names_the_platform_stems_in_its_missing_list(self):
        # "red01"/"engine" are roles, not gcp machine names: the listing would never match.
        state = {"platform": "gcp", "scoring_vm_id": 1000, "node": "us-central1-a",
                 "red": {"vmid": 1690}}
        rctx = _rctx(self.comp, state)
        rctx.node = "us-central1-a"
        with mock.patch.object(ro, "_points", return_value=set()):
            with self.assertRaises(SystemExit) as cm:
                ro.mode_prepared([BOX], rctx)
        self.assertIn("quotient-engine", str(cm.exception))
        self.assertIn("tlaloc-red01", str(cm.exception))


class SnapshotAddressRefresh(unittest.TestCase):
    """A gcp prepared point stops the machine; this project re-assigns its ephemeral address,
    and the rest of the deploy dials what it recorded (live 2026-11-29: phase 8 timed out)."""

    def _snap(self, phase, ctx, ip, target_check=None):
        from deploy_lib.phases import _snapshots
        impl = SimpleNamespace(restore_point_create=lambda *a, **k: True,
                               public_ip=lambda _ctx, _t: ip)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(_snapshots.providers, "of_ctx", return_value=impl), \
                mock.patch.object(_snapshots.providers, "platform_of_ctx", return_value="gcp"), \
                mock.patch("common.ssh_ops.wait_for_http", return_value=True), \
                mock.patch.object(_snapshots, "timed",
                                  side_effect=lambda *a, **k: contextlib.nullcontext()):
            ctx.comp_dir = Path(tmp)
            phase(ctx)
        return ctx

    def test_the_engines_snapshot_re_records_the_address_it_moved(self):
        from deploy_lib.phases import _snapshots
        ctx = SimpleNamespace(engine_vmid=1000, node="us-central1-a",
                              scoring_ip="136.1.1.1", engine_mgmt_ip="136.1.1.1",
                              state={"engine_mgmt_ip": "136.1.1.1"},
                              tf_ctx={"scoring_engine_ip": "136.1.1.1"},
                              save_state=lambda: None)
        self._snap(_snapshots.snap_engine, ctx, "34.9.9.9")
        self.assertEqual(ctx.scoring_ip, "34.9.9.9")
        self.assertEqual(ctx.state["engine_mgmt_ip"], "34.9.9.9")
        self.assertEqual(ctx.tf_ctx["scoring_engine_ip"], "34.9.9.9")

    def test_red01s_snapshot_re_records_its_own_address(self):
        from deploy_lib.phases import _snapshots
        red = {"vmid": 1660, "node": "us-central1-a", "ip": "35.1.1.1",
               "red_ip": "35.1.1.1", "c2": {"box": "35.1.1.1"}}
        ctx = SimpleNamespace(state={"red": red}, save_state=lambda: None)
        self._snap(lambda c: _snapshots.snap_red(c, red), ctx, "34.8.8.8")
        self.assertEqual(red["red_ip"], "34.8.8.8")
        self.assertEqual(red["c2"]["box"], "34.8.8.8")
