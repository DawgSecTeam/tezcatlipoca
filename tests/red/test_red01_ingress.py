"""red01's host ingress policy: operator SSH from the management LAN and the red segment only."""

import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from red.red01_ops import RED01_INGRESS_TIMER, RED01_INGRESS_UNIT, red01_ingress_script


class Red01IngressTest(unittest.TestCase):
    def setUp(self):
        self.script = red01_ingress_script("10.0.0.245")

    def test_management_lan_ssh_is_allowed(self):
        self.assertIn("-A RANGE-RED01-IN -s 10.0.0.0/24 -p tcp --dport 22 -j ACCEPT",
                      self.script)

    def test_red_segment_is_allowed(self):
        self.assertIn("-A RANGE-RED01-IN -s 10.200.0.0/24 -j ACCEPT", self.script)

    def test_everything_else_is_dropped_and_no_team_accept_exists(self):
        self.assertIn("-A RANGE-RED01-IN -j DROP", self.script)
        for line in self.script.splitlines():
            if "192.168." in line:
                self.assertNotIn("ACCEPT", line, line)

    def test_c2_transports_are_opened_from_the_team_subnets(self):
        script = red01_ingress_script("10.0.0.245", team_ports=["8888", 8080, None])
        self.assertIn("-A RANGE-RED01-IN -s 192.168.0.0/16 -p tcp --dport 8080 -j ACCEPT",
                      script)
        self.assertIn("-A RANGE-RED01-IN -s 192.168.0.0/16 -p udp --dport 8888 -j ACCEPT",
                      script)
        self.assertLess(script.index("--dport 8888"),
                        script.index("-A RANGE-RED01-IN -j DROP"))

    def test_established_first_keeps_live_sessions(self):
        established = self.script.index("--ctstate RELATED,ESTABLISHED")
        self.assertLess(established, self.script.index("--dport 22"))

    def test_the_policy_is_reasserted_every_30s(self):
        self.assertIn("OnUnitActiveSec=30", RED01_INGRESS_TIMER)
        self.assertIn("ExecStart=/usr/local/sbin/range-red01-ingress.sh", RED01_INGRESS_UNIT)


if __name__ == "__main__":
    unittest.main()
