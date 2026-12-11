"""Channel authentication: first contact is pinned through a trusted channel and a changed key is
a hard failure instead of a silent re-pin; the Proxmox API and console refuse unpinned TLS."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from common import ssh_ops


class HostKeyPinTest(unittest.TestCase):
    def setUp(self):
        self.known_hosts = Path(tempfile.mkdtemp()) / "known_hosts"

    def test_pin_writes_a_600_entry_and_replaces_a_stale_one(self):
        ssh_ops.pin_host_key("192.0.2.10", "ssh-ed25519 AAAAfirst", self.known_hosts)
        ssh_ops.pin_host_key("192.0.2.10", "ssh-ed25519 AAAAssecond", self.known_hosts)
        self.assertEqual(self.known_hosts.stat().st_mode & 0o777, 0o600)
        lines = self.known_hosts.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("AAAAssecond", lines[0])
        self.assertNotIn("AAAAfirst", "\n".join(lines))

    def test_invalid_key_is_refused(self):
        with self.assertRaises(ValueError):
            ssh_ops.pin_host_key("192.0.2.10", "not-a-key", self.known_hosts)

    def test_changed_engine_key_does_not_self_heal(self):
        # A 255 "changed identification" answer must surface as-is; re-pinning it in place would
        # let an on-path peer become the trust anchor.
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return mock.Mock(returncode=255, stderr="REMOTE HOST IDENTIFICATION HAS CHANGED",
                             stdout="")

        ctx = {"ssh_key_path": "/tmp/key", "vm_username": "ubuntu",
               "scoring_engine_ip": "192.0.2.10", "known_hosts": str(self.known_hosts)}
        with mock.patch.object(ssh_ops.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(ssh_ops, "forget_engine_host_key") as forget:
            result = ssh_ops.ssh_via_gateway(ctx, "192.0.2.20", "echo hi")
        self.assertEqual(result.returncode, 255)
        self.assertEqual(len(calls), 1)
        forget.assert_not_called()


if __name__ == "__main__":
    unittest.main()
