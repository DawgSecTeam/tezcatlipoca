import subprocess
from unittest.mock import patch

from common import ssh_ops

TARGET = {"ip": "192.168.143.4", "vmid": 1634, "box": {"template": "debian13-x"}}


def _run(probe_rcs):
    """Drive wait_for_cloud_init with a scripted ssh; returns (degradations, reboot count)."""
    calls = {"probe": 0, "reboot": 0}
    degradations = []

    def fake_ssh(ctx, ip, cmd, timeout=60, user="ubuntu"):
        if "sudo -n reboot" in cmd:
            calls["reboot"] += 1
            return subprocess.CompletedProcess(cmd, 255, "", "Connection closed")
        rc = probe_rcs[min(calls["probe"], len(probe_rcs) - 1)]
        calls["probe"] += 1
        return subprocess.CompletedProcess(cmd, rc, "", "")

    with patch.object(ssh_ops, "ssh_via_gateway", fake_ssh), \
         patch.object(ssh_ops, "record_degradation",
                      lambda what, detail="": degradations.append((what, detail))), \
         patch.object(ssh_ops, "run_concurrent", lambda items, fn: [fn(t) for t in items]), \
         patch("time.sleep", lambda s: None):
        ssh_ops.wait_for_cloud_init({"box_username": "ironops"}, [TARGET], timeout=240)
    return degradations, calls["reboot"]


def test_stale_flag_predating_boot_is_not_a_failure():
    degradations, reboots = _run([4])
    assert degradations == []
    assert reboots == 0


def test_pending_flag_is_honored_with_a_reboot_then_clean():
    degradations, reboots = _run([3, 0])
    assert degradations == []
    assert reboots == 1


def test_pending_flag_surviving_two_reboots_is_recorded():
    degradations, reboots = _run([3])
    assert degradations == [("reboot-required persists", "192.168.143.4")]
    assert reboots == 2
