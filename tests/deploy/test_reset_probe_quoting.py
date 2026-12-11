"""The reset ladder's /dev/tcp probe: a box address is validated before it becomes shell text.

Box addresses reach this probe from boxes.json/the frozen roster on the redeploy and verify
paths, where the deploy-boundary validator is not in front of them. The probe runs on the
engine as root inside `bash -c`, so a non-IPv4 string must never be interpolated into it.
"""

import shlex
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from redeploy import redeploy_reset_ops as reset_ops  # noqa: E402

CTX = {"ssh_key_path": "/k", "scoring_engine_ip": "10.0.0.9", "box_username": "ops"}


class _Proc:
    def __init__(self, stdout=""):
        self.returncode = 0
        self.stdout, self.stderr = stdout, ""


class PortsClosedProbeTests(unittest.TestCase):
    def _probe(self, ip, ports=(22, 80)):
        seen = []

        def fake_ssh(ctx, cmd, timeout=60):
            seen.append(cmd)
            return _Proc("".join(f"P{p}=CLOSED\n" for p in ports))

        with patch.object(reset_ops, "ssh_on_gateway", side_effect=fake_ssh):
            closed = reset_ops.ports_closed_from_engine(CTX, ip, list(ports))
        return closed, seen

    def test_a_plain_ipv4_box_address_is_probed_as_before(self):
        closed, seen = self._probe("192.168.104.10")
        self.assertEqual(closed, {22, 80})
        self.assertEqual(len(seen), 1)
        self.assertIn("/dev/tcp/192.168.104.10/22", seen[0])
        self.assertIn("/dev/tcp/192.168.104.10/80", seen[0])

    def test_the_inner_bash_command_is_one_quoted_word(self):
        _, seen = self._probe("192.168.104.10", (22,))
        # shlex.split models the remote shell: the `bash -c` script stays one argv word.
        self.assertIn("echo > /dev/tcp/192.168.104.10/22", shlex.split(seen[0]))

    def test_a_hostile_address_never_reaches_the_probe(self):
        closed, seen = self._probe("1.2.3.4; id")
        self.assertEqual(seen, [])
        # An unprobeable box is treated exactly like an unreachable one: every port closed.
        self.assertEqual(closed, {22, 80})

    def test_an_address_that_breaks_the_path_is_refused_not_quoted_in(self):
        for hostile in ("1.2.3.4/../../etc", "1.2.3.4`id`", "1.2.3.4 $(id)"):
            closed, seen = self._probe(hostile, (22,))
            self.assertEqual(seen, [], hostile)
            self.assertEqual(closed, {22}, hostile)


if __name__ == "__main__":
    unittest.main()
