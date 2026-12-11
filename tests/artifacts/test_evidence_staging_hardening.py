"""F-058/F-039: staged red evidence is root-only and short-lived, and the engine's healthcheck
is collected with the run.

`/tmp/ba` held 0644/0755 copies of red's world state and 0600 organizer report for as long as
red01 lived; the range-healthcheck only wrote a log nobody read, so a dead watchdog was
invisible after the event.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from artifacts_lib import lifecycle, plan  # noqa: E402
from estate import state as estate_state  # noqa: E402
from scrim import red_link  # noqa: E402


def make_comp(root, flat=None):
    comp = Path(root) / "competitions" / "demo"
    comp.mkdir(parents=True)
    (comp / "Compfile").write_text("name demo\nscenario x\n")
    estate_state.write_flat(comp, flat or {"run_id": "run-1a2b3c4d"})
    return comp


class RedStagingModes(unittest.TestCase):
    def test_teardown_staging_is_0600_in_a_0700_dir(self):
        cmd = lifecycle._STAGE_CMD
        self.assertIn("sudo -n chmod 700 /tmp/ba", cmd)
        self.assertIn("sudo -n chmod 600 /tmp/ba/*", cmd)
        # The collector scp's as this user; the copies stay unreadable to other non-root users.
        self.assertIn("sudo -n chown -R $(id -u):$(id -g) /tmp/ba", cmd)
        self.assertNotIn("chmod 755", cmd)
        self.assertNotIn("chmod 644", cmd)

    def test_scrim_staging_is_0600_in_a_0700_dir(self):
        seen = []

        def fake_run_tree(argv, **kwargs):
            seen.append(argv[-1])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(red_link, "_red_ssh_ctx",
                               lambda args: ("sysadmin@10.0.0.198", ["-i", "/k"], None)), \
                mock.patch.object(red_link, "await_red_report", lambda *a, **k: True), \
                mock.patch.object(red_link, "_staged_report_names", lambda args: []), \
                mock.patch.object(red_link, "_pull_red_files", lambda *a, **k: []), \
                mock.patch.object(red_link, "_land_canonical_red_report", lambda *a, **k: None), \
                mock.patch.object(red_link, "_c3rberus_harvest", lambda args: None), \
                mock.patch.object(red_link.procs, "run_tree", fake_run_tree):
            red_link.pull_red_state(SimpleNamespace(run_dir="/run"))
        stage = seen[0]
        self.assertIn("chmod 700 /tmp/ba", stage)
        self.assertIn("chmod 600 /tmp/ba/*", stage)
        self.assertIn("chown -R $(id -u):$(id -g) /tmp/ba", stage)
        self.assertNotIn("chmod 755", stage)
        self.assertNotIn("chmod 644", stage)


class StagingCleanup(unittest.TestCase):
    def test_cleanup_removes_the_staged_copies_over_ssh(self):
        manifest = {"agents": {"red": {"present": True, "ssh": {
            "host": "10.0.0.198", "user": "sysadmin", "key": "/k"}}}}
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            return SimpleNamespace(returncode=0)

        with mock.patch("subprocess.run", fake_run):
            self.assertTrue(lifecycle.clear_red_staging(manifest))
        self.assertIn("sysadmin@10.0.0.198", seen["argv"])
        self.assertEqual(seen["argv"][-1], "sudo -n rm -rf /tmp/ba")

    def test_cleanup_without_a_red_target_is_a_no_op(self):
        self.assertFalse(lifecycle.clear_red_staging({}))

    def test_staging_is_removed_after_the_collector_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = make_comp(tmp)
            order = []
            with mock.patch.object(lifecycle, "stage_red_artifacts",
                                   lambda manifest: order.append("stage")), \
                    mock.patch.object(lifecycle, "collect",
                                      lambda *a, **k: order.append("collect") or
                                      {"targets": [], "summary": {}}), \
                    mock.patch.object(lifecycle, "clear_red_staging",
                                      lambda manifest: order.append("clear")), \
                    mock.patch.object(lifecycle, "ensure_verdict", lambda *a, **k: None), \
                    mock.patch.object(lifecycle, "finalize",
                                      lambda *a, **k: {"warnings": []}):
                lifecycle.collect_for_teardown(comp, run_id="run-1a2b3c4d",
                                               echo=lambda *a: None)
            self.assertEqual(order, ["stage", "collect", "clear"])


class EngineHealthcheckTarget(unittest.TestCase):
    def test_the_engine_healthcheck_log_and_status_are_collected(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = make_comp(tmp, {"run_id": "run-1a2b3c4d",
                                   "engine_mgmt_ip": "192.0.2.10"})
            targets = [t for t in plan.plan_targets({"agents": {}, "paths": {}}, comp_dir=comp)
                       if t["name"] == "engine-host"]
        self.assertEqual(len(targets), 1)
        target = targets[0]
        self.assertEqual(target["ssh"]["host"], "192.0.2.10")
        remotes = [want["remote"] for want in target["want"]]
        self.assertIn("/var/log/range-healthcheck.log", remotes)
        self.assertIn("/var/log/range-healthcheck.status", remotes)

    def test_no_recorded_engine_address_means_no_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = make_comp(tmp)
            names = [t["name"] for t in plan.plan_targets({"agents": {}, "paths": {}},
                                                          comp_dir=comp)]
        self.assertNotIn("engine-host", names)


if __name__ == "__main__":
    unittest.main()
