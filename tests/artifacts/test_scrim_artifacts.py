"""The scrim harness writes into its run's per-run test folder (artifacts_lib/artifacts_ops.py)."""

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from artifacts_lib import artifacts_ops as ao

_KEY_PATH = Path(tempfile.mkdtemp()) / "key"
_KEY_PATH.write_text("KEY")
from estate import state as estate_state


def _load(name, filename):
# tests/teardown tests' pattern: the harness filename has hyphens.
    spec = importlib.util.spec_from_file_location(name, _REPO / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


from common import procs
from scrim import fire_test, quotient_api, blue_prompt, endpoints, event_run, evidence, red_link, run_manifest, teardown_stage, test_folder

RUN_ID = "run-1a2b3c4d"
BOXES = [{"name": "dc01", "last_octet": 2, "template": "base-windows-server"},
         {"name": "web01", "last_octet": 4, "template": "base-ubuntu24.04-fix"}]


def make_comp(root, *, name="demo", run_id=RUN_ID):
    comp = Path(root) / "competitions" / name
    comp.mkdir(parents=True)
    (comp / "Compfile").write_text(f"name {name}-fixture\nscenario x\n")
    (comp / "boxes.json").write_text(json.dumps(BOXES))
    estate_state.write_flat(comp, {"run_id": run_id} if run_id else {})
    return comp


def make_args(comp, **over):
    args = SimpleNamespace(competition=Path(comp).name, comp_dir=str(comp), teams=2,
                           duration_min=90, keep_range=False, keep_templates=False,
                           blue_watchdog=False, run_dir=None,
                           red_ip="10.0.0.198", red_vmid=None)
    for key, value in over.items():
        setattr(args, key, value)
    return args


class TmpCase(unittest.TestCase):
    def setUp(self):
        # Pin `_red_vm_still_exists`: it asks the real cluster, and a live red01 made
        # teardown assert "STILL PRESENT" in tests that are about ordering.
        #
        # enterContext(), not addCleanup(patcher.start): the latter registered `patcher.start`
        # as the cleanup, so every setUp applied a patch nothing ever stopped.
        self.enterContext(mock.patch.object(teardown_stage, "_red_vm_still_exists",
                                            lambda *a, **k: False))
        # These tests must not dial red01 (a real ssh per case turned a 1s file into 170s).
        self.enterContext(mock.patch.object(red_link, "pull_red_state", lambda *a, **k: []))
        self.enterContext(mock.patch.object(red_link, "start_red_director",
                                            lambda *a, **k: True))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.comp = make_comp(self.root)

    def resolve(self, args, comp=None):
        with mock.patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "pve",
                                          "TEZ_PROXMOX_ENDPOINT": "https://203.0.113.20:8006"}):
            return test_folder.resolve_run_dir(comp or self.comp, args)


class KeepTemplates(TmpCase):
# INV11: --keep-templates reaches run_terminal_teardown as full=False and survives a resume —
# otherwise the next run silently rebuilds, or destroys, the artifacts the practice verified.

    def _comp_with_lineup(self):
        (self.comp / "teams.json").write_text(json.dumps({"team1": {"identifier": 1}}))
        return self.comp

    def _range_teardown(self, args):
        from teardown import runner as teardown_runner
        with mock.patch.object(teardown_runner, "run_terminal_teardown",
                               return_value=mock.Mock(clean=True)) as destroy:
            teardown_stage.run_range_teardown(args, evidence_done=False)
        return destroy.call_args

    def test_keep_templates_tears_down_the_range_without_the_templates(self):
        comp = self._comp_with_lineup()
        call = self._range_teardown(make_args(comp, keep_templates=True))
        self.assertEqual(call.args[0], comp)
        self.assertFalse(call.kwargs["full"])

    def test_default_teardown_is_still_full(self):
        comp = self._comp_with_lineup()
        self.assertTrue(self._range_teardown(make_args(comp)).kwargs["full"])
    def test_resume_keeps_the_intent_the_first_run_had(self):
        args = make_args(self.comp)
        run_manifest.resume_intent(args, {"keep_templates": True})
        self.assertTrue(args.keep_templates)
        run_manifest.record_phase(self.root, args, "teardown")
        self.assertTrue(run_manifest.load_manifest(self.root)["keep_templates"])


class EvidenceDoneFollowsTheCollection(TmpCase):
# A collection that never produced a record must not journal the artifact step done: the destroy
# that follows makes a second attempt impossible. red01's absence proof is journalled either way.

    def _stage(self, collection):
        args = make_args(self.comp)
        args.test_dir = str(self.comp / ".automated-tests" / RUN_ID)
        with mock.patch.object(teardown_stage.test_folder, "collect_run_artifacts",
                                  return_value=collection), \
                mock.patch.object(teardown_stage.test_folder, "write_interaction_report"), \
                mock.patch.object(teardown_stage, "teardown_red", return_value=999), \
                mock.patch.object(teardown_stage, "run_range_teardown") as run:
            teardown_stage.stage_teardown(args, creds={"user": "sysadmin"})
        return run.call_args

    def test_a_failed_collection_leaves_the_artifacts_step_to_the_plan(self):
        self.assertFalse(self._stage(None).kwargs["evidence_done"])


    def test_a_failed_collection_still_journals_the_red_proof(self):
        (self.comp / "teams.json").write_text(json.dumps({"team1": {"identifier": 1}}))
        from teardown import runner as teardown_runner
        with mock.patch.object(teardown_runner, "record_evidence_done") as rec, \
                mock.patch.object(teardown_runner, "run_terminal_teardown",
                                  return_value=mock.Mock(clean=True)):
            teardown_stage.run_range_teardown(make_args(self.comp), evidence_done=False,
                                             red_vmid=999)
        self.assertIsNone(rec.call_args.kwargs["test_dir"])
        self.assertEqual(rec.call_args.kwargs["red_vmid"], 999)


class TeardownCollection(TmpCase):
# INV6/INV9: collect -> scrim-report -> ingest_verdict, all before `red destroy`.

    def setUp(self):
        super().setUp()
        self.args = make_args(self.comp, run_dir=None, competition="demo")
        self.run_dir, self.test_dir = self.resolve(self.args)
        self.args.run_dir = str(self.run_dir)
        self.calls = []
        self.warnings = []

    def _label(self, cmd):
        text = " ".join(str(c) for c in cmd)
        if "scrim-report.py" in text:
            return "scrim-report"
        if "destroy-competition.py" in text:
            return "destroy-competition"
        return text

    def _fake_run(self, cmd, **kwargs):
        self.calls.append(self._label(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def _patches(self, *, collect=None, ingest=None, run=None, log=True):
        collect = collect or (lambda *a, **k: self.calls.append("collect") or {"summary": {}})
        ingest = ingest or (lambda *a, **k: self.calls.append("ingest") or {})
        patches = [
            mock.patch.object(endpoints, "api_key", lambda *a, **k: "k"),
            mock.patch.object(procs, "run", side_effect=run or self._fake_run),
            mock.patch.object(ao, "collect", side_effect=collect),
            mock.patch.object(ao, "ingest_verdict", side_effect=ingest),
            # the range teardown is in-process now: the label records the seam
            mock.patch.object(teardown_stage, "run_range_teardown",
                              side_effect=lambda *a, **k: self.calls.append("destroy-competition")),
            # this scenario is a run that DID stage red (a red01 exists to destroy)
            mock.patch.object(teardown_stage, "_manifest_red_vmid", lambda *a, **k: 999),
            mock.patch("red.tlaloc_ops.destroy_tlaloc_red",
                       side_effect=lambda *a, **k: self.calls.append("red destroy") or
                       {"ok": True}),
        ]
        if log:
            patches.append(mock.patch.object(test_folder, "log",
                                             side_effect=self.warnings.append))
        return patches

    def _teardown(self, **kwargs):
        with contextlib.ExitStack() as stack:
            for patch in self._patches(**kwargs):
                stack.enter_context(patch)
            teardown_stage.stage_teardown(self.args, {"ENGINE_IP": "203.0.113.20"})

    def test_the_collector_runs_before_badauto_destroy(self):
        self._teardown()
        self.assertEqual(self.calls, ["collect", "scrim-report", "ingest",
                                      "red destroy", "destroy-competition"])

    def test_badauto_destroy_still_runs_when_the_collector_raises(self):
        def boom(*a, **k):
            self.calls.append("collect")
            raise RuntimeError("scp: connect to host 10.0.0.199: No route to host")

        self._teardown(collect=boom)
        self.assertIn("red destroy", self.calls)
        self.assertIn("destroy-competition", self.calls)
        self.assertTrue(any("WARNING" in w and "collection" in w for w in self.warnings),
                        self.warnings)

    def test_ingest_is_reached_after_the_red_pull_and_a_report_crash_only_warns(self):
        def failing_run(cmd, **kwargs):
            label = self._label(cmd)
            self.calls.append(label)
            if label == "scrim-report":
                raise RuntimeError("scrim-report.py blew up")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self._teardown(run=failing_run)
        self.assertLess(self.calls.index("collect"), self.calls.index("scrim-report"))
        self.assertLess(self.calls.index("scrim-report"), self.calls.index("ingest"))
        self.assertLess(self.calls.index("ingest"), self.calls.index("red destroy"))
        self.assertTrue(any("WARNING" in w and "scrim-report" in w for w in self.warnings),
                        self.warnings)


    def test_interaction_md_reaches_the_verdict_ingest_reads(self):
    # The bridge that makes the ordering useful: scrim-report writes <run_dir>/, ingest reads
    # <test_dir>/evidence/harness/ — the same place the collector would have put it.
        (self.run_dir / "INTERACTION.md").write_text(
            "# INTERACTION — demo\n\n## Verdict\n\n"
            "**GREEN** — interaction score 11; gates 9 pass / 1 fail / 3 n/a\n")
        # the REAL ingest_verdict, so this fails if the report never reaches its source path
        with mock.patch.object(endpoints, "api_key", lambda *a, **k: "k"), \
                mock.patch.object(test_folder, "log", side_effect=self.warnings.append), \
                mock.patch.object(teardown_stage, "_manifest_red_vmid", lambda *a, **k: 999), \
                mock.patch("red.tlaloc_ops.destroy_tlaloc_red",
                           side_effect=lambda *a, **k: self.calls.append("red destroy") or
                           {"ok": True}), \
                mock.patch.object(procs, "run", side_effect=self._fake_run), \
                mock.patch.object(teardown_stage, "run_range_teardown",
                                  side_effect=lambda *a, **k: self.calls.append("destroy-competition")), \
                mock.patch.object(ao, "collect",
                                  side_effect=lambda *a, **k: self.calls.append("collect") or {}):
            teardown_stage.stage_teardown(self.args, {"ENGINE_IP": "203.0.113.20"})
        verdict = ao.load_manifest(self.test_dir).get("verdict") or {}
        self.assertEqual(verdict.get("status"), "GREEN")
        self.assertEqual(verdict.get("score"), 11)
        self.assertEqual(verdict.get("source"), "evidence/harness/INTERACTION.md")
        self.assertTrue((self.test_dir / "evidence" / "harness" / "INTERACTION.md").exists())
        self.assertIn("red destroy", self.calls)


class Finalize(TmpCase):
# INV6: finalize is the last step and runs even when --keep-range skipped the destroy.

    def setUp(self):
        super().setUp()
        self.args = make_args(self.comp, run_dir=None, competition="demo")
        self.run_dir, self.test_dir = self.resolve(self.args)
        self.args.run_dir = str(self.run_dir)
        self.calls = []

    def _fake_run(self, cmd, **kwargs):
        text = " ".join(str(c) for c in cmd)
        self.calls.append("destroy-competition" if "destroy-competition.py" in text
                          else ("red destroy" if "badauto" in text else text))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def test_finalize_runs_last_on_the_keep_range_path(self):
        # --keep-range keeps red01 with the range: a later --resume-event re-enters a
        # red that is still running, so the teardown must not destroy it.
        self.args.keep_range = True
        with mock.patch.object(event_run, "stage_run", lambda *a: self.calls.append("stage_run")), \
                mock.patch.object(evidence, "stage_capture",
                                  lambda *a: self.calls.append("capture")), \
                mock.patch.object(endpoints, "api_key", lambda *a, **k: "k"), \
                mock.patch.object(test_folder, "log", lambda *a, **k: None), \
                mock.patch.object(teardown_stage, "_manifest_red_vmid", lambda *a, **k: 999), \
                mock.patch("red.tlaloc_ops.destroy_tlaloc_red",
                           side_effect=lambda *a, **k: self.calls.append("red destroy") or
                           {"ok": True}), \
                mock.patch.object(procs, "run", side_effect=self._fake_run), \
                mock.patch.object(ao, "collect",
                                  side_effect=lambda *a, **k: self.calls.append("collect") or {}), \
                mock.patch.object(ao, "ingest_verdict",
                                  side_effect=lambda *a, **k: self.calls.append("ingest") or {}), \
                mock.patch.object(ao, "finalize",
                                  side_effect=lambda *a, **k: self.calls.append("finalize")
                                  or {"warnings": []}):
            failure = event_run.run_event_and_finish(self.args, {"ENGINE_IP": "x"}, 0.0)
        self.assertIsNone(failure)
        self.assertEqual(self.calls[-1], "finalize")
        self.assertNotIn("red destroy", self.calls)
        self.assertNotIn("destroy-competition", self.calls)



class FireTest(TmpCase):
# The fire test, with the box and the scoreboard scripted (no SSH, no engine): pins the residue
# guard (an aborted earlier run can leave the unit down), the watched row (web01-<display>, not
# "first web01*"), and agreement polling (probe and scoreboard agree, not one stale sample).

    def setUp(self):
        super().setUp()
        (self.comp / "box_services.json").write_text(json.dumps({"web01": ["ssh", "nginx"]}))
        doc = estate_state.EstateState.load(self.comp)
        doc.section("roster").update({"targets": {"team1-web01": {"ip": "192.168.130.4"}}})
        doc.save()
        self.creds = {"ENGINE_IP": "10.0.0.250", "TEAM1_ID": "130", "TEAM1_PW": "p",
                      "BOX_PW": "p", "INJECT_PW": "p", "KEY_PATH": _KEY_PATH,
                      "VM_USER": "u", "BOX_USER": "medic"}
        self.args = SimpleNamespace(competition="demo", teams=1, duration_min=90)
        self.sudo_calls = []
        self.logs = []

    def _ssh(self, states, units=None):
    # ssh to the fired box, scripted by command content; `states` is the is-active answer queue
    # and `units` says which unit name each box's list-unit-files reports ("" = none installed).
        self.ssh_boxes = []
        units = units if isinstance(units, dict) else {"*": units or "nginx"}

        def runner(box, cmd, timeout=60):
            self.ssh_boxes.append(box)
            if "is-active" in cmd:
                return SimpleNamespace(returncode=0,
                                       stdout=(states.pop(0) if states else "inactive") + "\n",
                                       stderr="")
            if "list-unit-files" in cmd:
                return SimpleNamespace(returncode=0,
                                       stdout=units.get(box, units.get("*", "")) + "\n",
                                       stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return runner

    def _sudo(self):
        self.sudo_boxes = []

        def runner(box, script, timeout=120):
            self.sudo_boxes.append(box)
            self.sudo_calls.append(script)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return runner

    def _scoreboard(self, downs, box="web01"):
    # one row-set per poll: `downs` says whether the fired box's http row is down on each poll
        seq = [[{"service": f"{box}-ssh", "up": True},
                {"service": f"{box}-http", "up": not d}] for d in downs]

        def parsed(creds, team):
            return seq.pop(0) if seq else [{"service": f"{box}-ssh", "up": True},
                                           {"service": f"{box}-http", "up": True}]
        return parsed

    def _run(self, states, downs, codes, box="web01", units=None):
    # Run the fire test on a FAKE clock: sleep is a no-op and each time.time() call advances 30s,
    # so the deadline loops terminate after a few polls.
        clock = {"t": 0.0}

        def fake_time():
            clock["t"] += 30
            return clock["t"]

        http_seq = list(codes)

        def fake_run_tree(cmd, **kw):
            return SimpleNamespace(returncode=0,
                                   stdout=(http_seq.pop(0) if http_seq else "000"),
                                   stderr="")

        with mock.patch.object(fire_test.time, "sleep", lambda s: None), \
                mock.patch.object(fire_test.time, "time", fake_time), \
                mock.patch.object(quotient_api, "parsed_status",
                                  self._scoreboard(downs, box)), \
                mock.patch.object(fire_test.procs, "run_tree", fake_run_tree), \
                mock.patch.object(fire_test, "log", side_effect=self.logs.append):
            fire_test.run_fire_test(self.args, self.comp, self.creds,
                                self._ssh(states, units), self._sudo())

    def test_green_path_stops_and_restores_the_scored_unit(self):
        self._run(["active"], [True], ["000", "200"])
        self.assertTrue(any("systemctl stop" in c for c in self.sudo_calls))
        self.assertTrue(any("systemctl start" in c for c in self.sudo_calls))
        self.assertEqual(self.args.web_unit, "nginx")
        self.assertTrue(any("down_detected=True restored=True healed=True" in l
                            for l in self.logs))

    def test_a_windows_web01_fires_the_next_serviceable_box(self):
        # MACCDC-real case: web01 is Windows/IIS, whose pins have no systemd unit. The fired row
        # is the serviceable box's, not web01's — the old code aborted the whole run instead.
        (self.comp / "box_services.json").write_text(json.dumps({
            "web01": [{"name": "IIS HTTP", "display": "http", "port": 80}],
            "ecom01": [{"name": "apache", "display": "http", "port": 80}]}))
        self._run(["active"], [True], ["000", "200"], box="ecom01",
                  units={"web01": "", "ecom01": "apache2"})
        self.assertEqual(set(self.sudo_boxes), {"ecom01"})
        self.assertTrue(any("box ecom01" in l for l in self.logs))
        self.assertTrue(any("ecom01-http" in l or "down_detected=True" in l
                            for l in self.logs))
        self.assertEqual([self.args.web_unit, ], ["apache2"])

    def test_a_candidate_whose_unit_is_not_installed_is_skipped(self):
        # splunk01 pins "splunk" -> Splunkd, but carries no Splunk unit at all; firing it can
        # never be restored, so the next box that really has its unit must be used.
        (self.comp / "box_services.json").write_text(json.dumps({
            "splunk01": [{"name": "splunk", "display": "splunk", "port": 8000}],
            "ecom01": [{"name": "apache", "display": "http", "port": 80}]}))
        self._run(["active"], [True], ["000", "200"], box="ecom01",
                  units={"splunk01": "", "ecom01": "apache2"})
        self.assertIn("splunk01", self.ssh_boxes)
        self.assertEqual(set(self.sudo_boxes), {"ecom01"})
        self.assertEqual(self.args.web_unit, "apache2")

    def test_no_installed_unit_anywhere_names_what_it_probed(self):
        (self.comp / "box_services.json").write_text(json.dumps({
            "splunk01": [{"name": "splunk", "display": "splunk", "port": 8000}],
            "ecom01": [{"name": "apache", "display": "http", "port": 80}]}))
        with mock.patch.object(fire_test, "log", side_effect=self.logs.append):
            with self.assertRaises(RuntimeError) as raised:
                fire_test.run_fire_test(self.args, self.comp, self.creds,
                                        self._ssh(["active"], {"*": ""}), self._sudo())
        self.assertIn("splunk01", str(raised.exception))
        self.assertIn("ecom01", str(raised.exception))

    def test_a_comp_with_no_serviceable_service_fails_loudly(self):
        (self.comp / "box_services.json").write_text(json.dumps({
            "web01": [{"name": "IIS HTTP", "display": "http", "port": 80}],
            "ad01": [{"name": "ADDS", "display": "ldap", "port": 389}]}))
        with mock.patch.object(fire_test, "log", side_effect=self.logs.append):
            with self.assertRaises(RuntimeError) as raised:
                fire_test.run_fire_test(self.args, self.comp, self.creds,
                                        self._ssh(["active"]), self._sudo())
        self.assertIn("no scored service", str(raised.exception))

    def test_pre_existing_outage_is_restored_before_the_stop(self):
        self._run(["inactive", "active", "active"], [True], ["000", "200"])
        self.assertTrue(any("pre-existing outage" in l for l in self.logs))
        self.assertLess([i for i, c in enumerate(self.sudo_calls) if "start" in c][0],
                        [i for i, c in enumerate(self.sudo_calls) if "stop" in c][0])

    def test_unrestorable_outage_aborts_before_the_stop(self):
        with self.assertRaises(RuntimeError) as raised:
            # every is-active poll answers inactive; time.time advances 30s per call so the
            # guard's bounded loop terminates
            clock = {"t": 0.0}

            def fake_time():
                clock["t"] += 30
                return clock["t"]

            with mock.patch.object(fire_test.time, "sleep", lambda s: None), \
                    mock.patch.object(fire_test.time, "time", fake_time), \
                    mock.patch.object(fire_test, "log", side_effect=self.logs.append):
                fire_test.run_fire_test(self.args, self.comp, self.creds,
                                    self._ssh(["inactive"]), self._sudo())
        self.assertIn("pre-existing outage", str(raised.exception))
        self.assertFalse(any("systemctl stop" in c for c in self.sudo_calls),
                         "must not stop a unit it could not first bring up")


if __name__ == "__main__":
    unittest.main()
