"""remote_access_ops: policy/firewall renderers (golden), roster validation, and the
headscale IO paths against a patched _hs_ssh/hs_json — all offline."""

import json
import re
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from net import remote_access_ops as ra  # noqa: E402
from estate import state as estate_state  # noqa: E402


COMPS_ONE = [{"comp_id": "cde-2026", "engine_ip": "10.0.0.248",
              "teams": [{"identifier": "101", "participants": ["alice", "bob"]},
                        {"identifier": "102", "participants": []}]}]

COMPS_TWO = [{"comp_id": "cde-2026", "engine_ip": "10.0.0.248",
              "teams": [{"identifier": "101", "participants": ["alice"]}]},
             {"comp_id": "scrim-two", "engine_ip": "10.0.0.250",
              "teams": [{"identifier": "130", "participants": ["carol"]}]}]

FULL_ACCESS = ["cyberrange-infra@", "hnasher1@", "dipam1@", "sdavis24@", "ckegly@"]


class RenderPolicyTest(unittest.TestCase):

    def test_participant_team_gets_scoped_grants(self):
        text = ra.render_policy(FULL_ACCESS, COMPS_ONE)
        # participants keyed by USERNAME (@-form), not node tag
        self.assertIn('"comp-cde-2026-alice@"', text)
        self.assertIn('"comp-cde-2026-bob@"', text)
        self.assertIn('{"src": ["comp-cde-2026-alice@", "comp-cde-2026-bob@"], '
                      '"dst": ["192.168.101.0/24"], "ip": ["*"]},', text)
        self.assertIn('"dst": ["10.0.0.248"], "ip": ["80"]},', text)
        # team 102 has no participants: no grant lines
        self.assertNotIn("192.168.102.0/24", text)
        self.assertEqual(text.count('"src"'), 3)

    def test_preserved_grants_carry_their_groups(self):
        # A preserved grant naming group:team-friends is invalid without that group's
        # definition — headscale's policy check refuses the whole file ("group not
        # defined in policy"), so the render must emit the preserved groups too
        # (live: run-ee2f342f preserved the grant and still failed validation).
        grants = [{"src": ["group:team-friends", "group:alumni"],
                   "dst": ["192.168.100.0/24"], "ip": ["*"]}]
        groups = {"group:team-friends": ["amerrym1@", "cbrock2@"],
                  "group:alumni": ["jgorsch2@"]}
        text = ra.render_policy(FULL_ACCESS, COMPS_ONE,
                                preserved_grants=grants, preserved_groups=groups)
        self.assertIn('"group:team-friends": ["amerrym1@", "cbrock2@"]', text)
        self.assertIn('"group:alumni": ["jgorsch2@"]', text)
        self.assertIn('"group:team-friends", "group:alumni"', text)
        # the full-access group is always present exactly once (definition + its grant)
        self.assertEqual(text.count('"group:full-access"'), 2)

    def test_empty_preserved_group_renders_as_empty_array(self):
        # An empty group rendered as [,] and huJSON refused the whole policy
        # ("invalid character ',' at start of value", run-ee52bf26); dropping the
        # group instead stranded its grant ("group not defined", run-e9fdca98).
        # An empty group is valid headscale, so it renders []: grant intact.
        grants = [{"src": ["group:alumni"], "dst": ["192.168.100.0/24"], "ip": ["*"]}]
        text = ra.render_policy(FULL_ACCESS, COMPS_ONE, preserved_grants=grants,
                                preserved_groups={"group:alumni": []})
        self.assertNotIn("[,]", text)
        self.assertIn('"group:alumni": []', text)
        self.assertIn('"group:alumni"', text)  # the grant stays too

    def test_a_grant_keeps_its_live_groups_when_one_is_gone(self):
        # The club row is ONE grant naming two groups:
        #   ["group:team-friends", "group:alumni"] -> 192.168.100.0/24
        # When the ldap sync empties group:alumni, only that name is dead. Dropping the whole
        # row would revoke team-friends too -- the 2026-10-23 regression (team-friends
        # default-DENIED until hand-restored). The row is narrowed instead: live group kept,
        # dead name removed.
        policy = {
            "groups": {"group:team-friends": ["amerrym1@"], "group:full-access": ["x@"]},
            "grants": [{"src": ["group:team-friends", "group:alumni"],
                        "dst": ["192.168.100.0/24"], "ip": ["*"]}],
        }
        with patch.object(ra, "_read_live_policy", return_value=policy):
            groups, preserved = ra._read_live_grants()
        self.assertEqual(len(preserved), 1, "the grant must survive — team-friends still exists")
        self.assertEqual(preserved[0]["src"], ["group:team-friends"])
        self.assertEqual(preserved[0]["dst"], ["192.168.100.0/24"])
        self.assertNotIn("group:alumni", preserved[0]["src"])

    def test_a_grant_whose_every_group_is_gone_is_dropped(self):
        policy = {
            "groups": {"group:full-access": ["x@"]},
            "grants": [{"src": ["group:alumni"], "dst": ["192.168.100.0/24"], "ip": ["*"]}],
        }
        with patch.object(ra, "_read_live_policy", return_value=policy):
            groups, preserved = ra._read_live_grants()
        self.assertEqual(preserved, [], "a grant with no live source can never match")

    def test_grant_naming_an_undefined_group_gets_a_definition(self):
        # The live file had a grant naming group:alumni while its `groups` block defined only
        # full-access and team-friends. Re-emitting that faithfully produced an illegal policy:
        #   parsing policy: group not defined in policy: "group:alumni"   (run-06274eab)
        # Every group a preserved grant names must therefore get a definition, defaulting to no
        # members (undefined and empty mean the same thing to headscale, so access is unchanged).
        grants = [{"src": ["group:team-friends", "group:alumni"],
                   "dst": ["192.168.100.0/24"], "ip": ["*"]}]
        text = ra.render_policy(FULL_ACCESS, COMPS_ONE, preserved_grants=grants,
                                preserved_groups={"group:team-friends": ["amerrym1@"]})
        self.assertIn('"group:alumni": []', text)
        self.assertIn('"group:team-friends": ["amerrym1@"]', text)
        # and the policy has no dangling group reference
        import json as _json
        stripped = "\n".join(line for line in text.splitlines()
                              if not line.lstrip().startswith("//"))
        stripped = re.sub(r",(\s*[\]}])", r"\1", stripped)
        data = _json.loads(stripped)
        named = {s for g in data["grants"] for s in g.get("src", [])
                 if s.startswith("group:")}
        self.assertEqual(sorted(n for n in named if n not in data["groups"]), [])

    def test_no_preserved_groups_renders_the_foundation_shape(self):
        text = ra.render_policy(FULL_ACCESS, COMPS_ONE)
        self.assertIn('"group:full-access"', text)
        self.assertNotIn("team-friends", text)





class FirewallScriptTest(unittest.TestCase):

    def test_satellite_teams_snat_to_engine_mgmt(self):
        text = ra.remote_access_firewall_script(["101"], ["130"], "10.0.0.248")
        self.assertIn("-d 192.168.130.0/24 -j SNAT --to-source 10.0.0.248", text)
        self.assertIn("-d 192.168.101.0/24 -j SNAT --to-source 192.168.101.1", text)
        self.assertEqual(text.count("-C FORWARD"), 1)  # one blanket tailnet accept



class LoadRosterTest(unittest.TestCase):

    def test_valid_roundtrip_and_normalization(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "people.json").write_text(
                json.dumps({"team1": ["Alice Smith", "BOB"], "team2": ["Carol"]}))
            roster = ra.load_roster(Path(td))
        self.assertEqual(roster, {"team1": ["alice-smith", "bob"], "team2": ["carol"]})

    def test_bad_name_refused(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "people.json").write_text('{"team1": ["bad name!"]}')
            with self.assertRaises(SystemExit):
                ra.load_roster(Path(td))

    def test_duplicate_refused(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "people.json").write_text('{"team1": ["alice"], "team2": ["alice"]}')
            with self.assertRaises(SystemExit):
                ra.load_roster(Path(td))

    def test_unknown_team_refused(self):
        ctx = SimpleNamespace(comp_dir=Path(tempfile.mkdtemp()), teams={"team1": {"identifier": 101}})
        (ctx.comp_dir / "people.json").write_text('{"team9": ["alice"]}')
        with self.assertRaises(SystemExit):
            ra._comp_teams(ctx)



@contextmanager
def _hs_patch(routes=None, nodes=None, users=None, policy_text="", settle=0):
    # patches both IO surfaces (hs_json and hs_cli) — offline, no sshpass anywhere
    def fake_hs_json(args, timeout=90, check=True):
        if args.startswith("nodes list-routes"):
            if isinstance(routes, list) or routes is None:
                return routes or []
            return next(routes) or []
        if args.startswith("nodes list"):
            return nodes or []
        if args.startswith("users list"):
            return users or []
        raise AssertionError(f"unexpected hs_json call: {args}")

    def fake_hs_cli(args, timeout=90, check=True):
        return SimpleNamespace(returncode=0, stdout=policy_text, stderr="")

    with patch.object(ra, "hs_json", side_effect=fake_hs_json), \
            patch.object(ra, "ROUTE_SETTLE_S", settle), \
            patch.object(ra, "hs_cli", side_effect=fake_hs_cli):
        yield


class RouteConflictTest(unittest.TestCase):
    def test_foreign_router_conflicts(self):
        routes = [{"name": "eng-other-comp",
                   "approved_routes": ["192.168.101.0/24"], "subnet_routes": []}]
        with _hs_patch(routes=routes):
            found = ra.route_conflicts("mine", ["101", "102"])
        self.assertEqual(found, ["192.168.101.0/24 advertised by 'eng-other-comp'"])

    def test_own_router_excluded(self):
        routes = [{"name": "eng-mine",
                   "approved_routes": ["192.168.101.0/24"], "subnet_routes": []}]
        with _hs_patch(routes=routes):
            self.assertEqual(ra.route_conflicts("mine", ["101"]), [])



class VerifyRemoteAccessTest(unittest.TestCase):
    STATE = {"remote_access": {"enabled": True, "comp_id": "mine",
                               "router_node": "eng-mine",
                               "participants": ["comp-mine-alice"]}}



    def test_policy_missing_participant_fails(self):
        routes = [{"name": "eng-mine",
                   "approved_routes": ["192.168.101.0/24"],
                   "subnet_routes": ["192.168.101.0/24"]}]
        with _hs_patch(routes=routes, policy_text=""):
            ok, problems = ra.verify_remote_access(self.STATE, "mine", ["101"])
        self.assertFalse(ok)
        self.assertTrue(any("grant" in p for p in problems))

    def test_unapproved_route_fails(self):
        routes = [{"name": "eng-mine", "approved_routes": [], "subnet_routes": []}]
        with _hs_patch(routes=routes):
            ok, problems = ra.verify_remote_access(self.STATE, "mine", ["101"])
        self.assertFalse(ok)
        self.assertTrue(any("not SERVING" in p for p in problems))

    def test_missing_router_fails(self):
        with _hs_patch(routes=[]):
            ok, problems = ra.verify_remote_access(self.STATE, "mine", ["101"])
        self.assertFalse(ok)
        self.assertTrue(any("not registered" in p for p in problems))

    def test_a_stale_router_registration_does_not_shadow_the_live_one(self):
        # headscale keeps the old node under the same hostname after a rebuild.
        routes = [{"name": "eng-mine", "available_routes": ["192.168.121.0/24"],
                   "subnet_routes": []},
                  {"name": "eng-mine", "available_routes": ["192.168.101.0/24"],
                   "subnet_routes": ["192.168.101.0/24"]}]
        with _hs_patch(routes=routes, policy_text='"comp-mine-alice@"'):
            ok, problems = ra.verify_remote_access(self.STATE, "mine", ["101"])
        self.assertTrue(ok, problems)

    def test_a_late_route_approval_is_not_a_failure(self):
        # route_conflicts reads first, then the verify loop: advertised-but-unapproved one read,
        # SERVING the next (live 2026-11-28: headscale auto-approved mid-verify).
        reads = iter([[{"name": "eng-mine", "subnet_routes": []}],
                      [{"name": "eng-mine", "subnet_routes": []}],
                      [{"name": "eng-mine", "subnet_routes": ["192.168.101.0/24"]}]])
        with _hs_patch(routes=reads, settle=60,
                       policy_text='"comp-mine-alice@"'), patch("time.sleep"):
            ok, problems = ra.verify_remote_access(self.STATE, "mine", ["101"])
        self.assertTrue(ok, problems)


class TeardownTest(unittest.TestCase):
    def test_absent_record_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            ra.teardown_remote_access(Path(td))  # no state document at all: returns silently





class RebindingReassertTest(unittest.TestCase):
# tailscaled re-applies its ruleset when an interface gains an address
#     ("LinkChange: major, rebinding: ... rebind-reason=[ips-changed]"), taking the
#     POSTROUTING chain with it; the 30s timer left tailnet->team traffic broken inside
#     every window (caught live: present 9 samples, absent 3, present).

    def test_the_monitor_reasserts_on_the_interface_event(self):
        script = ra.remote_access_monitor_script()
        self.assertIn("ip monitor address link", script)
        self.assertIn("/usr/local/sbin/range-remote-access.sh", script)
        # restarted if ip monitor's socket dies
        self.assertIn("while :; do", script)




    def test_push_installs_and_enables_the_monitor_alongside_the_timer(self):
        calls = []
        with patch.object(ra, "_engine_cmd",
                          side_effect=lambda ctx, cmd, **kw: calls.append(cmd)):
            ra.push_remote_access_firewall({}, "10.0.0.248", ["101"], ["130"])
        install = next(c for c in calls if "range-remote-access-monitor.sh" in c)
        self.assertIn("/etc/systemd/system/range-remote-access-monitor.service", install)
        self.assertIn("enable --now range-remote-access.timer "
                      "range-remote-access-monitor.service", install)
        self.assertIn("/etc/systemd/system/range-remote-access.timer", install)


class TailscaleInstallTest(unittest.TestCase):
    def _install_command(self):
        calls = []
        with patch.object(ra, "_engine_cmd",
                          side_effect=lambda ctx, cmd, **kw: calls.append(cmd)), \
             patch.object(ra, "engine_tailscale_enrolled", return_value=False), \
             patch.object(ra, "_infra_user_id", return_value=7), \
             patch.object(ra, "_mint_preauth_key", return_value="hskey"), \
             patch.object(ra.config, "require", return_value="https://hs.example"):
            ra.enroll_engine_router(SimpleNamespace(), "comp", ["151"])
        return next(c for c in calls if "install.sh" in c)

    def test_the_install_waits_out_the_clones_apt_locks_first(self):
        """The engine clone's first boot holds the dpkg locks for minutes, so the
        installer's apt-get died on the lock after the old three 5-second retries and the
        step ended 127 (caught live: the run that found it). The lock wait comes first."""
        cmd = self._install_command()
        self.assertIn("cloud-init status --wait", cmd)
        self.assertIn("flock -n /var/lib/dpkg/lock-frontend", cmd)
        self.assertIn("flock -n /var/lib/dpkg/lock", cmd)
        self.assertLess(cmd.index("flock -n"), cmd.index("install.sh"))
        # A genuinely wedged apt still fails loudly with the installer's own log.
        self.assertIn("exit 127", cmd)
        self.assertIn("cat /tmp/ts-install.log", cmd)


if __name__ == "__main__":
    unittest.main()


class FlakyUplinkRetry(unittest.TestCase):
    """The headscale host is across the lab's WAN, which flaps; an ssh transport failure (255)
    killed a deploy that had already built its engine (run-14b03417). Retry 255 only."""

    def test_a_transport_failure_is_retried_then_succeeds(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append(1)
            rc = 255 if len(calls) == 1 else 0
            return subprocess.CompletedProcess(argv, rc, "ok", "")

        import subprocess
        with patch.object(ra.subprocess, "run", side_effect=fake_run), \
             patch.object(ra.time, "sleep", lambda s: None), \
             patch.object(ra, "_headscale_env", return_value={
                 "TEZ_HEADSCALE_SSH_USER": "u", "TEZ_HEADSCALE_SSH_HOST": "h"}):
            r = ra._hs_ssh("true", "pw")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(calls), 2)

    def test_a_non_transport_failure_is_not_retried(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append(1)
            return subprocess.CompletedProcess(argv, 1, "", "bad password")

        import subprocess
        with patch.object(ra.subprocess, "run", side_effect=fake_run), \
             patch.object(ra.time, "sleep", lambda s: None), \
             patch.object(ra, "_headscale_env", return_value={
                 "TEZ_HEADSCALE_SSH_USER": "u", "TEZ_HEADSCALE_SSH_HOST": "h"}):
            with self.assertRaises(Exception):
                ra._hs_ssh("true", "pw")
        self.assertEqual(len(calls), 1)
