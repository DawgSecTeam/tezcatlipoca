"""Freeze requires the COMPLETE gate set (F-004/F-026): a default-flag verify over a DOWN
scoreboard, or one that skipped a flag-dependent probe (strict services, red identity/team
reachability, packet credentials), must refuse to write a freeze record and must NAME the gate
that did not run. A "did not run" refusal is distinct from a gate FAIL (exit 3 vs 1), and a
fully passing freeze-grade run still freezes. Offline; git state and the gate run are patched."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from engine.template_freeze import frozen_state, save_template_hashes  # noqa: E402

import verifier.cli as v_cli  # noqa: E402
import verifier.freeze as v_freeze  # noqa: E402
import verifier.model as v_model  # noqa: E402


# The gates a plain verify may opt out of — a freeze must never accept their absence.
FREEZE_GATES = ("services(strict)", "red_identity", "red_teams")


def _passing(extra=()):
    return [v_model.gate_pass(name) for name in FREEZE_GATES + tuple(extra)]


def _comp_dir(packet=False):
    tmp = tempfile.TemporaryDirectory()
    comp = Path(tmp.name)
    save_template_hashes(comp, engine={"hash": "e1"}, golden={"web01": {"hash": "g1"}})
    (comp / "nakon-config.json").write_text(json.dumps({"machines": []}))
    if packet:
        (comp / "Compfile").write_text("name packet-comp\npacket_source packet.yaml\n")
    return tmp, comp


def _run_freeze(comp, results, coverage=True, dirty=()):
    out = io.StringIO()
    with patch.object(v_freeze, "git_dirty_lines", return_value=list(dirty)), \
         patch("engine.template_freeze.git_commit_info",
               return_value={"commit": "c" * 40, "dirty": False}), \
         contextlib.redirect_stdout(out):
        outcome = v_freeze.do_freeze(comp, results, coverage)
    return outcome, out.getvalue()


class DefaultVerifyDoesNotFreeze(unittest.TestCase):
    def test_down_scoreboard_with_default_flags_refuses_and_names_strict_services(self):
        # The F-004 shape: with default flags the services gate is informational, so a fully
        # DOWN scoreboard still "passes" the run — it must not produce a freeze record.
        tmp, comp = _comp_dir()
        self.addCleanup(tmp.cleanup)
        results = [v_model.gate_pass("logins"),
                   v_model.gate_fail("services", gating=False, label="services"),
                   v_model.gate_pass("isolation"),
                   v_model.gate_pass("plant_coverage")]
        outcome, out = _run_freeze(comp, results)
        self.assertEqual(outcome, v_freeze.INCOMPLETE)
        self.assertIn("FREEZE refused", out)
        self.assertIn("gate(s) did not run", out)
        self.assertIn("services(strict)", out)
        self.assertIn("--strict-services", out)
        self.assertIsNone(frozen_state(comp))


class FreezeRequiresRedProbe(unittest.TestCase):
    def test_absent_red_identity_refuses_and_names_it(self):
        tmp, comp = _comp_dir()
        self.addCleanup(tmp.cleanup)
        results = [v_model.gate_pass("services(strict)"), v_model.gate_pass("red_teams")]
        outcome, out = _run_freeze(comp, results)
        self.assertEqual(outcome, v_freeze.INCOMPLETE)
        self.assertIn("red_identity", out)
        self.assertIn("--red-identity", out)
        self.assertIsNone(frozen_state(comp))

    def test_a_red_probe_that_could_not_run_is_not_a_pass(self):
        tmp, comp = _comp_dir()
        self.addCleanup(tmp.cleanup)
        results = _passing()
        results[1] = v_model.gate_skip("red_identity", "no red01 address recorded")
        outcome, out = _run_freeze(comp, results)
        self.assertEqual(outcome, v_freeze.INCOMPLETE)
        self.assertIn("no PASS verdict", out)
        self.assertIn("red_identity", out)

    def test_a_waived_red_probe_still_blocks_a_freeze(self):
        # --allow-unverified may waive the ordinary exit code; the freeze verdict has no waiver.
        tmp, comp = _comp_dir()
        self.addCleanup(tmp.cleanup)
        results = _passing()
        results[1] = v_model.gate_skip("red_identity", "waived by operator")
        outcome, out = _run_freeze(comp, results)
        self.assertEqual(outcome, v_freeze.INCOMPLETE)
        self.assertIn("--allow-unverified", out)


class FreezeRequiresPacketGates(unittest.TestCase):
    def test_packet_comp_without_packet_verify_refuses_and_names_the_gates(self):
        tmp, comp = _comp_dir(packet=True)
        self.addCleanup(tmp.cleanup)
        outcome, out = _run_freeze(comp, _passing())
        self.assertEqual(outcome, v_freeze.INCOMPLETE)
        self.assertIn("packet_creds", out)
        self.assertIn("packet_accounts", out)
        self.assertIn("--packet", out)
        self.assertIsNone(frozen_state(comp))

    def test_a_packet_gate_with_no_verdict_blocks(self):
        tmp, comp = _comp_dir(packet=True)
        self.addCleanup(tmp.cleanup)
        results = _passing(("packet_creds", "packet_accounts"))
        results[-1] = v_model.gate_skip("packet_accounts", "couldn't probe the team box")
        outcome, out = _run_freeze(comp, results)
        self.assertEqual(outcome, v_freeze.INCOMPLETE)
        self.assertIn("packet_accounts", out)


class FullyPassingSetFreezes(unittest.TestCase):
    def test_complete_gate_set_freezes(self):
        tmp, comp = _comp_dir()
        self.addCleanup(tmp.cleanup)
        result, out = _run_freeze(comp, _passing() + [v_model.gate_pass("isolation")])
        self.assertEqual(result, v_freeze.FROZEN)
        self.assertIn("FROZEN", out)
        record = frozen_state(comp)
        self.assertIsNotNone(record)
        gates = record["verify_report"]["gates"]
        for name in FREEZE_GATES + ("isolation",):
            self.assertTrue(gates[name], name)

    def test_packet_comp_with_packet_gates_freezes(self):
        tmp, comp = _comp_dir(packet=True)
        self.addCleanup(tmp.cleanup)
        result, _ = _run_freeze(comp, _passing(("packet_creds", "packet_accounts")))
        self.assertEqual(result, v_freeze.FROZEN)
        self.assertIsNotNone(frozen_state(comp))


class FailAndDidNotRunAreDistinct(unittest.TestCase):
    def test_a_failed_gate_is_a_failure_not_a_did_not_run(self):
        tmp, comp = _comp_dir()
        self.addCleanup(tmp.cleanup)
        results = _passing() + [v_model.gate_fail("isolation", "teams can reach each other")]
        outcome, out = _run_freeze(comp, results)
        self.assertEqual(outcome, v_freeze.FAILED)
        self.assertIn("failing gate(s): isolation", out)
        self.assertNotIn("did not run", out)
        self.assertIsNone(frozen_state(comp))

    def test_failed_plant_coverage_is_a_freeze_precondition_not_a_gate_gap(self):
        tmp, comp = _comp_dir()
        self.addCleanup(tmp.cleanup)
        outcome, out = _run_freeze(comp, _passing(), coverage=False)
        self.assertEqual(outcome, v_freeze.REFUSED)
        self.assertIn("plant-coverage did not pass", out)
        self.assertIsNone(frozen_state(comp))


class _Outcome:
    def __init__(self, results, coverage):
        self.results, self.coverage_result = results, coverage


class CliExitStatusDistinguishes(unittest.TestCase):
    def _workspace(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        comp = Path(tmp.name)
        (comp / "teams.json").write_text(json.dumps(
            {"team1": {"identifier": 104, "password": "pw"}}))
        (comp / "nakon-config.json").write_text(json.dumps({"machines": []}))
        save_template_hashes(comp, engine={"hash": "e1"}, golden={"web01": {"hash": "g1"}})
        return comp

    def _run_cli(self, comp, results, extra=()):
        coverage = v_model.gate_pass("plant_coverage")
        out = io.StringIO()
        with patch.object(v_cli, "run_gates",
                          return_value=_Outcome(results, coverage)), \
             patch.object(v_cli, "build_ctx", return_value={
                 "scoring_engine_ip": "10.0.0.1", "ssh_key_path": "/tmp/key",
                 "vm_username": "u", "box_username": "ubuntu"}), \
             patch.object(v_cli, "load_teams",
                          return_value={"team1": {"identifier": 104, "password": "pw"}}), \
             patch.object(v_cli, "load_admin_password", return_value="pw"), \
             patch.object(v_cli, "load_boxes", return_value=[]), \
             patch("providers.platform_from_state", return_value="proxmox"), \
             patch("providers.require_identity"), \
             patch.dict(os.environ, {"TEZ_PROXMOX_ENDPOINT": "https://pve.invalid:8006"}), \
             patch.object(sys, "argv",
                          ["verify-competition.py", str(comp), "--engine-ip", "10.0.0.1",
                           "--freeze", *extra]), \
             contextlib.redirect_stdout(out):
            rc = v_cli.main()
        return rc, out.getvalue()

    def test_default_flag_freeze_on_a_down_scoreboard_exits_3_and_writes_nothing(self):
        comp = self._workspace()
        results = [v_model.gate_pass("logins"),
                   v_model.gate_fail("services", gating=False, label="services"),
                   v_model.gate_pass("isolation"),
                   v_model.gate_pass("plant_coverage")]
        rc, out = self._run_cli(comp, results)
        self.assertEqual(rc, 3)
        self.assertIn("RESULT: FREEZE REFUSED", out)
        self.assertIn("services(strict)", out)
        self.assertIsNone(frozen_state(comp))

    def test_a_failed_gate_freezes_nothing_and_exits_1(self):
        comp = self._workspace()
        results = _passing() + [v_model.gate_fail("isolation", "teams can reach each other")]
        rc, out = self._run_cli(comp, results,
                                 extra=("--strict-services", "--red-identity",
                                        "--red-teams", "all"))
        self.assertEqual(rc, 1)
        self.assertIn("RESULT: FAIL", out)
        self.assertIn("failing gate(s): isolation", out)
        self.assertIsNone(frozen_state(comp))


if __name__ == "__main__":
    unittest.main()
