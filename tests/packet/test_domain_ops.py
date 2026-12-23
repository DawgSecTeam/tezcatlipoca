import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from guests import domain_ops
from common import windows_ops
from redeploy.redeploy_plant_ops import _domain_config_path


class DomainOrderingTests(unittest.TestCase):


    def test_adws_and_dns_gates_precede_domain_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp_dir = Path(tmp)
            (comp_dir / "domain_roles.json").write_text(
                json.dumps({"dc01": "dc", "win01": "member"})
            )
            config = comp_dir / "nakon.json"
            config.write_text(json.dumps({"machines": [
                {"name": "dc01-team105", "ip": "192.168.105.6", "configurations": []},
                {"name": "win01-team105", "ip": "192.168.105.7", "configurations": []},
            ]}))
            boxes = [
                {"name": "dc01", "template": "base-windows-server"},
                {"name": "win01", "template": "base-windows-server"},
            ]
            events = []

            def run_config(machine, configs, *args, **kwargs):
                events.append(("config", machine["name"], [
                    c if isinstance(c, str) else c["name"] for c in configs
                ]))

            def wait_adws(*args, **kwargs):
                events.append(("adws",))
                return "S-1-5-21-1-2-3"

            def wait_dns(*args, **kwargs):
                events.append(("dns",))
                return True

            with patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "node"}), \
                 patch.object(domain_ops, "guest_agent_exec_windows",
                             return_value=(0, "0|WORKGROUP", "")), \
                 patch.object(domain_ops, "_run_single_nakon_config", side_effect=run_config), \
                 patch.object(domain_ops, "wait_for_guest_agent", return_value=True), \
                 patch.object(domain_ops, "wait_for_windows_sshd"), \
                 patch.object(domain_ops, "wait_for_adws", side_effect=wait_adws), \
                 patch.object(domain_ops, "wait_for_dc_dns", side_effect=wait_dns), \
                 patch.object(domain_ops, "dns_repoint_windows_box"), \
                 patch.object(domain_ops, "_probe_joined", side_effect=[False, True]), \
                 patch.object(domain_ops.time, "sleep"):
                domain_ops.deploy_domain_configs(
                    {"team1": {"identifier": "105"}}, boxes, comp_dir,
                    config, "key", "scoring", "10.0.0.248", "password",
                )

            adws_index = next(i for i, event in enumerate(events) if event[0] == "adws")
            ad_config_index = next(i for i, event in enumerate(events)
                                   if event[0] == "config" and event[1] == "dc01-team105"
                                   and "Add User Account" in event[2])
            dns_index = next(i for i, event in enumerate(events) if event[0] == "dns")
            join_index = next(i for i, event in enumerate(events)
                              if event[0] == "config" and event[1] == "win01-team105")
            self.assertLess(adws_index, ad_config_index)
            self.assertLess(dns_index, join_index)
            self.assertEqual(events[ad_config_index][2][:2],
                             ["Add User Account", "Elevate User Account"])
            self.assertEqual(events[ad_config_index][2][2:],
                             ["Disable System Firewall", "Removing all auditing"])


class AlpineJoinPathTests(unittest.TestCase):

    def test_alpine_member_uses_samba_not_the_realmd_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp_dir = Path(tmp)
            (comp_dir / "domain_roles.json").write_text(
                json.dumps({"dc01": "dc", "edge01": "member"})
            )
            config = comp_dir / "nakon.json"
            config.write_text(json.dumps({"machines": [
                {"name": "dc01-team105", "ip": "192.168.105.2", "configurations": []},
                {"name": "edge01-team105", "ip": "192.168.105.6", "user": "sysadmin",
                 "configurations": []},
            ]}))
            boxes = [
                {"name": "dc01", "template": "base-windows-server"},
                {"name": "edge01", "template": "base-alpine3.23-fix"},
            ]
            calls = []

            def run_config(machine, configs, *args, **kwargs):
                calls.append(("nakon", machine["name"], [
                    c if isinstance(c, str) else c["name"] for c in configs
                ]))

            def join_alpine(*args, **kwargs):
                calls.append(("alpine", args))

            with patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "node"}), \
                 patch.object(domain_ops, "guest_agent_exec_windows",
                              return_value=(0, "0|WORKGROUP", "")), \
                 patch.object(domain_ops, "_run_single_nakon_config",
                              side_effect=run_config), \
                 patch.object(domain_ops, "wait_for_guest_agent", return_value=True), \
                 patch.object(domain_ops, "wait_for_windows_sshd"), \
                 patch.object(domain_ops, "wait_for_adws",
                              return_value="S-1-5-21-1-2-3"), \
                 patch.object(domain_ops, "wait_for_dc_dns", return_value=True), \
                 patch.object(domain_ops, "dns_repoint_windows_box"), \
                 patch.object(domain_ops, "_probe_joined", side_effect=[False, True]), \
                 patch.object(domain_ops, "_join_alpine_member", side_effect=join_alpine), \
                 patch.object(domain_ops, "ssh_via_gateway",
                              return_value=SimpleNamespace(returncode=0, stdout="",
                                                           stderr="")), \
                 patch.object(domain_ops.time, "sleep"):
                domain_ops.deploy_domain_configs(
                    {"team1": {"identifier": "105"}}, boxes, comp_dir,
                    config, "key", "scoring", "10.0.0.248", "password",
                    engine_ctx={"ssh_key_path": "/k", "vm_username": "scoring",
                                "scoring_engine_ip": "10.0.0.248"},
                )

            alpine_calls = [entry[1] for entry in calls if entry[0] == "alpine"]
            self.assertEqual(len(alpine_calls), 1)
            _ctx, ip, domain, dc_ip, admin, password, hostname, user = alpine_calls[0]
            self.assertEqual(ip, "192.168.105.6")
            self.assertEqual(domain, "team105.local")
            self.assertEqual(dc_ip, "192.168.105.2")
            self.assertEqual(admin, "Administrator")
            self.assertEqual(password, "password")
            self.assertEqual(hostname, "edge01")
            self.assertEqual(user, "sysadmin")
            self.assertFalse(any(entry[0] == "nakon" and entry[1] == "edge01-team105"
                                 for entry in calls))


if __name__ == "__main__":
    unittest.main()
