"""GCP firewall rules are port-scoped for teams and the ops ingress cannot be world-open."""

import sys
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from estate import config
from providers.gcp import network_ops


class TeamToEngineRuleTest(unittest.TestCase):
    def test_team_rule_carries_an_explicit_port_list(self):
        captured = {}

        def fake_converge(creds, body, record, existing_rules=None):
            captured.update(body)
            return body["name"]

        with mock.patch.object(network_ops, "_converge_rule", side_effect=fake_converge):
            network_ops._ensure_rule(
                {}, "tz-r1", "t101-to-engine", "net",
                source="192.168.101.0/24", target="tz-engine", ports=("80", "8888"))
        self.assertEqual(captured["allowed"],
                         [{"IPProtocol": "tcp", "ports": ["80", "8888"]}])

    def test_ensure_network_accepts_an_engine_port_list(self):
        import inspect
        parameter = inspect.signature(network_ops.ensure_network).parameters["engine_ports"]
        self.assertEqual(parameter.default, ("80",))

class OpsSourcesTest(unittest.TestCase):
    def test_world_open_ingress_is_refused(self):
        for source in ("0.0.0.0/0", "::/0"):
            previous = config.active().activate({"gcp.ingress_sources": source})
            try:
                with self.assertRaises(SystemExit):
                    network_ops._ops_sources()
            finally:
                config.active().deactivate(previous)

    def test_cidr_list_is_normalized(self):
        previous = config.active().activate({"gcp.ingress_sources": "203.0.113.7/32,198.51.100.0/24"})
        try:
            self.assertEqual(network_ops._ops_sources(),
                             ["203.0.113.7/32", "198.51.100.0/24"])
        finally:
            config.active().deactivate(previous)

    def test_garbage_is_refused(self):
        previous = config.active().activate({"gcp.ingress_sources": "not-a-cidr"})
        try:
            with self.assertRaises(SystemExit):
                network_ops._ops_sources()
        finally:
            config.active().deactivate(previous)


if __name__ == "__main__":
    unittest.main()
