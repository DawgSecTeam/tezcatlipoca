"""The engine's island rules: team->team, team->management/tailnet, and spoofed sources all drop;
the engine's own service surface is an explicit ingress chain, and the healthcheck asserts it."""

import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from engine.engine_bootstrap_ops import range_firewall_rules
from engine.engine_health_ops import healthcheck_script


class RangeFirewallRulesTest(unittest.TestCase):
    def setUp(self):
        self.rules = range_firewall_rules({"scoring_engine_ip": "10.0.0.252"})

    def test_team_to_team_is_dropped(self):
        self.assertIn("-s 192.168.0.0/16 -d 192.168.0.0/16 -j DROP", self.rules)

    def test_team_to_management_and_tailnet_is_dropped(self):
        self.assertIn("-s 192.168.0.0/16 -d 10.0.0.0/8 -j DROP", self.rules)
        self.assertIn("-s 192.168.0.0/16 -d 100.64.0.0/10 -j DROP", self.rules)

    def test_blue_to_red_segment_is_dropped_by_the_engine(self):
        # F-044: the red segment is an island too. Red01's own 30 s chain is not the
        # only drop — a dead red timer must not reopen blue -> red01.
        self.assertIn("-s 192.168.0.0/16 -d 10.200.0.0/24 -j DROP", self.rules)

    def test_source_spoofing_uses_a_strict_reverse_path(self):
        self.assertIn("-m rpfilter --strict --invert -j DROP", self.rules)

    def test_ingress_chain_is_scoped(self):
        self.assertIn("iptables -N RANGE-IN", self.rules)
        self.assertIn("iptables -C INPUT -j RANGE-IN", self.rules)
        self.assertIn("-A RANGE-IN -i lo -j ACCEPT", self.rules)
        self.assertIn("--ctstate RELATED,ESTABLISHED", self.rules)
        # Operator SSH + admin/scoreboard traffic from the management /24.
        self.assertIn("-s 10.0.0.0/24 -p tcp --dport 22 -j ACCEPT", self.rules)
        self.assertIn("-s 10.0.0.0/24 -p tcp --dport 80 -j ACCEPT", self.rules)
        # Teams: scoreboard + apt cache only.
        self.assertIn("-s 192.168.0.0/16 -p tcp --dport 80 -j ACCEPT", self.rules)
        self.assertIn("-s 192.168.0.0/16 -p tcp --dport 3142 -j ACCEPT", self.rules)
        self.assertIn("-A RANGE-IN -j DROP", self.rules)

    def test_mgmt_cidr_defaults_when_the_context_has_no_engine_ip(self):
        self.assertIn("-s 10.0.0.0/24 -p tcp --dport 22 -j ACCEPT", range_firewall_rules({}))

    def test_healthcheck_asserts_every_island_rule(self):
        script = healthcheck_script()
        for fragment in ("-d 10.0.0.0/8 -j DROP", "-d 100.64.0.0/10 -j DROP",
                         "rpfilter --strict --invert -j DROP", "RANGE-IN",
                         "-s 192.168.0.0/16 -d 10.200.0.0/24 -j DROP",
                         "team->red-segment"):
            self.assertIn(fragment, script)


if __name__ == "__main__":
    unittest.main()
