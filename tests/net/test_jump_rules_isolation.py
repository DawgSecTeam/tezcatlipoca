"""Jump isolation content: team->management is dropped and source spoofing is refused."""

import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from net.jump_rules import jump_rules


class JumpIsolationTest(unittest.TestCase):
    def setUp(self):
        self.rules = jump_rules([103, 104], "10.0.0.250", red_segment="10.200.0.0/24",
                                red_ip="10.200.0.10")

    def test_source_spoofing_is_dropped_by_strict_reverse_path(self):
        self.assertIn("-A FORWARD -m rpfilter --strict --invert -j DROP", self.rules)

    def test_team_to_management_lan_is_dropped(self):
        for team in (103, 104):
            self.assertIn(f"-A FORWARD -s 192.168.{team}.0/24 -d 10.0.0.0/24 -j DROP",
                          self.rules)

    def test_management_lan_has_no_forward_accept_to_a_team(self):
        # Only the TCPMSS clamp may reference mgmt->team; there must be no ACCEPT for it.
        for line in self.rules.splitlines():
            if "-A FORWARD" in line and "ACCEPT" in line and "192.168.10" in line:
                self.assertNotIn("-s 10.0.0.0/24", line, line)

    def test_red_forwarding_and_team_egress_still_exist(self):
        self.assertIn("-A FORWARD -s 10.200.0.0/24 -d 192.168.103.0/24 -j ACCEPT", self.rules)
        self.assertIn("-A FORWARD -s 192.168.103.0/24 ! -d 192.168.0.0/16 -j ACCEPT",
                      self.rules)


if __name__ == "__main__":
    unittest.main()
