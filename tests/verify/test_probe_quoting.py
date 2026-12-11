"""verify's remote probes quote/validate every value that becomes shell text.

Verify re-reads competition-authored data — the Compfile domain, the packet profile's
out-of-scope usernames, nakon-config.json box addresses — and runs it on root shells on the
members and the engine. The deploy-boundary validator is not in front of these paths, so each
probe composes only a validated/quoted literal.
"""

import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

import verifier.domains as v_domains  # noqa: E402
import verifier.isolation as v_isolation  # noqa: E402
import verifier.model as v_model  # noqa: E402
import verifier.packet as v_packet  # noqa: E402
import verifier.red as v_red  # noqa: E402


def _proc(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class DomainProbeQuotingTests(unittest.TestCase):
    """`grep -qi 'domain-name: *<domain>'` runs as root on every Linux member."""

    def _run(self, domain_prefix):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        comp = Path(tmp.name)
        (comp / "Compfile").write_text(f"domain_prefix {domain_prefix}\n"
                                       f"domain_suffix .local\n")
        (comp / "boxes.json").write_text(json.dumps(
            [{"name": "web01", "template": "ubuntu-2204-web"}]))
        (comp / "domain_roles.json").write_text(json.dumps({"web01": "member"}))
        seen = []

        def fake_agent(node, vmid, script, timeout=120):
            seen.append(script)
            return 0, "JOINED=1\n", ""

        out = io.StringIO()
        with patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "node"}), \
                patch.object(v_domains, "guest_agent_exec_root", side_effect=fake_agent), \
                contextlib.redirect_stdout(out):
            result = v_domains.check_domains(
                comp, {"team1": {"identifier": 104}}, [])
        return result, seen, out.getvalue()

    def test_the_whole_grep_pattern_stays_one_quoted_word(self):
        result, seen, out = self._run("evil'; id; '")
        self.assertEqual(len(seen), 1, out)
        parts = shlex.split(seen[0])
        # The domain is one regex token; it never splits into extra shell commands.
        self.assertEqual([p for p in parts if p.startswith("domain-name: *")],
                         ["domain-name: *evil'; id; '104.local"])
        self.assertNotIn("id;", parts)

    def test_a_normal_domain_composes_the_same_command(self):
        _, seen, _ = self._run("team")
        parts = shlex.split(seen[0])
        self.assertIn("domain-name: *team104.local", parts)


PACKET_CTX = {"ssh_key_path": "/k", "scoring_engine_ip": "10.0.0.1", "vm_username": "u"}
LINUX_BOXES = [{"name": "web01", "ip": "192.168.104.5", "os": "ubuntu"}]


class PacketAccountProbeQuotingTests(unittest.TestCase):
    """`id -u <user>` runs over the gateway SSH; the profile is loaded, not compiled."""

    def _run(self, out_of_scope, output="scorebot=1\n"):
        seen = []

        def fake_ssh(ctx, ip, cmd, timeout=60):
            seen.append(cmd)
            return _proc(0, output)

        stdout = io.StringIO()
        with patch.object(v_packet.context, "ssh_via_gateway", side_effect=fake_ssh), \
                contextlib.redirect_stdout(stdout):
            result = v_packet.check_packet_accounts(
                PACKET_CTX, {"credentials": {"out_of_scope": out_of_scope}}, LINUX_BOXES)
        return result, seen, stdout.getvalue()

    def test_a_hostile_username_is_refused_before_any_probe(self):
        result, seen, out = self._run(["x; id"])
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertIn("not unix usernames", out)
        self.assertEqual(seen, [])

    def test_even_bypassed_validation_the_username_stays_one_quoted_word(self):
        # Defense in depth: were the charset check ever loosened/bypassed, the shell still
        # receives the username as one inert word.
        with patch.object(v_packet, "valid_unix_username", return_value=True):
            result, seen, _ = self._run(["x; id"])
        self.assertEqual(len(seen), 1)
        parts = shlex.split(seen[0])
        self.assertEqual(parts[parts.index("-u") + 1], "x; id")
        self.assertNotIn("x;", parts)
        self.assertIs(result.status, v_model.Status.FAIL)   # the account does not exist

    def test_a_normal_username_composes_the_same_command(self):
        result, seen, _ = self._run(["scorebot"])
        self.assertIn("id -u scorebot >/dev/null 2>&1 && echo scorebot=1 || echo scorebot=0",
                      seen[0])
        self.assertIs(result.status, v_model.Status.PASS)


class RedProbeAddressTests(unittest.TestCase):
    """Red's `/dev/tcp/<box-ip>/22` probes run inside red01's single-quoted bash -c."""

    def test_hostile_box_ip_is_never_composed_into_the_red_reachability_probe(self):
        calls = []
        boxes = [{"name": "web01", "ip": "1.2.3.4; id", "os": "ubuntu"}]
        with patch.object(v_red.subprocess, "run",
                          side_effect=lambda argv, **kw: calls.append(argv)), \
                contextlib.redirect_stdout(io.StringIO()):
            result = v_red.check_red_teams({"ssh_key_path": "/k"}, boxes, "10.0.0.196")
        self.assertIs(result.status, v_model.Status.FAIL)
        self.assertEqual(calls, [])

    def test_hostile_box_ip_never_reaches_the_red_identity_probe(self):
        spawned = []
        boxes = [{"name": "web01", "ip": "1.2.3.4; id", "os": "ubuntu"}]
        with patch.object(v_red.subprocess, "Popen",
                          side_effect=lambda *a, **kw: spawned.append(a)), \
                contextlib.redirect_stdout(io.StringIO()):
            result = v_red.check_red_identity({}, boxes, "10.0.0.196", "10.200.0.11")
        self.assertIs(result.status, v_model.Status.SKIP_UNAVAILABLE)
        self.assertEqual(spawned, [])

    def test_only_ipv4_literals_become_probe_candidates(self):
        boxes = [{"name": "a", "ip": "192.168.221.2", "os": "ubuntu"},
                 {"name": "b", "ip": "1.2.3.4; id", "os": "ubuntu"},
                 {"name": "c", "ip": "192.168.221.3", "os": "windows"},
                 {"name": None, "ip": "", "os": "ubuntu"}]
        self.assertEqual(v_red._engine_node_linux_boxes({}, boxes), ["192.168.221.2"])


class IsolationProbeAddressTests(unittest.TestCase):
    """The cross-team `/dev/tcp` probe interpolates a box address into `bash -c`."""

    def test_the_tcp_probe_refuses_a_hostile_host(self):
        with self.assertRaises(v_model.CheckError):
            v_isolation._tcp_probe_cmd("1.2.3.4; id", 22)

    def test_the_tcp_probe_keeps_a_plain_ipv4_host(self):
        parts = shlex.split(v_isolation._tcp_probe_cmd("192.168.104.5", 22))
        self.assertIn("echo > /dev/tcp/192.168.104.5/22", parts)

    def test_target_liveness_is_unprovable_for_a_hostile_address(self):
        calls = []
        with patch.object(v_isolation.context, "ssh_to_engine",
                          side_effect=lambda *a, **kw: calls.append(a)):
            self.assertIsNone(
                v_isolation._target_live_from_engine({}, "1.2.3.4; id"))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
