"""No nested agent wait may consume the whole enclosing deadline in one uninterruptible call: every probe is bounded by AGENT_POLL_CAP and the remaining budget."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from common import windows_ops  # noqa: E402


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class NestedWaitIsBounded(unittest.TestCase):
    def test_setup_wait_never_hands_the_whole_budget_to_one_call(self):
        clock = FakeClock()
        calls = []
        deadline = clock.now + 900          # bootstrap_windows_box's default budget

        def fake_agent(node, vmid, timeout=None):
            calls.append(timeout)
            clock.now += timeout
            return False

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_disk_written", return_value=None), \
                patch.object(windows_ops, "wait_for_guest_agent", side_effect=fake_agent):
            ok = windows_ops._wait_for_windows_setup_complete("pve", 221, deadline)

        self.assertFalse(ok)
        self.assertTrue(calls, "the loop must keep probing, not give up after one call")
        self.assertLessEqual(max(calls), windows_ops.AGENT_POLL_CAP,
                             "one agent call consumed more than the poll cap")
        self.assertLessEqual(clock.now, deadline + windows_ops.AGENT_POLL_CAP)

    def test_a_slow_but_answering_box_still_completes(self):
        clock = FakeClock()
        calls = []
        deadline = clock.now + 900
        state = {"n": 0}

        def fake_agent(node, vmid, timeout=None):
            calls.append(timeout)
            clock.now += 30
            state["n"] += 1
            return state["n"] >= 3

        def fake_exec(node, vmid, script, timeout=None):
            calls.append(timeout)
            return (0, "IMAGE_STATE_COMPLETE", "")

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_disk_written", return_value=None), \
                patch.object(windows_ops, "wait_for_guest_agent", side_effect=fake_agent), \
                patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec):
            self.assertTrue(windows_ops._wait_for_windows_setup_complete("pve", 221, deadline))

    def test_a_transient_undeployable_reading_is_not_a_failure(self):
        # Setup reports UNDEPLOYABLE while it works through specialize/OOBE on a good image.
        clock = FakeClock()
        deadline = clock.now + windows_ops.SETUP_CEILING_S
        readings = iter(["IMAGE_STATE_UNDEPLOYABLE", "IMAGE_STATE_UNDEPLOYABLE",
                         "IMAGE_STATE_SPECIALIZE_RESEAL_TO_OOBE", "IMAGE_STATE_COMPLETE"])

        def fake_agent(node, vmid, timeout=None):
            clock.now += 30
            return True

        def fake_exec(node, vmid, script, timeout=None):
            return (0, next(readings), "")

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_disk_written", return_value=None), \
                patch.object(windows_ops, "wait_for_guest_agent", side_effect=fake_agent), \
                patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec):
            self.assertTrue(windows_ops._wait_for_windows_setup_complete("pve", 221, deadline))

    def test_a_sustained_undeployable_image_fails_inside_the_grace(self):
        clock = FakeClock()
        start = clock.now
        deadline = clock.now + windows_ops.SETUP_CEILING_S

        def fake_agent(node, vmid, timeout=None):
            clock.now += 30
            return True

        def fake_exec(node, vmid, script, timeout=None):
            return (0, "IMAGE_STATE_UNDEPLOYABLE", "")

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_disk_written", return_value=None), \
                patch.object(windows_ops, "wait_for_guest_agent", side_effect=fake_agent), \
                patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec):
            with self.assertRaisesRegex(RuntimeError, "UNDEPLOYABLE for"):
                windows_ops._wait_for_windows_setup_complete("pve", 221, deadline)
        self.assertLess(clock.now - start, windows_ops.UNDEPLOYABLE_GRACE_S + 120,
                        "an undeployable base must not be waited out to the ceiling")

    def test_probe_timeouts_shrink_with_the_remaining_budget(self):
        clock = FakeClock()
        seen = []

        def fake_exec(node, vmid, script, timeout=None):
            seen.append(timeout)
            clock.now += timeout
            raise RuntimeError("agent wedged")

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec):
            self.assertFalse(windows_ops.wait_for_windows_sshd("pve", 221, timeout=100))
        self.assertLessEqual(max(seen), windows_ops.AGENT_POLL_CAP)

    def test_wedged_sshd_wait_terminates_and_says_the_agent_failed(self):
        clock = FakeClock()
        lines = []

        def fake_exec(node, vmid, script, timeout=None):
            clock.now += timeout
            raise RuntimeError("500 Server Error: agent/exec")

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec), \
                patch("builtins.print", side_effect=lambda *a, **k: lines.append(" ".join(map(str, a)))):
            ok = windows_ops.wait_for_windows_sshd("pve", 221, timeout=180)

        self.assertFalse(ok)
        self.assertTrue(any("probe(s) failed" in l for l in lines),
                        f"a wedged agent must be diagnosable, got: {lines}")





    def test_a_box_that_keeps_writing_outlives_the_stall_budget(self):
        clock = FakeClock()
        deadline = clock.now + windows_ops.SETUP_CEILING_S
        counter = {"n": 0}

        def fake_written(node, vmid):
            counter["n"] += 1_000_000
            return counter["n"]

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_disk_written", side_effect=fake_written), \
                patch.object(windows_ops, "wait_for_guest_agent", return_value=False):
            ok = windows_ops._wait_for_windows_setup_complete("pve", 221, deadline)

        self.assertFalse(ok)
        self.assertGreater(clock.now, 1000.0 + windows_ops.SETUP_STALL_S,
                           "a boot still writing its disk was killed at the stall budget")
        self.assertGreaterEqual(clock.now, deadline - 15)

    def test_a_trickling_box_with_no_agent_is_wedged_not_waited_on(self):
        # run-73c36045's team1-web01: agent gone, sshd refused, ~30 KB/s of paging.
        clock = FakeClock()
        deadline = clock.now + windows_ops.SETUP_CEILING_S
        counter = {"n": 0}

        def trickle(node, vmid):
            counter["n"] += 30_000
            return counter["n"]

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_disk_written", side_effect=trickle), \
                patch.object(windows_ops, "wait_for_guest_agent", return_value=False):
            ok = windows_ops._wait_for_windows_setup_complete("pve", 221, deadline)

        self.assertFalse(ok)
        self.assertGreaterEqual(clock.now, 1000.0 + windows_ops.SETUP_STALL_S)
        self.assertLess(clock.now, deadline,
                        "a trickle must not be read as progress and held to the ceiling")

    def test_an_answering_agent_keeps_the_box_alive_with_no_writes(self):
        clock = FakeClock()
        deadline = clock.now + windows_ops.SETUP_CEILING_S
        state = {"n": 0}

        def half_time_agent(node, vmid, timeout=None):
            clock.now += timeout
            state["n"] += 1
            return state["n"] % 2 == 0       # answers every other poll, never completes

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_disk_written", return_value=7), \
                patch.object(windows_ops, "wait_for_guest_agent", side_effect=half_time_agent), \
                patch.object(windows_ops, "guest_agent_exec_windows", return_value=(0, "", "")):
            ok = windows_ops._wait_for_windows_setup_complete("pve", 221, deadline)

        self.assertFalse(ok)
        self.assertGreaterEqual(clock.now, deadline - windows_ops.AGENT_POLL_CAP,
                               "a live agent must keep the box alive to the ceiling")

    def test_a_silent_box_is_wedged_before_the_ceiling(self):
        clock = FakeClock()
        deadline = clock.now + windows_ops.SETUP_CEILING_S

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_disk_written", return_value=42), \
                patch.object(windows_ops, "wait_for_guest_agent", return_value=False):
            ok = windows_ops._wait_for_windows_setup_complete("pve", 221, deadline)

        self.assertFalse(ok)
        self.assertGreaterEqual(clock.now, 1000.0 + windows_ops.SETUP_STALL_S)
        self.assertLess(clock.now, deadline, "a box writing nothing must not hold the ceiling")

    def test_featureless_bootstrap_uses_the_callers_budget_and_retries_a_timeout(self):
        clock = FakeClock()
        seen = []

        def fake_exec(node, vmid, script, timeout=None):
            seen.append(timeout)
            clock.now += timeout
            if len(seen) == 1:
                raise RuntimeError(
                    f"guest-agent exec pid=1 on vmid 221 did not finish within {timeout}s")
            return 0, "", ""

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_wait_for_windows_setup_complete", return_value=True), \
                patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec), \
                patch.object(windows_ops, "wait_for_guest_agent", return_value=True):
            windows_ops.bootstrap_windows_box("pve", 221, "192.168.125.3", "192.168.125.1",
                                              "192.168.125.2", "pw", timeout=1800)

        self.assertGreater(seen[0], 120,
                           "a featureless box must get the caller's budget, not a flat 120s")
        self.assertEqual(len(seen), 2, "a timeout inside the budget must retry, not abort")

    def test_bootstrap_timeout_raises_only_at_the_deadline(self):
        clock = FakeClock()
        attempts = []

        def fake_exec(node, vmid, script, timeout=None):
            attempts.append(timeout)
            clock.now += timeout
            raise RuntimeError(
                f"guest-agent exec pid=1 on vmid 221 did not finish within {timeout}s")

        with patch.object(windows_ops, "time", clock), \
                patch.object(windows_ops, "_wait_for_windows_setup_complete", return_value=True), \
                patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec), \
                patch.object(windows_ops, "wait_for_guest_agent", return_value=True):
            with self.assertRaises(RuntimeError) as caught:
                windows_ops.bootstrap_windows_box("pve", 221, "192.168.125.3",
                                                  "192.168.125.1", "192.168.125.2", "pw",
                                                  timeout=1800)

        self.assertIn("never completed", str(caught.exception))
        self.assertGreater(len(attempts), 1, "one timeout must not end the bootstrap")
        self.assertGreaterEqual(clock.now, 1000.0 + 1800)


if __name__ == "__main__":
    unittest.main()
