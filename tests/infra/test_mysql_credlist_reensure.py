"""The phase-6 credlist SQL re-ensure: mysql final-stage plants rebuild the auth
tables, so the users fix_services created pre-plant must be re-added after it."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from guests import service_fixup_ops
from guests.service_fixup_ops import (
    mysql_credlist_reensure_script,
    reensure_mysql_credlist_users,
    service_fixup_script,
)


CREDS = {"lead": "pw-lead", "records": "pw-records"}


class ScriptTest(unittest.TestCase):
    def test_creates_every_credlist_account(self):
        script = mysql_credlist_reensure_script(CREDS.items())
        for name in CREDS:
            self.assertIn(f"CREATE USER IF NOT EXISTS '{name}'@'%'", script)
            self.assertIn(f"GRANT ALL PRIVILEGES ON *.* TO '{name}'@'%'", script)
        self.assertIn("FLUSH PRIVILEGES;", script)


class ServiceFixupTest(unittest.TestCase):
    def test_mysql_fixup_covers_the_fedora_config_path(self):
        script = service_fixup_script(["mysql"], CREDS)
        self.assertIn("/etc/my.cnf.d/mariadb-server.cnf", script)


class ReensureTest(unittest.TestCase):
    def setUp(self):
        # setdefault leaked this into every later test in the process; scope it.
        env = mock.patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "test-pve"})
        env.start()
        self.addCleanup(env.stop)
        self.calls = []

        def fake_ssh(ctx, ip, cmd, timeout=60, user=None):
            self.calls.append(("ssh", ip, cmd))
            out = type("R", (), {"returncode": 0, "stderr": ""})()
            return out

        def fake_agent(node, vmid, script, timeout=120):
            self.calls.append(("agent", vmid, script))
            return (0, "", "")

        self._orig = (service_fixup_ops.ssh_via_gateway, service_fixup_ops.guest_agent_exec_root)
        service_fixup_ops.ssh_via_gateway = fake_ssh
        service_fixup_ops.guest_agent_exec_root = fake_agent

    def tearDown(self):
        service_fixup_ops.ssh_via_gateway, service_fixup_ops.guest_agent_exec_root = self._orig

    def _comp_dir(self, services):
        d = tempfile.mkdtemp(prefix="tz-credlist-")
        (Path(d) / "box_services.json").write_text(json.dumps(services))
        return Path(d)

    def test_only_mysql_pinned_boxes_touched(self):
        comp = self._comp_dir({"db01": ["ssh", "mysql"], "web01": ["ssh", "nginx"]})
        targets = [
            {"box_name": "db01", "ip": "192.168.120.6", "vmid": 1404},
            {"box_name": "web01", "ip": "192.168.120.4", "vmid": 1402},
        ]
        reensure_mysql_credlist_users(comp, targets, {"box_username": "medic"}, CREDS)
        ips = [ip for kind, ip, _ in self.calls if kind == "ssh"]
        self.assertEqual(ips, ["192.168.120.6"])





if __name__ == "__main__":
    unittest.main()
