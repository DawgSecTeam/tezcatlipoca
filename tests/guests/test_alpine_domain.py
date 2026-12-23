"""Alpine members join AD through Samba (apk), not realmd/sssd."""

import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from guests import domain_ops  # noqa: E402


class AlpineJoinScriptTests(unittest.TestCase):

    def setUp(self):
        self.script = domain_ops._alpine_join_script(
            "team101.local", "192.168.101.2", "Administrator", "Secret!123",
            "edge01", "192.168.101.6")

    def test_script_joins_with_apk_and_samba(self):
        self.assertIn("apk add --no-cache krb5 samba-common samba-common-tools samba-client",
                      self.script)
        self.assertIn("net ads join -U Administrator --no-dns-updates", self.script)
        self.assertIn("realm = TEAM101.LOCAL", self.script)
        self.assertIn("workgroup = TEAM101", self.script)
        self.assertIn("net ads testjoin >/dev/null 2>&1", self.script)
        self.assertNotIn("Secret!123", self.script)

    def test_script_is_valid_posix_shell(self):
        result = subprocess.run(["sh", "-n"], input=self.script, text=True,
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class AlpineProbeTests(unittest.TestCase):

    def test_probe_uses_samba_testjoin(self):
        commands = []

        def fake_agent(node, vmid, script, timeout=0):
            commands.append(script)
            return 0, "NOT", ""

        def fake_ssh(ctx, ip, cmd, *, timeout=60, user="ubuntu"):
            commands.append(cmd)
            return SimpleNamespace(returncode=0, stdout="NOT")

        box = {"name": "edge01", "template": "base-alpine3.23-fix"}
        with patch.object(domain_ops, "guest_agent_exec_root", side_effect=fake_agent), \
                patch.object(domain_ops, "ssh_via_gateway", side_effect=fake_ssh):
            joined = domain_ops._probe_joined(
                "node", box, 1210, "team101.local", member_ip="192.168.101.6",
                engine_ctx={"ssh_key_path": "/tmp/key", "scoring_engine_ip": "10.0.0.9"})

        self.assertFalse(joined)
        self.assertEqual(len(commands), 2)
        for command in commands:
            self.assertIn("net ads testjoin", command)
            self.assertNotIn("realm list", command)


class AlpineJoinChannelTests(unittest.TestCase):

    def test_join_sends_the_script_as_root_over_ssh(self):
        calls = []

        def fake_ssh(ctx, ip, cmd, *, timeout=60, user="ubuntu"):
            calls.append((ctx, ip, cmd, timeout, user))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(domain_ops, "ssh_via_gateway", side_effect=fake_ssh):
            domain_ops._join_alpine_member(
                {"ssh_key_path": "/tmp/key"}, "192.168.101.6", "team101.local",
                "192.168.101.2", "Administrator", "Secret!123", "edge01", "sysadmin")

        self.assertEqual(len(calls), 1)
        _ctx, ip, command, timeout, user = calls[0]
        self.assertEqual(ip, "192.168.101.6")
        self.assertEqual(user, "sysadmin")
        self.assertEqual(timeout, 900)
        self.assertTrue(command.startswith("sudo sh -c '"))
        self.assertIn("net ads join", command)
        self.assertIn("apk add", command)


if __name__ == "__main__":
    unittest.main()
