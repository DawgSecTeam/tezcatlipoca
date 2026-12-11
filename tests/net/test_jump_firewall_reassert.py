"""F-080 — a satellite jump must re-assert its firewall, visibly.

Before: the persistence install was swallowed with `|| true` and nothing re-applied the rules,
so a reboot or a failed apt left the jump with kernel FORWARD ACCEPT — satellite teams mutually
routable and blue→red unblocked — until a verify-time probe happened to notice.

Debian gets a systemd oneshot + 30 s timer (the engine's range-firewall pattern); Alpine gets
busybox crond's 1-minute periodic script (no systemd there). A failed install must raise.
"""

import base64
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from net import jump_ops  # noqa: E402

TEAMS = ["103", "104"]


def _run_configure(os_name, fail_on=""):
    cmds = []

    def fake(ip, user, key_path, cmd, timeout=60):
        cmds.append(cmd)
        if "command -v apk" in cmd:
            return SimpleNamespace(returncode=0, stdout=f"{os_name}\n", stderr="")
        if fail_on and fail_on in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="install failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with mock.patch.object(jump_ops, "_jump_ssh", side_effect=fake):
        jump_ops.configure_jump("10.0.0.249", "sysadmin", "/k", TEAMS, "10.0.0.250",
                                red_segment="10.200.0.0/24")
    return cmds


def _uploaded(cmds, path):
    """Decode the file configure_jump uploaded to `path` over ssh."""
    import re
    for cmd in cmds:
        if f"tee {path} " in cmd and "base64 -d" in cmd:
            blob = re.search(r"'([A-Za-z0-9+/=]+)' \| base64 -d", cmd).group(1)
            return base64.b64decode(blob).decode()
    raise AssertionError(f"no upload for {path}: {cmds}")


class DebianJumpReasserts(unittest.TestCase):

    def setUp(self):
        self.cmds = _run_configure("debian")

    def test_a_periodic_reassert_unit_and_timer_are_installed(self):
        timer = _uploaded(self.cmds, "/etc/systemd/system/range-jump-firewall.timer")
        self.assertIn("OnBootSec=30", timer)
        self.assertIn("OnUnitActiveSec=30", timer)
        self.assertTrue(any("enable --now range-jump-firewall.timer" in c for c in self.cmds),
                        "the timer must be enabled, not just written")

    def test_the_reassert_script_reapplies_the_rules_and_sysctl(self):
        script = _uploaded(self.cmds, jump_ops.JUMP_REASSERT)
        self.assertIn("iptables-restore", script)
        self.assertIn("rp_filter=2", script)

    def test_the_persistence_install_is_no_longer_swallowed(self):
        joined = "\n".join(self.cmds)
        self.assertNotIn("iptables-persistent >/dev/null 2>&1 || true", joined)
        self.assertNotIn("netfilter-persistent >/dev/null 2>&1 || true", joined)

    def test_a_failed_rules_apply_is_visible(self):
        with self.assertRaises(RuntimeError):
            _run_configure("debian", fail_on="iptables-restore < /etc/iptables/rules.v4")

    def test_a_failed_timer_install_is_visible(self):
        with self.assertRaises(RuntimeError):
            _run_configure("debian", fail_on="enable --now range-jump-firewall.timer")


class AlpineJumpReasserts(unittest.TestCase):

    def setUp(self):
        self.cmds = _run_configure("alpine")

    def test_a_busybox_crond_periodic_script_is_installed_and_enabled(self):
        script = _uploaded(self.cmds, jump_ops.JUMP_PERIODIC)
        self.assertIn("iptables-restore", script)
        joined = "\n".join(self.cmds)
        self.assertIn("mkdir -p /etc/periodic/1min", joined)
        self.assertIn("crond", joined)
        self.assertTrue(any("rc-service crond" in c for c in self.cmds))

    def test_the_iptables_service_enable_is_no_longer_swallowed(self):
        self.assertNotIn("rc-update add iptables default || true", "\n".join(self.cmds))

    def test_a_failed_periodic_install_is_visible(self):
        with self.assertRaises(RuntimeError):
            _run_configure("alpine", fail_on=jump_ops.JUMP_PERIODIC)


if __name__ == "__main__":
    unittest.main()
