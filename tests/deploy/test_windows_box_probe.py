"""A gcp Windows box is probed over ssh, so the probe command must be one cmd.exe knows.

`true` is POSIX: cmd.exe answers "'true' is not recognized" with rc 1, so a healthy Windows box
read as unreachable and phase 4 aborted after its full 1800 s wait (live 2026-11-28, scrim-one-gcp
win02 golden — the same box answered `cmd /c echo ok`).
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from common import ssh_ops  # noqa: E402


class _Ok:
    returncode = 0


class WindowsProbeCommandTest(unittest.TestCase):
    def _probe(self, platform):
        target = {"ip": "192.168.101.241", "vmid": 1151,
                  "box": {"name": "win02", "template": "base-windows-server-2025"}}
        probed = []

        def fake_ssh(ctx, ip, cmd, **kw):
            probed.append(cmd)
            return _Ok()

        with patch.object(ssh_ops, "ssh_via_gateway", side_effect=fake_ssh), \
                patch.object(ssh_ops, "wait_for_guest_agent", return_value=True) as agent:
            ssh_ops.wait_for_boxes_ssh({"platform": platform, "box_username": "medic"},
                                       [target], timeout=5)
        return probed, agent

    def test_gcp_windows_box_gets_a_windows_probe(self):
        probed, agent = self._probe("gcp")
        self.assertEqual(probed, ["cmd /c echo ok"])
        self.assertFalse(agent.called)


if __name__ == "__main__":
    unittest.main()
