"""Scrim harness stages that the live runs rarely reach, exercised with no infra: the
generated blue helper scripts are syntax-checked, the run-folder / resume rules run against a
temp competition, the scoreboard monitor and evidence capture parse canned Quotient bodies,
and the red tunnel argv is built without spawning anything. (release 0.2.0 split coverage)"""


import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from pathlib import Path

from common.comp_paths import comps_root
from unittest import mock

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))

# A checked-in fixture, not the live comps root: this suite claims "no infra", and the host's
# ./competitions entries are symlinks whose target can move (it did) — which took down 10 tests.
FIXTURE = REPO / "tests" / "scrim" / "fixtures" / "min-scrim-comp"

from scrim import (blue_agent, blue_helpers, blue_prompt, blue_watchdog, core, evidence,  # noqa: E402
                   staging,
                   quotient_api, red_tunnel, run_manifest, scoreboard_monitor, test_folder)
from scrim.runfiles import FINAL_SCOREBOARD, SCOREBOARD_STATE  # noqa: E402
from estate import state as estate_state  # noqa: E402

# staging copies the agent's key into the workdir: it must exist
_KEY_PATH = Path(tempfile.mkdtemp()) / "key"
_KEY_PATH.write_text("KEY")



def _args(run_dir, **kw):
    base = dict(competition="c1", teams=2, duration_min=90, blue_model="m", red_model="m",
                reasoning_effort="minimal", llm_base_url="https://openrouter.ai/api/v1",
                blue_base_url="https://openrouter.ai/api/v1", red_ip="10.0.0.198",
                run_dir=None if run_dir is None else str(run_dir), keep_range=False,
                keep_templates=False, blue_watchdog=False, resume_event=False,
                blue2_base_url=None,
                red_tunnel="auto", red_vmid=None)
    base.update(kw)
    return Namespace(**base)


CREDS = {"ENGINE_IP": "10.0.0.50", "ADMIN_PW": "adminpw", "INJECT_PW": "injpw", "BOX_PW": "boxpw",
         "BOX_USER": "obsadmin", "KEY_PATH": _KEY_PATH, "VM_USER": "ops",
         "TEAM1_PW": "t1pw", "TEAM2_PW": "t2pw", "TEAM1_ID": "101", "TEAM2_ID": "102"}


class RedLlmHeadroom(unittest.TestCase):
# A local red endpoint gets headroom for a REASONING model: at timeout 120 /
#     max_tokens 4096 every decision timed out or truncated to empty content and the
#     director fell back to scripted tactics without saying so .

    def test_local_endpoint_gets_reasoning_model_headroom(self):
        from scrim import red_stage
        llm = red_stage.red_llm_config(
            _args(None, llm_base_url="http://100.64.0.47:8000/v1", red_model="qwen3.8-flash-next"))
        self.assertEqual(llm["timeout_sec"], 300)
        self.assertEqual(llm["model"], "qwen3.8-flash-next")
        self.assertFalse(llm["enabled"])  # CLEF decides; no free-form arbiter

    def test_red_llm_can_be_enabled_for_a_local_fallback(self):
        from scrim import red_stage
        llm = red_stage.red_llm_config(
            _args(None, enable_red_llm=True,
                  llm_base_url="http://10.0.0.212:4000/v1", red_model="qwen3.8-27b"))
        self.assertTrue(llm["enabled"])
        self.assertEqual(llm["model"], "qwen3.8-27b")



class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        home = mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home"),
                                            "OPENROUTER_API_KEY": "fake-key-not-real"})
        home.start()
        self.addCleanup(home.stop)
        self.root = self.tmp / "repo"
        self.comp = self.root / "competitions" / "c1"
        shutil.copytree(FIXTURE, self.comp)
        estate_state.write_flat(self.comp, {
            "admin_password": "adminpw", "box_password": "boxpw", "inject_password": "injpw",
            "box_creds": {"obsadmin": "boxpw"}})
        (self.comp / "teams.json").write_text(json.dumps(
            {"team1": {"password": "t1pw", "identifier": 101},
             "team2": {"password": "t2pw", "identifier": 102}}))
        (self.comp / "credentials.txt").write_text("Quotient http://10.0.0.50\n")
        p = mock.patch.object(core, "REPO", self.root)
        p.start()
        self.addCleanup(p.stop)
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()


class GeneratedScripts(Base):
    def test_blue_workdir_files_render_and_parse(self):
        args = _args(None)
        test_folder.resolve_run_dir(self.comp, args)
        args.run_dir = str(self.run_dir)
        blue_agent.stage_blues(args, self.comp, self.run_dir, CREDS, time.time())
        for n in (1, 2):
            wd = self.run_dir / f"blue-team{n}"
            for sh in ("mybox", "scorch", "qlogin", "myscore", "submit-inject"):
                r = subprocess.run(["bash", "-n", str(wd / sh)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{sh}: {r.stderr}")
            py_compile.compile(str(wd / "score.py"), cfile=str(self.tmp / "s.pyc"), doraise=True)
            env = (wd / "scrim.env").read_text()
            self.assertIn(f"MY_TID=10{n}", env)
            self.assertEqual(oct((wd / "scrim.env").stat().st_mode & 0o777), "0o600")
            cfg = (wd / "opencode.jsonc").read_text()
            self.assertNotIn("{BASE_URL}", cfg)
            self.assertNotIn("{MODEL_ID}", cfg)
            self.assertNotIn("{PROVIDER_KEY}", cfg)
        self.assertTrue(json.loads(
            (Path(args.test_dir) / "test.json").read_text())["agents"]["blue"]["present"])


    def test_cycle_prompt_renders_for_every_team(self):
        args = _args(self.run_dir, comp_dir=self.comp)
        for n in (1, 2):
            p = blue_prompt.blue_cycle_prompt(n, CREDS, args, 5, 85, "delta", "inj", "nb", "tail")
            self.assertIn(f"Blue Team {n}", p)
            self.assertIn(f"192.168.10{n}.0/24", p)
            self.assertNotIn("adminpw", p)



class RunFolderAndResume(Base):
    def test_resolve_run_dir_is_stable_across_resume(self):
        a1 = _args(None)
        r1, t1 = test_folder.resolve_run_dir(self.comp, a1)
        self.assertEqual(r1, t1)
        self.assertEqual(t1.parent.name, ".automated-tests")
        # a resume reuses the folder; a second FRESH run mints its own (`-run2`)
        r2, t2 = test_folder.resolve_run_dir(self.comp, _args(None, resume_event=True))
        self.assertEqual((r1, t1), (r2, t2))
        r2b, t2b = test_folder.resolve_run_dir(self.comp, _args(None))
        self.assertNotEqual(t2b, t1)
        self.assertTrue(t2b.name.endswith("-run2"))
        override = self.tmp / "elsewhere"
        a3 = _args(str(override))
        r3, t3 = test_folder.resolve_run_dir(self.comp, a3)
        self.assertEqual((r3, t3), (override, t1))

    def test_manifest_and_resume_rules(self):
        args = _args(self.run_dir, keep_range=True, blue_watchdog=True)
        run_manifest.record_phase(self.run_dir, args, "event", t0=123.0)
        m = run_manifest.load_manifest(self.run_dir)
        self.assertEqual((m["phase"], m["t0"], m["keep_range"]), ("event", 123.0, True))
        resumed = run_manifest.resume_intent(_args(self.run_dir), m)
        self.assertTrue(resumed.keep_range and resumed.blue_watchdog)
        self.assertEqual(run_manifest.load_manifest(self.tmp / "none"), {})
        self.assertIsNone(run_manifest.resume_refusal(60))
        self.assertIn("refused", run_manifest.resume_refusal(5))
        self.assertIsNone(run_manifest.resume_refusal(5, force=True))
        self.assertTrue(oct((self.run_dir / "run.json").stat().st_mode & 0o777).endswith("600"))

    def test_cli_error_paths(self):
        # The subprocess must resolve the same modules as this interpreter. HOME is patched
        # to a temp dir for isolation, which also moves the subprocess's user site, where
        # python-dotenv lives on the ops host.
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
        def run(*a):
            return subprocess.run([sys.executable, str(REPO / "run-agent-scrim.py"), *a],
                                  capture_output=True, text=True, cwd=REPO, timeout=60, env=env)
        self.assertNotEqual(run().returncode, 0)
        self.assertIn("invalid competition name", run("--competition", "a/b").stderr)
        self.assertIn("no such competition", run("--competition", "zz-nope").stderr)
        self.assertIn("no such competition", run("--competition", "zz-nope", "--resume-event").stderr)
        self.assertFalse((comps_root() / "zz-nope").exists())
        self.assertNotEqual(run("--competition", "x", "--red-mode", "bad").returncode, 0)


class MonitorAndEvidence(Base):
    SERVICES = [{"ServiceName": "web", "Last10Rounds": [
        {"Checks": []}, {"Checks": [{"Result": True}]}]},
        {"ServiceName": "ssh", "Last10Rounds": [
            {"Checks": [{"Result": False, "Error": "refused"}]}]}]

    def _fake_run(self, cmd, **kw):
        url = next((c for c in cmd if str(c).startswith("http://")), "")
        out = ""
        if url.endswith("/api/teams"):
            out = json.dumps([{"ID": 7, "Name": "team1"}, {"ID": 8, "Name": "team2"}])
        elif "/api/services/" in url:
            out = json.dumps(self.SERVICES)
        elif url.endswith("/api/injects"):
            out = json.dumps([{"ID": 1, "Title": "x"}])
        elif url.endswith("/api/login"):
            for i, c in enumerate(cmd):
                if c == "-c":
                    Path(cmd[i + 1]).write_text("cookie")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def test_monitor_loop_one_tick(self):
        args = _args(self.run_dir)
        creds = {**CREDS, "RUN_DIR": str(self.run_dir)}
        stop = threading.Event()
        with mock.patch.object(quotient_api.subprocess, "run", self._fake_run), \
                mock.patch.object(scoreboard_monitor.red_link, "pull_red_snapshot", return_value=False), \
                mock.patch.object(scoreboard_monitor.llm_probe, "red_llm_watch"), \
                mock.patch.object(stop, "wait", lambda t: stop.set()):
            scoreboard_monitor.monitor_loop(args, creds, time.time(), stop)
        recs = [json.loads(l) for l in (self.run_dir / SCOREBOARD_STATE).read_text().splitlines()]
        self.assertEqual(len(recs), 1)
        rows = {r["service"]: r["up"] for r in recs[0]["teams"]["team1"]}
        self.assertEqual(rows, {"web": True, "ssh": False})  # empty in-flight round skipped
        self.assertIn("DOWN ssh", (self.run_dir / "monitor.log").read_text())

    def test_stage_capture_writes_final_scoreboard_and_engine_copy(self):
        creds = {**CREDS, "RUN_DIR": str(self.run_dir)}
        args = _args(self.run_dir)
        with mock.patch.object(quotient_api.subprocess, "run", self._fake_run), \
                mock.patch.object(evidence, "procs"), mock.patch.object(evidence.subprocess, "run",
                                                                        self._fake_run):
            try:
                evidence.stage_capture(args, creds)
            except Exception as e:  # pause/other steps need the live engine; the dump is first
                self.skipTest(f"post-dump steps need live engine: {e!r}")
        ev = self.run_dir / "evidence"
        final = json.loads((ev / FINAL_SCOREBOARD).read_text())
        self.assertEqual(final["services"]["team1"][1]["service"], "ssh")
        copied = evidence.capture_engine_evidence(ev)
        self.assertTrue(any(Path(p).name == FINAL_SCOREBOARD for p in copied))




class StageManifest(Base):
# The dashboard emits one stage event per entry in run.json `phases` (runner._scrim_phases),
    # in the order the harness lists them — so every stage the harness runs must record itself.
    # Before this the run manifest only ever held the latest `phase`, so every scrim run showed
    # zero stages on the run page no matter how far it got.

    def _record_clock(self, *a, **k):
        # the event clock and the scoring clock must start together — a scrim that skips the
        # engine leaves the range scoring nothing while its lanes play (run-7998e766)
        self.clock_calls.append(a)
        return self.clock_rc

    def _recorded(self):
        manifests = sorted((self.comp / ".automated-tests").glob("*/run.json"))
        self.assertTrue(manifests, "the run manifest was never written")
        return [p["phase"] for p in
                run_manifest.load_manifest(manifests[0].parent).get("phases") or []]

    def _run_main(self, argv, on_red=None, clock_rc=0):
        from scrim import cli, event_run, fire_test, inject_sync, red_link, red_stage, staging
        noop = lambda *a, **k: None  # noqa: E731
        self.clock_calls, self.clock_rc = [], clock_rc
        with mock.patch.object(sys, "argv", ["run-agent-scrim.py", *argv]), \
                mock.patch.object(cli, "resolve_comp_dir", return_value=self.comp), \
                mock.patch.object(cli.procs, "run", noop), \
                mock.patch.object(staging, "stage_author", noop), \
                mock.patch.object(staging, "stage_deploy", noop), \
                mock.patch.object(staging, "creds_from_files", return_value=dict(CREDS)), \
                mock.patch.object(fire_test, "stage_verify", noop), \
                mock.patch.object(blue_agent, "preflight_blue_models", noop), \
                mock.patch.object(blue_agent, "stage_blues", noop), \
                mock.patch.object(red_stage, "stage_red", on_red or noop), \
                mock.patch.object(red_link, "start_red_director", noop), \
                mock.patch.object(cli, "start_engine_clock", self._record_clock), \
                mock.patch.object(inject_sync, "reanchor_injects", noop), \
                mock.patch.object(event_run, "run_event_and_finish", noop):
            cli.main()

    def test_a_restage_leaves_red01s_address_to_the_compfile(self):
        # A re-stage must leave red01's address to the Compfile: the CLI leaves red_ip
        # unset so `_resolve_red_ip`'s Compfile lookup runs, or a re-stage would move
        # red01 off the address the deploy recorded and the realm C2 still points at
        # (caught live: scrim-one-light).
        seen = {}
        self._run_main(["--competition", "c1", "--teams", "1", "--duration-min", "30"],
                       on_red=lambda args, *a, **k: seen.update(args=args))
        self.assertIsNone(seen["args"].red_ip)

    def test_each_stage_records_itself_in_harness_order(self):
        self._run_main(["--competition", "c1", "--teams", "1", "--duration-min", "30"])
        self.assertEqual(self._recorded(), ["deploy", "verify", "blues", "red", "event"])

    def test_t0_starts_the_scoring_engine_clock_with_the_event_clock(self):
        # preflight rounds check the pins but record nothing: an event that never flips the
        # engine plays against an empty scoreboard (cde-2026 run-7998e766)
        self._run_main(["--competition", "c1", "--teams", "1", "--duration-min", "30"])
        self.assertEqual(len(self.clock_calls), 1)
        with self.assertRaises(RuntimeError):
            self._run_main(["--competition", "c1", "--teams", "1", "--duration-min", "30"],
                           clock_rc=1)

    def test_the_range_lock_is_taken_before_anything_is_staged(self):
        # the deploy's engine lock does not cover a --skip-deploy scrim, so the range's own
        # workspace flock is what refuses a second concurrent scrim (caught live)
        from scrim import cli, staging
        calls = []
        noop = lambda *a, **k: None  # noqa: E731
        with mock.patch.object(sys, "argv", ["run-agent-scrim.py", "--competition", "c1",
                                             "--teams", "1", "--duration-min", "30"]), \
                mock.patch.object(cli, "resolve_comp_dir", return_value=self.comp), \
                mock.patch.object(cli.lock_ops, "acquire_scrim_lock",
                                  side_effect=lambda c: calls.append("lock")), \
                mock.patch.object(cli.procs, "run", noop), \
                mock.patch.object(staging, "stage_deploy",
                                  side_effect=lambda *a, **k: calls.append("deploy")), \
                mock.patch.object(staging, "creds_from_files", side_effect=SystemExit("stop")):
            with self.assertRaises(SystemExit):
                cli.main()
        self.assertEqual(calls, ["lock", "deploy"])



    @staticmethod
    def _recorded_at(run_dir):
        return [p["phase"] for p in
                run_manifest.load_manifest(run_dir).get("phases") or []]


if __name__ == "__main__":
    unittest.main()


class DeployStagingHoldsRed(unittest.TestCase):
    """The scrim owns T0, so its deploy child must pass --hold-start.

    run-2cd2e47c: a scrim-with-deploy started tlaloc's loop at phase 8 (03:06:27), red
    masked mysql at 03:11, and the pre-T0 gate then (correctly) refused a range whose pins
    were already down — twelve minutes of unscored play.
    """

    def test_the_deploy_child_is_told_to_hold_the_red_loop(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = [str(c) for c in cmd]
            return Namespace(returncode=1, stdout="", stderr="refused")

        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp) / "comp"
            comp.mkdir()
            args = _args(Path(tmp))
            with mock.patch.object(staging.procs, "run", side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    staging.stage_deploy(args, comp)
        self.assertIn("--hold-start", seen["cmd"])