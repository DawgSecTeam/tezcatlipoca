"""Allocation discovery, bridge avoidance, and template hash-drift preflight checks."""

import unittest
from types import SimpleNamespace
from unittest import mock

from infra import collisions


class AllocationSuggestions(unittest.TestCase):

    def test_free_team_block_skips_occupied_vmids_and_existing_bridges(self):
        # 101 collides on vmid 1210 (200 + 101*10 + 0); 102 collides on bridge vmbr102;
        # 103 collides on transit bridge vmbrW103 -> first free 2-team block is [104, 105].
        used = {1210}
        bridges = {"vmbr102", "vmbrW103"}
        block = collisions._free_team_block(used, box_count=4, teams=2,
                                            existing_bridges=bridges)
        self.assertEqual(block, [104, 105])

    def test_suggest_allocations_returns_block_and_free_engine_ip(self):
        share = SimpleNamespace(teams={"team1": {"identifier": 101}})
        plan = SimpleNamespace(boxes=[{"name": "web01"}])
        vms = [{"vmid": 1210}]
        with mock.patch.object(collisions, "select_engine_ip", return_value=("10.0.0.253", [])):
            out = collisions.suggest_allocations(share, plan, vms, existing_bridges={"vmbr102"})
        self.assertEqual(out["team_identifiers"], [103])
        self.assertEqual(out["engine_mgmt_ip"], "10.0.0.253")

    def test_template_drift_note_reports_match_vs_drift(self):
        with mock.patch.object(collisions, "proxmox_api",
                               return_value={"data": {"description": "tezcatlipoca-m4 hash=abcdef12"}}):
            self.assertIn("hash matches",
                          collisions._template_drift_note("proxmox", 1140, "abcdef12"))
            self.assertIn("hash drift",
                          collisions._template_drift_note("proxmox", 1140, "99999999"))
        self.assertIn("rebuilt only on hash drift",
                      collisions._template_drift_note("proxmox", 1140, None))


if __name__ == "__main__":
    unittest.main()
