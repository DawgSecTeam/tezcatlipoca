"""VM suspension at competition end is provider-scoped and ownership-safe."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from estate import state as estate_state  # noqa: E402
from infra import lifecycle  # noqa: E402
from providers.gcp import instance_ops, naming  # noqa: E402
from providers.gcp import pipeline as gcp_pipeline  # noqa: E402
from providers.proxmox import pipeline as pve_pipeline  # noqa: E402


class PauseEstate(unittest.TestCase):
    def _document(self, tmp):
        document = estate_state.EstateState.load(tmp)
        document.data["identity"] = {"comp_name": "demo", "run_id": "run-abc12345"}
        return document

    def test_proxmox_pauses_only_running_vms_with_full_ownership(self):
        tags = "tezcatlipoca;comp-demo;run-abc12345"
        vms = [
            {"vmid": 1, "name": "ours", "status": "running", "tags": tags},
            {"vmid": 2, "name": "other", "status": "running",
             "tags": "tezcatlipoca;comp-demo;run-fffffff"},
            {"vmid": 3, "name": "stopped", "status": "stopped", "tags": tags},
            {"vmid": 4, "name": "template", "status": "running", "template": 1,
             "tags": tags},
            {"vmid": 5, "name": "engine", "status": "running", "tags": tags},
        ]

        def api(method, path, **kwargs):
            self.assertEqual((method, path), ("GET", "/nodes/n/qemu"))
            return {"data": vms}

        with tempfile.TemporaryDirectory() as tmp:
            document = self._document(tmp)
            document.record("team_box", "n", "ours", vmid=1)
            with mock.patch("infra.client.proxmox_api", side_effect=api), \
                    mock.patch("teardown.machinery.recorded_nodes", return_value={"n"}), \
                    mock.patch("multinode.placement_record.read_placement", return_value=None), \
                    mock.patch("infra.ownership.ownership_identity", return_value="demo"), \
                    mock.patch("infra.lifecycle.suspend_vm", return_value=True) as suspend:
                paused = pve_pipeline.pause_estate(document, log=lambda _line: None)
        self.assertEqual(suspend.call_args_list, [mock.call("n", 1)])
        self.assertEqual(paused, [{"node": "n", "vmid": 1, "name": "ours"}])

    def test_gcp_pauses_only_owned_running_instances(self):
        creds = {"project_id": "p"}
        infos = [
            {"name": "ours", "status": "RUNNING",
             "labels": naming.labels("demo", "run-abc12345")},
            {"name": "other", "status": "RUNNING",
             "labels": naming.labels("demo", "run-fffffff")},
            {"name": "stopped", "status": "TERMINATED",
             "labels": naming.labels("demo", "run-abc12345")},
            {"name": "engine", "status": "RUNNING",
             "labels": naming.labels("demo", "run-abc12345")},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            document = self._document(tmp)
            document.record("team_box", "z", "ours", vmid=0)
            with mock.patch.object(gcp_pipeline.compute, "session", return_value=creds), \
                    mock.patch.object(gcp_pipeline.compute, "instances", return_value=infos), \
                    mock.patch.object(gcp_pipeline.instance_ops, "suspend",
                                      return_value=True) as suspend:
                paused = gcp_pipeline.pause_estate(document, log=lambda _line: None)
        suspend.assert_called_once_with(creds, "ours")
        self.assertEqual(paused, ["ours"])

    def test_gcp_suspend_uses_the_suspend_operation(self):
        with mock.patch.object(instance_ops.compute, "instance",
                               return_value={"status": "RUNNING"}), \
                mock.patch.object(instance_ops.compute, "zone", return_value="z"), \
                mock.patch.object(instance_ops, "gapi", return_value={"status": "DONE"}) as api, \
                mock.patch.object(instance_ops.compute, "wait_op"):
            self.assertTrue(instance_ops.suspend({"project_id": "p"}, "vm"))
        self.assertEqual(api.call_args.args[1:], ("POST", "zones/z/instances/vm/suspend"))


class SuspendVm(unittest.TestCase):
    def test_running_vm_is_suspended(self):
        with mock.patch.object(lifecycle, "proxmox_api",
                               return_value={"data": {"status": "running"}}), \
                mock.patch.object(lifecycle, "run_vm_task") as task:
            self.assertTrue(lifecycle.suspend_vm("n", 1))
        self.assertEqual(task.call_args.args[:4],
                         ("n", 1, "POST", "/nodes/n/qemu/1/status/suspend"))

    def test_already_paused_vm_is_left_alone(self):
        with mock.patch.object(lifecycle, "proxmox_api",
                               return_value={"data": {"status": "running",
                                                      "qmpstatus": "paused"}}), \
                mock.patch.object(lifecycle, "run_vm_task") as task:
            self.assertFalse(lifecycle.suspend_vm("n", 1))
        task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
