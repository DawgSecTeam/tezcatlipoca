"""A freshly cloned box is not settled until cloud-init is done: bounded gate before long apt/build sessions, loud failure past the bound."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from guests import box_settle_ops  # noqa: E402

CTX = {"ssh_key_path": "/k", "scoring_engine_ip": "10.0.0.9", "box_username": "ubuntu"}
TARGET = {"ip": "192.168.1.5", "vmid": 1150}


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _reply(rc, stdout):
    return type("R", (), {"returncode": rc, "stdout": stdout, "stderr": ""})()


class Verdict(unittest.TestCase):

    def test_text_settles_a_state_when_rc_disagrees(self):
        self.assertEqual(box_settle_ops._cloud_init_verdict(1, "status: done"), "done")
        self.assertEqual(box_settle_ops._cloud_init_verdict(0, "status: error"), "error")

    def test_rc_two_does_not_outvote_a_named_text_state(self):
        # cloud-init returns rc 2 for a boot that finished with recorded errors: the text
        # state wins; rc only decides when the text names no state
        self.assertEqual(box_settle_ops._cloud_init_verdict(2, "status: done"), "done")
        self.assertEqual(box_settle_ops._cloud_init_verdict(2, "status: running"), "running")
        self.assertEqual(box_settle_ops._cloud_init_verdict(2, "status: disabled"), "done")
        self.assertEqual(box_settle_ops._cloud_init_verdict(2, ""), "error")




class WaitDecisions(unittest.TestCase):
    def test_done_returns_without_sleeping(self):
        clock = FakeClock()
        calls = []

        def run(ctx, ip, cmd, **kw):
            calls.append((ip, cmd))
            return _reply(0, "status: done")

        with patch.object(box_settle_ops, "time", clock):
            box_settle_ops.wait_boxes_cloud_init(CTX, [TARGET], timeout=600, run=run)

        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [])
        # without the `command -v` guard a non-cloud-init box reads as "running" for the whole bound
        self.assertIn("command -v cloud-init", calls[0][1])


    def test_error_warns_and_proceeds(self):
        clock = FakeClock()
        recorded = []

        def run(ctx, ip, cmd, **kw):
            return _reply(2, "status: error\nTraceback: boom")

        with patch.object(box_settle_ops, "time", clock), \
                patch.object(box_settle_ops, "record_degradation",
                             side_effect=lambda what, detail="": recorded.append((what, detail))):
            box_settle_ops.wait_boxes_cloud_init(CTX, [TARGET], timeout=600, run=run)

        self.assertEqual([w for w, _ in recorded], ["cloud-init errored"])
        self.assertIn("status: error", recorded[0][1])

    def test_a_wedged_probe_is_not_a_pass_and_terminates_at_the_bound(self):
        clock = FakeClock()
        seen = []

        def run(ctx, ip, cmd, **kw):
            seen.append(cmd)
            raise RuntimeError("ssh exit 255")

        with patch.object(box_settle_ops, "time", clock):
            with self.assertRaises(RuntimeError) as cm:
                box_settle_ops.wait_boxes_cloud_init(CTX, [TARGET], timeout=600, run=run)

        self.assertIn("still running after 600s", str(cm.exception))
        self.assertLessEqual(clock.now, 1000.0 + 600 + box_settle_ops._CLOUD_INIT_POLL)



class SettleWaiterCarriesTheGuarantee(unittest.TestCase):
    def test_settle_waits_for_cloud_init_first_and_forwards_the_bound(self):
        with patch.object(box_settle_ops, "wait_boxes_cloud_init") as gate, \
                patch.object(box_settle_ops, "_box_settled", return_value=True):
            unsettled = box_settle_ops.wait_boxes_settled(
                [TARGET], "pve", cloud_init_ctx=CTX, cloud_init_timeout=123)

        self.assertEqual(unsettled, set())
        gate.assert_called_once_with(CTX, [TARGET], timeout=123, run=None)

    def test_gcp_settles_via_the_ssh_probe_and_never_dials_the_agent(self):
        # A dead channel reads False ("not settled"), not the None that arms the
        # fallback — so pre-fix the loop idled its whole deadline on PVE dials against
        # a box no qemu agent ever answers (live, gcp-acc14).
        probes = []

        def fallback(t):
            probes.append(t["ip"])
            return True

        with patch.object(box_settle_ops, "wait_boxes_cloud_init"), \
                patch.object(box_settle_ops, "_box_settled",
                             side_effect=AssertionError("guest agent dialed on gcp")):
            unsettled = box_settle_ops.wait_boxes_settled(
                [TARGET], "pve", cloud_init_ctx=dict(CTX, platform="gcp"),
                ssh_fallback=fallback)

        self.assertEqual(unsettled, set())
        self.assertEqual(probes, [TARGET["ip"]])

    def test_proxmox_keeps_the_agent_probe_as_the_settle_channel(self):
        probes = []

        def agent_probe(node, vmid):
            probes.append((node, vmid))
            return True

        def fallback(t):
            raise AssertionError("ssh fallback fired on the agent path")

        with patch.object(box_settle_ops, "wait_boxes_cloud_init"), \
                patch.object(box_settle_ops, "_box_settled", side_effect=agent_probe):
            unsettled = box_settle_ops.wait_boxes_settled(
                [TARGET], "pve", cloud_init_ctx=CTX, ssh_fallback=fallback)

        self.assertEqual(unsettled, set())
        self.assertEqual(probes, [("pve", TARGET["vmid"])])



if __name__ == "__main__":
    unittest.main()
