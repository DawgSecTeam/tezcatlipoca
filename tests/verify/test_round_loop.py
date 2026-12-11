"""One definition of "the scoring loop is stopped": `engine/round_loop.py`, shared by verify's gate and the engine watchdog."""

import base64
import re
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from engine import round_loop  # noqa: E402

ZERO = "0001-01-01T00:00:00Z"
NOW = datetime(2026, 10, 2, 12, 0, 0, tzinfo=timezone.utc)


def _engine(running=True, current=ZERO, started_min_ago=0, competition_started=True):
    payload = {"running": running, "current_round_time": current,
               "competition_started": competition_started}
    if started_min_ago is not None:
        started = NOW - timedelta(minutes=started_min_ago)
        payload["last_round"] = {"StartTime": started.strftime("%Y-%m-%dT%H:%M:%SZ")}
    return payload


# The signature these pin: an engine VM reboot restores containers but not the round loop — the
# API reports not-paused, a Go zero current_round_time, and a stale last_round.StartTime.
class RoundLoopState(unittest.TestCase):
    def state(self, payload, **kw):
        return round_loop.round_loop_state(payload, now=NOW, **kw)["state"]

    def test_a_paused_engine_with_a_real_round_is_not_stale(self):
        current = (NOW - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(self.state(_engine(running=False, current=current,
                                            started_min_ago=600)), round_loop.PAUSED)

    def test_paused_engine_with_zero_time_and_stale_round_is_stale(self):
        self.assertEqual(self.state(_engine(running=False, started_min_ago=30)),
                         round_loop.STALE)

    def test_paused_engine_with_zero_time_and_fresh_round_is_paused(self):
        self.assertEqual(self.state(_engine(running=False, started_min_ago=1)),
                         round_loop.PAUSED)

    def test_a_real_current_round_time_means_advancing(self):
        current = (NOW - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(self.state(_engine(current=current, started_min_ago=90)),
                         round_loop.ADVANCING)

    def test_zero_time_with_a_fresh_start_is_only_pending(self):
        # Delay+Jitter means a fresh deploy legitimately has no scored round yet.
        self.assertEqual(self.state(_engine(started_min_ago=1)), round_loop.PENDING)

    def test_zero_time_with_an_old_start_is_stale(self):
        self.assertEqual(self.state(_engine(started_min_ago=30)), round_loop.STALE)

    def test_the_boundary_is_the_freshness_window_not_a_guess(self):
        window_min = (round_loop.FRESHNESS_ROUNDS * round_loop.ROUND_DELAY_SECONDS) / 60
        just_inside = _engine(started_min_ago=0)
        just_inside["last_round"]["StartTime"] = (
            NOW - timedelta(minutes=window_min) + timedelta(seconds=1)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        just_outside = _engine(started_min_ago=0)
        just_outside["last_round"]["StartTime"] = (
            NOW - timedelta(minutes=window_min) + timedelta(seconds=-1)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(self.state(just_inside), round_loop.PENDING)
        self.assertEqual(self.state(just_outside), round_loop.STALE)

    def test_a_missing_start_time_cannot_be_judged(self):
        # An absent last round is not evidence of a stopped loop: stays ADVANCING.
        payload = {"running": True, "current_round_time": ZERO}
        self.assertEqual(self.state(payload), round_loop.ADVANCING)

    def test_a_junk_payload_is_unknown_not_stale(self):
        for payload in (None, "nope", [], {}):
            self.assertEqual(self.state(payload), round_loop.UNKNOWN)

    def test_age_is_reported_so_callers_do_not_re_derive_it(self):
        result = round_loop.round_loop_state(_engine(started_min_ago=30), now=NOW)
        self.assertAlmostEqual(result["age_seconds"], 1800, delta=2)

    def test_is_stale_is_the_single_question(self):
        self.assertTrue(round_loop.is_stale(_engine(started_min_ago=30), now=NOW))
        self.assertFalse(round_loop.is_stale(_engine(started_min_ago=1), now=NOW))
        self.assertTrue(round_loop.is_stale(_engine(running=False, started_min_ago=30),
                                           now=NOW))
        current = (NOW - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertFalse(round_loop.is_stale(_engine(running=False, current=current,
                                                    started_min_ago=30), now=NOW))

    def test_a_naive_now_is_accepted(self):
        result = round_loop.round_loop_state(_engine(started_min_ago=30),
                                             now=datetime(2026, 10, 2, 12, 0, 0))
        self.assertEqual(result["state"], round_loop.STALE)


class HealActions(unittest.TestCase):
    def actions(self, payload):
        return round_loop.heal_actions(payload, now=NOW)

    def test_a_stale_started_loop_gets_the_two_posts_in_order(self):
        self.assertEqual(
            self.actions(_engine(started_min_ago=30)),
            [("/api/competition/start", {"started": True}),
             ("/api/engine/pause", {"pause": False})])

    def test_a_stale_paused_engine_is_healed(self):
        self.assertEqual(len(self.actions(_engine(running=False, started_min_ago=30))), 2)

    def test_an_unstarted_competition_is_never_started(self):
        # A held pre-T0 range stays held, whatever the loop looks like.
        for payload in (_engine(started_min_ago=30, competition_started=False),
                        _engine(running=False, started_min_ago=30,
                                competition_started=False),
                        {"running": False, "current_round_time": ZERO}):
            self.assertEqual(self.actions(payload), [])

    def test_every_non_stale_state_is_left_alone(self):
        current = (NOW - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        payloads = [
            _engine(running=False, current=current, started_min_ago=600),   # PAUSED
            _engine(started_min_ago=1),                                    # PENDING
            _engine(current=current, started_min_ago=90),                  # ADVANCING
            None, "nope", {},                                              # UNKNOWN
        ]
        for payload in payloads:
            self.assertEqual(self.actions(payload), [])


class HealthcheckRoundLoopHeal(unittest.TestCase):
    def test_healthcheck_script_calls_the_helper_and_keeps_the_existing_checks(self):
        from engine.engine_health_ops import healthcheck_script
        script = healthcheck_script()
        self.assertIn("/usr/local/sbin/range-round-loop-heal.py", script)
        for check in ("quotient-containers", "quotient-api", "isolation-rule", "nat-rule"):
            self.assertIn(check, script)

    def test_helper_reads_the_engine_config_and_applies_heal_actions(self):
        from engine.engine_health_ops import round_loop_heal_script
        script = round_loop_heal_script()
        self.assertIn("/opt/quotient/config/event.conf", script)
        self.assertIn("heal_actions", script)
        self.assertIn("/api/login", script)
        self.assertIn("/api/engine", script)
        for line in script.splitlines():
            if "log(" in line:
                for secret in ("password", "username", "config"):
                    self.assertNotIn(secret, line)

    def test_install_writes_the_helper_and_the_canonical_classifier(self):
        from engine import engine_health_ops
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(engine_health_ops.subprocess, "run", side_effect=fake_run):
            engine_health_ops.install_range_healthcheck(
                {"ssh_key_path": "/k", "scoring_engine_ip": "10.0.0.10",
                 "vm_username": "ubuntu"})
        remote = calls[0][-1]
        for path in ("/usr/local/sbin/range-healthcheck.sh",
                     "/usr/local/sbin/range-round-loop-heal.py",
                     "/usr/local/lib/tezcatlipoca/round_loop.py",
                     "/etc/systemd/system/range-healthcheck.service",
                     "/etc/systemd/system/range-healthcheck.timer"):
            self.assertIn(path, remote)
        blobs = re.findall(r"echo '([A-Za-z0-9+/=]+)' \| base64 -d", remote)
        decoded = [base64.b64decode(blob).decode() for blob in blobs]
        self.assertIn(engine_health_ops.round_loop_heal_script(), decoded)
        self.assertIn(engine_health_ops.healthcheck_script(), decoded)
        self.assertIn((_REPO / "engine" / "round_loop.py").read_text(encoding="utf-8"),
                      decoded)


class ParseRfc3339(unittest.TestCase):
    def test_parses_the_z_suffix(self):
        self.assertEqual(round_loop.parse_rfc3339("2026-10-02T12:00:00Z").year, 2026)

    def test_absent_or_junk_is_none(self):
        for value in (None, "", "not-a-date", 17):
            self.assertIsNone(round_loop.parse_rfc3339(value))


if __name__ == "__main__":
    unittest.main()


class GcpDockerEgressMask(unittest.TestCase):
    """GCE's fabric drops egress whose source the NIC does not own: Quotient's
    containerized checks need their team-bound egress SNATed as the engine
    (live gcp-acc21: SMTP checks timed out while :25 answered from the host)."""

    def test_the_pair_is_gcp_only(self):
        from engine.engine_health_ops import gcp_docker_egress_pair
        self.assertEqual(gcp_docker_egress_pair("proxmox"), "")
        self.assertEqual(gcp_docker_egress_pair(""), "")
        pair = gcp_docker_egress_pair("gcp")
        self.assertIn("-s 172.16.0.0/12 -d 192.168.0.0/16 -j MASQUERADE 2>/dev/null ||", pair)
        self.assertIn("sudo iptables -t nat -A POSTROUTING -s 172.16.0.0/12", pair)

    def test_healthcheck_asserts_the_rule_on_gcp_only(self):
        from engine import engine_health_ops
        gcp = engine_health_ops.healthcheck_script("gcp")
        self.assertIn("docker-egress MASQUERADE missing from POSTROUTING", gcp)
        self.assertIn("-s 172.16.0.0/12 -d 192.168.0.0/16 -j MASQUERADE", gcp)
        pve = engine_health_ops.healthcheck_script()
        self.assertNotIn("docker-egress", pve)

    def test_bootstrap_installs_egress_rule_immediately_and_in_the_timer_script(self):
        from engine import engine_bootstrap_ops as bo

        rule = "iptables -t nat -A POSTROUTING -s 172.16.0.0/12 -d 192.168.0.0/16 -j MASQUERADE"
        for platform in ("gcp", "proxmox"):
            with self.subTest(platform=platform):
                with patch.object(bo, "_run_engine_cmd") as run, \
                     patch.object(bo, "install_range_healthcheck"):
                    bo._install_firewall_and_healthcheck({"platform": platform})
                commands = {call.kwargs["step"]: call.args[1] for call in run.call_args_list}
                restore = base64.b64decode(
                    commands["restore forwarding rules"].split("'")[1]).decode()
                install = commands["install range-firewall unit+timer"]
                script = base64.b64decode(install.split("'")[1]).decode()
                self.assertEqual(rule in restore, platform == "gcp")
                self.assertEqual(rule in script, platform == "gcp")

    def test_zero_start_time_is_not_a_2025_year_old_round(self):
        """The Go zero time on last_round.StartTime must not become an age.

        verifier/engine.py prints "last round {age_min:.0f} min ago". An unclamped zero value
        is ~2025 years, which is 1,065,493,565 minutes — the number on a range page that sent
        an operator hunting a round that never happened. A zero StartTime means no round has
        completed, which is exactly what an absent value means.
        """
        payload = {"running": True, "current_round_time": ZERO,
                   "last_round": {"ID": 0, "StartTime": ZERO}}
        verdict = round_loop.round_loop_state(payload, now=NOW)
        self.assertIsNone(verdict["age_seconds"], verdict)
        self.assertIsNone(verdict["started"], verdict)
        self.assertNotEqual(verdict["age_seconds"], 1065493565 * 60, verdict)

    def test_a_real_start_time_still_ages(self):
        """The clamp must not blind the stopped-loop detection."""
        payload = {"running": False, "current_round_time": ZERO,
                   "last_round": {"ID": 7, "StartTime": "2026-09-30T12:00:00Z"}}
        verdict = round_loop.round_loop_state(payload, now=NOW)
        self.assertEqual(verdict["state"], round_loop.STALE, verdict)
        self.assertAlmostEqual(verdict["age_seconds"], 2 * 86400, delta=5)
