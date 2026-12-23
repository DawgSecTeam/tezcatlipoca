import contextlib
import pathlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from estate import state as estate_state  # noqa: E402
import verifier.cli as v_cli  # noqa: E402
import verifier.model as v_model  # noqa: E402
import verifier.packet as v_packet  # noqa: E402
import verifier.red as v_red  # noqa: E402
import verifier.verdict as v_verdict  # noqa: E402
import subprocess  # noqa: E402
import requests  # noqa: E402
import verifier.context as v_context  # noqa: E402
import verifier.domains as v_domains  # noqa: E402
import verifier.engine as v_engine  # noqa: E402
import verifier.isolation as v_isolation  # noqa: E402
import verifier.misconfig as v_misconfig  # noqa: E402
import verifier.scoreboard as v_scoreboard  # noqa: E402
import verifier.state_gates as v_state_gates  # noqa: E402


def _proc(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _run(fn, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _Session:
    def __init__(self, teams, services, teams_error=None):
        self._teams, self._services, self._teams_error = teams, services, teams_error

    def get(self, url, timeout=None):
        if url.endswith("/api/teams"):
            if self._teams_error is not None:
                raise self._teams_error
            return _Resp(self._teams)
        return _Resp(self._services.get(url.rsplit("/", 1)[-1], []))


def _round(start, passed=True):
    return {"StartTime": start, "Checks": [{"Result": passed}]}


class CheckServicesArity(unittest.TestCase):
    def test_api_teams_failure_strict_gates_and_pins_fail(self):
        session = _Session([], {}, teams_error=requests.RequestException("refused"))
        results, _ = _run(v_scoreboard.check_services, "http://e", session, {}, True,
                          {"web01-ssh"})
        names = [r.name for r in results]
        self.assertEqual(names, ["services(strict)", "pins_registered"])
        self.assertIs(results[0].status, v_model.Status.FAIL)
        self.assertTrue(results[0].gating)
        self.assertIs(results[1].status, v_model.Status.FAIL)
        gate, passed = v_verdict.gate_verdict(results)
        self.assertFalse(passed)
        self.assertEqual(gate, {"services(strict)": False, "pins_registered": False})

    def test_no_admin_session_is_skip_not_crash(self):
        results, out = _run(v_scoreboard.check_services, "http://e", None, {}, True,
                            {"web01-ssh"})
        self.assertEqual([r.name for r in results], ["services(strict)", "pins_registered"])
        self.assertIs(results[0].status, v_model.Status.SKIP_UNAVAILABLE)
        self.assertIs(results[1].status, v_model.Status.SKIP_UNAVAILABLE)
        _, passed = v_verdict.gate_verdict(results)
        self.assertFalse(passed)


class HeldRangePins(unittest.TestCase):
    PF = {"round": 4, "checks": [
        {"team_id": 1, "team_name": "team1", "service_name": "web01-ssh", "result": True,
         "error": ""},
        {"team_id": 1, "team_name": "team1", "service_name": "ad01-dns", "result": True,
         "error": ""}]}

    def test_null_rows_are_graded_from_the_preflight_round(self):
        session = _Session([{"ID": 1, "Name": "team1"}], {"1": None, "preflight": self.PF})
        results, _ = _run(v_scoreboard.check_services, "http://e", session, {}, False,
                          {"web01-ssh", "ad01-dns"})
        pins = next(r for r in results if r.name == "pins_registered")
        self.assertIs(pins.status, v_model.Status.PASS)

    def test_no_preflight_data_is_still_a_missing_pin(self):
        session = _Session([{"ID": 1, "Name": "team1"}], {"1": None, "preflight": None})
        results, _ = _run(v_scoreboard.check_services, "http://e", session, {}, False,
                          {"web01-ssh"})
        pins = next(r for r in results if r.name == "pins_registered")
        self.assertIs(pins.status, v_model.Status.FAIL)


class InjectsOnAHeldRange(unittest.TestCase):
    def _check(self, started, engine_injects, local=1):
        session = _Session([{"ID": 1, "Name": "team1"}],
                           {"injects": engine_injects,
                            "engine": {"competition_started": started}})
        with patch.object(v_engine, "count_local_injects", return_value=local):
            return _run(v_engine.check_injects, "http://e", session, pathlib.Path("/comp"))

    def test_held_clock_skips_without_gating(self):
        (relevant, ok, note), out = self._check(False, [])
        self.assertFalse(relevant)
        self.assertIn("not started", note)
        self.assertIn("SKIP", out)

    def test_started_clock_with_no_injects_still_fails(self):
        (relevant, ok, note), out = self._check(True, [])
        self.assertTrue(relevant)
        self.assertFalse(ok)

    def test_matching_counts_pass_untouched(self):
        (relevant, ok, note), out = self._check(True, [{"Title": "01-welcome"}])
        self.assertTrue(relevant)
        self.assertTrue(ok)
        self.assertIsNone(note)


class StrictServices(unittest.TestCase):
    def _session(self, services):
        return _Session([{"ID": 1, "Name": "team1"}], {"1": services})

    def test_all_unscored_fails_strict(self):
        services = [{"ServiceName": "web01-http", "Last10Rounds": []},
                    {"ServiceName": "web01-ssh", "Last10Rounds": []}]
        results, out = _run(v_scoreboard.check_services, "http://e", self._session(services),
                            {}, True)
        self.assertIs(results[0].status, v_model.Status.FAIL)
        self.assertIn("never have run a round", out)

    def test_pins_registered_gates_missing_pin(self):
        now = datetime.now(timezone.utc).isoformat()
        services = [{"ServiceName": "web01-http", "Last10Rounds": [_round(now)]}]
        results, out = _run(v_scoreboard.check_services, "http://e", self._session(services),
                            {}, False, {"web01-http", "web01-ssh"})
        pins = next(r for r in results if r.name == "pins_registered")
        self.assertIs(pins.status, v_model.Status.FAIL)
        self.assertIn("never registered", out)


class RoundLoop(unittest.TestCase):
    def _session(self, payload):
        return _Session(payload, {})

    def test_stopped_loop_is_fail_and_non_passing(self):
        payload = {"running": True, "current_round_time": "0001-01-01T00:00:00Z",
                   "last_round": {"StartTime": "2020-01-01T00:00:00Z"}}
        session = self._session(payload)
        session.get = lambda url, timeout=None: _Resp(payload)
        result, out = _run(v_engine.check_round_loop, "http://e", session)
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("WARN", out)
        _, passed = v_verdict.gate_verdict([result])
        self.assertFalse(passed)


    def test_paused_engine_with_real_current_time_passes(self):
        payload = {"running": False, "current_round_time": "2026-10-02T11:59:50Z",
                   "last_round": {"StartTime": "2020-01-01T00:00:00Z"}}
        session = self._session(payload)
        session.get = lambda url, timeout=None: _Resp(payload)
        result, _ = _run(v_engine.check_round_loop, "http://e", session)
        self.assertIs(result.status, v_model.Status.PASS)

    def test_unreadable_engine_is_skip(self):
        result, _ = _run(v_engine.check_round_loop, "http://e", None)
        self.assertIs(result.status, v_model.Status.SKIP_UNAVAILABLE)


MACHINES = [
    {"name": "web01-team104", "ip": "192.168.104.5",
     "configurations": ["suid-find", "www-data-shell"]},
]


def _comp_dir(machines=None):
    tmp = tempfile.TemporaryDirectory()
    comp_dir = Path(tmp.name)
    (comp_dir / "nakon-config.json").write_text(
        json.dumps({"machines": machines if machines is not None else MACHINES}))
    return tmp, comp_dir


def _state(comp_dir, payload):
    estate_state.write_flat(comp_dir, payload)


class PlantCoverage(unittest.TestCase):
    def test_missing_state_file_fails(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        result, out = _run(v_state_gates.check_plant_coverage, comp_dir)
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("coverage was never recorded", out)
        _, passed = v_verdict.gate_verdict([result])
        self.assertFalse(passed)


    def test_a_corrupt_document_refuses(self):
        # The document holds this competition's secrets and VM ownership: an unreadable one is a hard refusal, not "no state recorded".
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        estate_state.state_path(comp_dir).write_text("{not json")
        with self.assertRaises(SystemExit) as raised:
            _run(v_state_gates.check_plant_coverage, comp_dir)
        self.assertIn("corrupt", str(raised.exception))


    def test_superseded_tally_history_does_not_gate_a_clean_record(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        _state(comp_dir, {"plant_coverage_failed": {},
                          "nakon_failed_steps": [
                              "predomain: [dc01-team130] ad-acl-dcsync-win: FAILED rc=1"]})
        result, out = _run(v_state_gates.check_plant_coverage, comp_dir)
        self.assertIs(result.status, v_model.Status.PASS)
        self.assertIn("informational", out)

    def test_genuine_coverage_failures_fail(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        _state(comp_dir, {"plant_coverage_failed": {"web01-team104": ["suid-find"]},
                          "nakon_failed_steps": []})
        result, out = _run(v_state_gates.check_plant_coverage, comp_dir)
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("web01-team104: not planted: suid-find", out)


    def test_missing_record_fails_even_with_a_clean_tally(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        _state(comp_dir, {"nakon_failed_steps": []})
        result, out = _run(v_state_gates.check_plant_coverage, comp_dir)
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("never recorded", out)

    def test_stale_failure_entry_is_filtered(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        _state(comp_dir, {"plant_coverage_failed": {"web01-team104": ["legacy-config"]},
                          "nakon_failed_steps": []})
        result, _ = _run(v_state_gates.check_plant_coverage, comp_dir)
        self.assertIs(result.status, v_model.Status.PASS)

    def test_golden_stage_failure_maps_onto_team_clone(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        _state(comp_dir, {"plant_coverage_failed": {"web01-golden": ["suid-find"]},
                          "nakon_failed_steps": []})
        result, out = _run(v_state_gates.check_plant_coverage, comp_dir)
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("suid-find (golden-stage)", out)

    def test_stale_golden_entry_is_filtered(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        _state(comp_dir, {"plant_coverage_failed": {"web01-golden": ["legacy-config"]},
                          "nakon_failed_steps": []})
        result, _ = _run(v_state_gates.check_plant_coverage, comp_dir)
        self.assertIs(result.status, v_model.Status.PASS)


class Degradations(unittest.TestCase):
    def test_absent_ledger_fails_closed(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        _state(comp_dir, {"plant_coverage_failed": {}})
        result, out = _run(v_state_gates.check_degradations, comp_dir)
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("never recorded", out)
        _, passed = v_verdict.gate_verdict([result])
        self.assertFalse(passed)

    def test_missing_state_file_fails(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        result, _ = _run(v_state_gates.check_degradations, comp_dir)
        self.assertIs(result.status, v_model.Status.FAIL)

    def test_any_entry_fails_and_names_it(self):
        tmp, comp_dir = _comp_dir()
        self.addCleanup(tmp.cleanup)
        _state(comp_dir, {"degradations": [
            {"what": "red_deploy", "detail": "red01 provision FAILED"}]})
        result, out = _run(v_state_gates.check_degradations, comp_dir)
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("red_deploy: red01 provision FAILED", out)
        _, passed = v_verdict.gate_verdict([result])
        self.assertFalse(passed)


PACKET_PROFILE = {"credentials": {"out_of_scope": ["scorebot", "blackteam"]}}
LINUX_BOXES = [{"name": "web01", "ip": "192.168.104.5", "os": "ubuntu"}]
CTX = {"ssh_key_path": "/k", "scoring_engine_ip": "10.0.0.1", "vm_username": "u"}


class PacketAccounts(unittest.TestCase):
    def test_ssh_dead_is_skip(self):
        with patch.object(v_context, "ssh_via_gateway",
                          side_effect=v_model.CheckError("ssh: connect refused")):
            result, out = _run(v_packet.check_packet_accounts, CTX, PACKET_PROFILE, LINUX_BOXES)
        self.assertIs(result.status, v_model.Status.SKIP_UNAVAILABLE)
        self.assertTrue(result.gating)
        self.assertIn("SKIP", out)
        _, passed = v_verdict.gate_verdict([result])
        self.assertFalse(passed)

    def test_missing_account_fails(self):
        with patch.object(v_context, "ssh_via_gateway",
                          return_value=_proc(0, "scorebot=1\nblackteam=0\n")):
            result, out = _run(v_packet.check_packet_accounts, CTX, PACKET_PROFILE, LINUX_BOXES)
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("blackteam", out)

    def test_no_linux_box_is_skip(self):
        windows_only = [{"name": "dc01", "ip": "192.168.104.6", "os": "windows"}]
        result, _ = _run(v_packet.check_packet_accounts, CTX, PACKET_PROFILE, windows_only)
        self.assertIs(result.status, v_model.Status.SKIP_UNAVAILABLE)

    def test_every_team_gets_probed_not_just_the_first(self):
        two_teams = [{"name": "web01-team104", "ip": "192.168.104.5", "os": "ubuntu"},
                     {"name": "web01-team105", "ip": "192.168.105.5", "os": "ubuntu"}]
        seen = []

        def fake(ctx, ip, cmd, timeout=60):
            seen.append(ip)
            return _proc(0, "scorebot=1\nblackteam=0\n" if ip.endswith(".105.5")
                         else "scorebot=1\nblackteam=1\n")
        with patch.object(v_context, "ssh_via_gateway", side_effect=fake):
            result, out = _run(v_packet.check_packet_accounts, CTX, PACKET_PROFILE, two_teams)
        self.assertEqual(sorted(seen), ["192.168.104.5", "192.168.105.5"])
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("web01-team105", out)
        self.assertIn("blackteam", out)

    def test_one_unprobed_team_is_a_skip_not_a_pass(self):
        two_teams = [{"name": "web01-team104", "ip": "192.168.104.5", "os": "ubuntu"},
                     {"name": "web01-team105", "ip": "192.168.105.5", "os": "ubuntu"}]

        def fake(ctx, ip, cmd, timeout=60):
            if ip.endswith(".105.5"):
                raise v_model.CheckError("ssh: connect refused")
            return _proc(0, "scorebot=1\nblackteam=1\n")
        with patch.object(v_context, "ssh_via_gateway", side_effect=fake):
            result, out = _run(v_packet.check_packet_accounts, CTX, PACKET_PROFILE, two_teams)
        self.assertIs(result.status, v_model.Status.SKIP_UNAVAILABLE)
        self.assertIn("web01-team105", out)


SURVIVAL_BOXES = [
    {"name": "web01-team104", "ip": "192.168.104.5", "configurations": ["suid-find"]},
    {"name": "web01-team105", "ip": "192.168.105.5", "configurations": ["suid-find"]},
]
PRESENT_OUT = "-rwsr-xr-x 1 root root 12345 /usr/bin/find\n"
ABSENT_OUT = "-rwxr-xr-x 1 root root 12345 /usr/bin/find\n"


class MisconfigSurvival(unittest.TestCase):
    def _run_with_outputs(self, outputs_by_ip):
        def fake(ctx, ip, cmd, timeout=60):
            value = outputs_by_ip.get(ip)
            if value is None:
                raise v_model.CheckError("ssh: connect refused")
            return _proc(0, value)
        with patch.object(v_context, "ssh_via_gateway", side_effect=fake):
            with tempfile.TemporaryDirectory() as d:
                return _run(v_misconfig.check_misconfig, CTX, SURVIVAL_BOXES, Path(d))

    def test_a_single_team_unconfirmed_fails(self):
        with tempfile.TemporaryDirectory() as d, \
                patch.object(v_context, "ssh_via_gateway", return_value=_proc(0, ABSENT_OUT)):
            result, _ = _run(v_misconfig.check_misconfig, CTX, SURVIVAL_BOXES[:1], Path(d))
        self.assertIs(result.status, v_model.Status.FAIL)


FORWARD_OK = "-A FORWARD -s 192.168.0.0/16 -d 192.168.0.0/16 -j DROP\n"
TEAMS = {"team1": {"identifier": 104}, "team2": {"identifier": 105}}
ISO_BOXES = [
    {"name": "web01-team104", "ip": "192.168.104.5", "os": "ubuntu"},
    {"name": "web01-team105", "ip": "192.168.105.5", "os": "ubuntu"},
]


class IsolationDecisionTable(unittest.TestCase):
    def _run(self, *, rule=FORWARD_OK, forward_rc=0, engine_exc=None,
             cross="blocked", cross_exc=None, internet="ok", liveness="live",
             teams=TEAMS, boxes=ISO_BOXES):
        def fake_engine(ctx, cmd, timeout=30):
            if engine_exc:
                raise v_model.CheckError(engine_exc)
            if "iptables" in cmd:
                return _proc(forward_rc, rule, "")
            if liveness == "live":
                return _proc(0, "RC=0\n", "")
            if liveness == "dead":
                return _proc(0, "RC=1\n", "")
            raise v_model.CheckError("engine ssh broke")

        def fake_gateway(ctx, ip, cmd, timeout=60):
            if "/dev/tcp/1.1.1.1/443" in cmd:
                if internet == "ok":
                    return _proc(0, "RC=0\n", "")
                if internet == "fail":
                    return _proc(0, "RC=1\n", "")
                raise v_model.CheckError("control ssh broke")
            if cross_exc:
                raise v_model.CheckError(cross_exc)
            return _proc(0, "RC=0\n" if cross == "reachable" else "RC=1\n", "")

        with patch.object(v_context, "ssh_to_engine", side_effect=fake_engine), \
             patch.object(v_context, "ssh_via_gateway", side_effect=fake_gateway):
            return _run(v_isolation.check_isolation, CTX, teams, boxes)

    def test_rule_absent_fails(self):
        result, out = self._run(rule="-A FORWARD -j ACCEPT\n")
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("no DROP rule covering", out)

    def test_rule_present_target_reachable_fails(self):
        result, out = self._run(cross="reachable")
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("CAN reach", out)

    def test_target_closed_is_skip(self):
        result, out = self._run(liveness="dead")
        self.assertIs(result.status, v_model.Status.SKIP_UNAVAILABLE)
        self.assertIn("dead box and a blocked one look identical", out)
        _, passed = v_verdict.gate_verdict([result])
        self.assertFalse(passed)

    def test_verifier_dead_is_skip(self):
        result, _ = self._run(cross_exc="ssh: connect refused")
        self.assertIs(result.status, v_model.Status.SKIP_UNAVAILABLE)


    def test_engine_dead_is_fail(self):
        result, _ = self._run(engine_exc="engine unreachable")
        self.assertIs(result.status, v_model.Status.FAIL)

    def test_forward_read_failure_is_fail(self):
        result, _ = self._run(forward_rc=1)
        self.assertIs(result.status, v_model.Status.FAIL)

    def test_control_failure_is_skip(self):
        result, out = self._run(internet="fail")
        self.assertIs(result.status, v_model.Status.SKIP_UNAVAILABLE)
        self.assertIn("over-blocking", out)


    def test_blocked_with_live_target_and_control_passes(self):
        result, out = self._run()
        self.assertIs(result.status, v_model.Status.PASS)
        self.assertIn("blocked as expected", out)

    def test_team_without_identifier_does_not_crash(self):
        result, _ = self._run(teams={"team1": {}, "team2": {"identifier": 105}})
        self.assertIs(result.status, v_model.Status.PASS)


    def test_rule_must_cover_derived_subnets(self):
        result, _ = self._run(
            rule="-A FORWARD -s 192.168.104.0/24 -d 192.168.105.0/24 -j DROP\n")
        self.assertIs(result.status, v_model.Status.FAIL)


class TriStateVerdict(unittest.TestCase):
    def test_skip_is_not_passing(self):
        results = [v_model.gate_pass("a"), v_model.gate_skip("b")]
        gate, passed = v_verdict.gate_verdict(results)
        self.assertFalse(passed)
        self.assertEqual(gate, {"a": True, "b": False})

    def test_allow_unverified_waives_a_named_skip(self):
        results = [v_model.gate_pass("a"), v_model.gate_skip("b")]
        gate, passed = v_verdict.gate_verdict(results, ["b"])
        self.assertTrue(passed)
        self.assertEqual(gate["b"], False)

    def test_fail_is_never_waivable(self):
        results = [v_model.gate_fail("isolation")]
        self.assertFalse(v_verdict.gate_verdict(results, ["isolation"])[1])

    def test_non_gating_result_is_excluded_from_the_verdict(self):
        results = [v_model.gate_pass("a"), v_model.gate_fail("b", gating=False)]
        gate, passed = v_verdict.gate_verdict(results)
        self.assertTrue(passed)
        self.assertNotIn("b", gate)


class RedTeamsReachability(unittest.TestCase):
    CTX = {"ssh_key_path": "/tmp/key"}

    def _boxes(self, *teams):
        return [{"name": f"box-{ident}-{last}", "ip": f"192.168.{ident}.{last}"}
                for ident, last in teams]

    def _run(self, boxes, reachable, calls=None):
        def fake_run(cmd, **kw):
            target = cmd[-1].split("/dev/tcp/")[1].split("/")[0]
            if calls is not None:
                calls.append(target)
            ok = target in reachable
            return _proc(returncode=0 if ok else 1, stdout="RED-OK\n" if ok else "")
        with patch.object(subprocess, "run", side_effect=fake_run):
            return v_red.check_red_teams(self.CTX, boxes, "10.0.0.196")


    def test_one_unreachable_team_fails_even_if_the_rest_are_fine(self):
        boxes = self._boxes((221, 2), (225, 2))
        res = self._run(boxes, {"192.168.221.2"})
        self.assertIs(res.status, v_model.Status.FAIL)
        self.assertIn("team225", res.detail)

    def test_a_team_with_no_usable_ip_is_not_counted_as_reachable(self):
        boxes = [{"name": "a", "ip": "192.168.221.2"}, {"name": "b", "ip": ""},
                 {"name": "c"}]
        res = self._run(boxes, {"192.168.221.2"})
        self.assertIs(res.status, v_model.Status.PASS)
        self.assertIn("1 teams", res.detail)

    def test_no_ip_bearing_boxes_is_a_skip_never_a_pass(self):
        res = self._run([{"name": "a", "ip": ""}], set())
        self.assertIs(res.status, v_model.Status.SKIP_UNAVAILABLE)


    def test_falls_through_to_the_next_box_before_failing_a_team(self):
        boxes = self._boxes((221, 2), (221, 3))
        calls = []
        res = self._run(boxes, {"192.168.221.3"}, calls=calls)
        self.assertIs(res.status, v_model.Status.PASS)
        self.assertEqual(calls, ["192.168.221.2", "192.168.221.3"])

    def test_ssh_spawn_failure_is_a_skip_not_a_fail(self):
        with patch.object(subprocess, "run", side_effect=OSError("no ssh")):
            res = v_red.check_red_teams(self.CTX, self._boxes((221, 2)), "10.0.0.196")
        self.assertIs(res.status, v_model.Status.SKIP_UNAVAILABLE)


class MainSummaryWiring(unittest.TestCase):
    def _comp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        comp_dir = Path(tmp.name)
        (comp_dir / "teams.json").write_text(json.dumps(
            {"team1": {"identifier": 104, "password": "pw"}}))
        (comp_dir / "nakon-config.json").write_text(json.dumps({"machines": []}))
        return comp_dir

    def _run_main(self, comp_dir, extra=()):
        patches = [
            patch.object(v_context, "read_estate_ctx",
                         side_effect=v_model.CheckError("verification unavailable")),
            patch.object(v_scoreboard, "check_logins", return_value=(True, object())),
            patch.object(v_scoreboard, "check_services",
                         return_value=[v_model.gate_pass("services", gating=False)]),
            patch.object(v_isolation, "check_isolation", return_value=v_model.gate_skip("isolation")),
            patch.object(v_misconfig, "check_misconfig",
                         return_value=v_model.gate_pass("misconfig")),
            patch.object(v_engine, "check_injects", return_value=(False, True, None)),
            patch.object(v_engine, "check_round_loop", return_value=v_model.gate_pass("round_loop")),
            patch.object(v_state_gates, "check_plant_coverage",
                         return_value=v_model.gate_skip("plant_coverage")),
            patch.object(v_state_gates, "check_degradations",
                         return_value=v_model.gate_pass("degradations")),
            patch.object(v_domains, "check_domains",
                         return_value=v_model.gate_skip("domains", gating=False)),
            patch.dict(os.environ, {"TEZ_PROXMOX_ENDPOINT": "https://pve.invalid:8006"}),
            patch.object(sys, "argv",
                         ["verify-competition.py", str(comp_dir), "--engine-ip",
                          "10.0.0.1", *extra]),
        ]
        out = io.StringIO()
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with contextlib.redirect_stdout(out):
            rc = v_cli.main()
        return rc, out.getvalue()

    def test_skip_fails_the_exit_code_and_summary_agrees(self):
        comp_dir = self._comp()
        rc, out = self._run_main(comp_dir)
        self.assertEqual(rc, 1)
        self.assertIn(f"{'isolation':<18}: SKIP", out)
        self.assertIn(f"{'plant_coverage':<18}: SKIP", out)
        self.assertIn("RESULT: FAIL", out)


class StateDocumentMissing(unittest.TestCase):
    def test_missing_document_names_the_workspace_not_a_binary(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(v_model.CheckError) as raised:
                v_context.read_estate_ctx(Path(td))
        self.assertIn("no state document", str(raised.exception))


if __name__ == "__main__":
    unittest.main()


class RemoteAccessSnatRetry(unittest.TestCase):
    def _check(self, samples):
        import verifier.remote_access as v_ra
        calls = {"n": 0}

        def fake_ssh(ctx, cmd, timeout=30):
            i = min(calls["n"], len(samples) - 1)
            calls["n"] += 1
            return SimpleNamespace(returncode=0, stdout=samples[i], stderr="")

        clock = {"t": 0.0}
        with patch.object(v_ra.estate_state, "load_flat",
                          return_value={"remote_access": {"enabled": True, "comp_id": "c"}}), \
             patch.object(v_ra.config, "active",
                          return_value=SimpleNamespace(
                              headscale=SimpleNamespace(url="https://hs.example"))), \
             patch.object(v_ra.remote_access_ops, "engine_tailscale_enrolled",
                          return_value=True), \
             patch.object(v_ra.remote_access_ops, "verify_remote_access",
                          return_value=(True, [])), \
             patch.object(v_ra.context, "ssh_to_engine", side_effect=fake_ssh), \
             patch.object(v_ra.time, "time", lambda: clock["t"]), \
             patch.object(v_ra.time, "sleep",
                          lambda s: clock.__setitem__("t", clock["t"] + s)):
            return v_ra.check_remote_access("/tmp/x", {"team1": {"identifier": "151"}}, {}), calls

    def test_a_gap_inside_the_re_assert_cycle_is_not_a_failure(self):
        result, calls = self._check(["MISSING151\n", "MISSING151\n", "ok151\n"])
        self.assertIs(result.status, v_model.Status.PASS)
        self.assertEqual(calls["n"], 3)

    def test_a_rule_that_stays_gone_still_fails(self):
        result, _ = self._check(["MISSING151\n"])
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("SNAT", result.detail)


class HeldRangeWithoutPreflight(HeldRangePins):
    def test_a_range_that_never_started_skips_the_pin_gate(self):
        session = _Session([{"ID": 1, "Name": "team1"}], {"1": None, "preflight": None,
                                                          "engine": {"competition_started": False}})
        results, out = _run(v_scoreboard.check_services, "http://e", session, {}, False,
                            {"web01-ssh"})
        pins = next(r for r in results if r.name == "pins_registered")
        self.assertIs(pins.status, v_model.Status.SKIP_UNAVAILABLE)
        self.assertFalse(pins.gating)
        self.assertIn("has not started", out)

    def test_a_started_range_still_fails_missing_pins(self):
        session = _Session([{"ID": 1, "Name": "team1"}], {"1": None, "preflight": None,
                                                          "engine": {"competition_started": True}})
        results, _ = _run(v_scoreboard.check_services, "http://e", session, {}, False,
                          {"web01-ssh"})
        pins = next(r for r in results if r.name == "pins_registered")
        self.assertIs(pins.status, v_model.Status.FAIL)


class BlueToRedIsolationProbe(unittest.TestCase):
    def _probe(self, replies):
        calls = []

        def fake_ssh(_ctx, ip, cmd, timeout=60):
            calls.append((ip, cmd))
            return _proc(*replies.pop(0))

        with patch.object(v_red.context, "ssh_via_gateway", side_effect=fake_ssh):
            verdict, detail = v_red._blue_to_red_blocked(
                {}, "192.168.1.10", "10.0.0.241", "10.200.0.10")
        return verdict, detail, calls

    def test_both_addresses_blocked_with_a_live_egress_is_a_pass(self):
        verdict, detail, calls = self._probe(
            [(0, "RC=1"), (0, "RC=124"), (0, "RC=0")])
        self.assertIs(verdict, True, detail)
        self.assertEqual(len(calls), 3)
        self.assertIn("10.0.0.241", detail)
        self.assertIn("10.200.0.10", detail)

    def test_reaching_red01_mgmt_is_a_fail(self):
        verdict, detail, _ = self._probe([(0, "RC=0")])
        self.assertIs(verdict, False)
        self.assertIn("management", detail)

    def test_reaching_the_red_segment_is_a_fail(self):
        verdict, _detail, _ = self._probe([(0, "RC=1"), (0, "RC=0")])
        self.assertIs(verdict, False)

    def test_blocked_without_an_egress_control_is_unproven(self):
        verdict, _detail, _ = self._probe([(0, "RC=1"), (0, "RC=1"), (1, "")])
        self.assertIsNone(verdict)

    def test_a_non_ipv4_red_address_is_refused_before_any_probe(self):
        calls = []
        with patch.object(v_red.context, "ssh_via_gateway",
                          side_effect=lambda *a, **k: calls.append(a)):
            verdict, _detail = v_red._blue_to_red_blocked(
                {}, "192.168.1.10", "1.2.3.4; id", "10.200.0.10")
        self.assertIsNone(verdict)
        self.assertEqual(calls, [])
