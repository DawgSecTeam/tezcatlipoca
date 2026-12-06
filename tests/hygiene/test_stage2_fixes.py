"""Focused regression tests for Stage 2 (P1, P3, P5, P10) bug & perf fixes."""

import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tlaloc"))


class Stage2FixesTests(unittest.TestCase):
    def test_p1_jump_mgmt_ip_gate_formats_unchecked_strings(self):
        from infra import collisions

        plan = types.SimpleNamespace(
            engine_vmid=1000,
            our_tags={"comp-c", "run-1"},
            placement={
                "satellites": [{"name": "sat1", "jump_vmid": 1001, "jump_mgmt_ip": "10.0.0.210"}],
                "nodes": {"sat1": {
                    "name": "sat1", "node": "pve2", "endpoint": "https://pve2:8006",
                    "datastore": "local-lvm", "token_env": "PVE2_TOKEN",
                }},
            },
            shares=[types.SimpleNamespace(node="pve2", raw_vms=[
                {"vmid": 200, "name": "other", "node": "pve2", "status": "running"}
            ])],
        )
        with mock.patch("infra.collisions.running_guest_ips",
                        return_value=({}, ["200 (other on pve2)"])):
            with self.assertRaises(SystemExit) as ctx:
                collisions.jump_mgmt_ip_gate(plan)
        self.assertIn("200 (other on pve2)", str(ctx.exception))

    def test_p3_snap_prepared_raises_on_snapshot_failure(self):
        from deploy_lib.phases import _snapshots

        ctx = types.SimpleNamespace(
            comp_dir=Path("/tmp"),
            all_targets=[{"vm_name": "t1-web01", "vmid": 101, "node": "pve"}],
            state={},
            engine_vmid=1000,
            node="pve",
        )
        impl = mock.MagicMock()
        impl.restore_points_list.return_value = set()
        with mock.patch("deploy_lib.phases._snapshots.providers.of_ctx", return_value=impl), \
             mock.patch("deploy_lib.phases._snapshots.snap_ready",
                        side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError) as err:
                _snapshots.snap_prepared(ctx)
        self.assertIn("disk full", str(err.exception))

    def test_p5_tlaloc_ssh_reconnects_when_transport_inactive(self):
        from tlaloc.exec.ssh import SSH

        ssh = SSH({"limits": {"action_timeout": 30}}, "/tmp")
        dead_client = mock.MagicMock()
        dead_transport = mock.MagicMock()
        dead_transport.is_active.return_value = False
        dead_client.get_transport.return_value = dead_transport
        ssh._clients[("10.0.0.1", "root")] = dead_client

        fresh_client = mock.MagicMock()
        with mock.patch.object(ssh, "_connect", return_value=fresh_client) as connect_mock:
            got = ssh._client("10.0.0.1", "root", "pw")
        self.assertIs(got, fresh_client)
        dead_client.close.assert_called_once()
        connect_mock.assert_called_once()

    def test_p10_red01_wait_ssh_retries_on_timeout_expired(self):
        from red import red01_ops

        ok = types.SimpleNamespace(returncode=0)
        with mock.patch.object(red01_ops, "_run",
                               side_effect=[subprocess.TimeoutExpired("ssh", 25), ok]) as run_mock, \
             mock.patch("time.sleep"):
            self.assertTrue(red01_ops._wait_ssh("/tmp/key", "10.0.0.240", timeout=60))
        self.assertEqual(run_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
