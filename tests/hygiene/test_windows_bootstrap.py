"""Windows bootstrap script content: the base-windows-server template ships all
three firewall profiles disabled, so firewall rules (sshd, RDP) and any later
firewall-rule effect are dead paper until the profiles are enabled
(caught live: RDP listener up, every external 3389 dial filtered).
Captured-script tests; no network."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from common import windows_ops


def _capture_bootstrap_calls(features=()):
    calls = []

    def fake_exec(node, vmid, script, timeout=0):
        calls.append(script)
        return 0, "", ""

    with patch.object(windows_ops, "_wait_for_windows_setup_complete", return_value=True), \
         patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec), \
         patch.object(windows_ops, "wait_for_guest_agent", return_value=True) as wait, \
         patch.object(windows_ops, "_windows_boot_time", side_effect=["100", "200"]), \
         patch.object(windows_ops.time, "sleep"):
        windows_ops.bootstrap_windows_box("n", 1, "192.168.125.3", "192.168.125.1",
                                          "192.168.125.2", "pw", features=features)
    return calls, wait


def _capture_bootstrap_script(features=()):
    return _capture_bootstrap_calls(features)[0][0]




class FirewallProfiles(unittest.TestCase):

    def test_profile_enable_precedes_rule_enables(self):
        script = _capture_bootstrap_script()
        self.assertLess(script.index("Set-NetFirewallProfile"),
                        script.index("Enable-NetFirewallRule"))


class DefenderPreferences(unittest.TestCase):
    def test_the_cmdlet_is_guarded_before_use(self):
        # A box whose Defender was removed has no Set-MpPreference; with
        # $ErrorActionPreference='Stop' an unguarded call aborts the whole
        # bootstrap on a resume (live: run-73f38274).
        script = _capture_bootstrap_script()
        self.assertIn("Get-Command Set-MpPreference", script)
        self.assertLess(script.index("Get-Command Set-MpPreference"),
                        script.index("Set-MpPreference -DisableRealtimeMonitoring"))


class IisManagement(unittest.TestCase):
    def test_management_tools_install_when_requested(self):
        script = _capture_bootstrap_script(features=("Web-Scripting-Tools",))
        self.assertIn("Install-WindowsFeature -Name @('Web-Scripting-Tools')", script)
        self.assertIn("-IncludeManagementTools", script)

    def test_a_feature_install_waits_for_a_real_reboot(self):
        calls, wait = _capture_bootstrap_calls(features=("Web-Scripting-Tools",))
        self.assertTrue(any("Restart-Computer" in c for c in calls))
        wait.assert_called_once()

    def test_no_feature_install_by_default(self):
        self.assertNotIn("Install-WindowsFeature", _capture_bootstrap_script())


class RdpRules(unittest.TestCase):
    def test_enables_rdp_service_and_firewall_rules(self):
        script = _capture_bootstrap_script()
        self.assertIn("fDenyTSConnections -Value 0", script)
        self.assertIn("Set-Service -Name TermService -StartupType Automatic", script)
        self.assertIn("Start-Service -Name TermService", script)
        self.assertIn("RemoteDesktop-UserMode-In-TCP", script)
        self.assertIn("RemoteDesktop-UserMode-In-UDP", script)


if __name__ == "__main__":
    unittest.main()


class StaticAddressAcrossAdapters(unittest.TestCase):
    """A clone can report no holder through Get-NetIPAddress while New-NetIPAddress still
    calls the address a duplicate — the MSFT_NetIPAddress instance store holds a ghost the
    cmdlet's view cannot see (run-d6fb9214). netsh replaces the interface config and does
    not consult that store, so it is the assignment path, with a read-back that fails loud."""

    def test_the_assignment_uses_netsh_and_verifies_the_result(self):
        script = _capture_bootstrap_script()
        self.assertIn("netsh interface ipv4 set address", script)
        # netsh runs only when the target adapter lacks the address
        self.assertIn("$onTarget.Count -eq 0", script)
        # the netsh failure path still has the cmdlet fallback
        self.assertIn("New-NetIPAddress -InterfaceIndex $adapter.ifIndex", script)
        # and the result is read back, never assumed
        self.assertIn("$assigned.Count -eq 0", script)
        self.assertIn("is not on adapter", script)

    def test_a_present_address_skips_reassignment(self):
        script = _capture_bootstrap_script()
        # the guard precedes netsh, so an already-correct box does nothing
        self.assertLess(script.index("$onTarget = @(Get-NetIPAddress"),
                        script.index("netsh interface ipv4 set address"))


class FtpPin(unittest.TestCase):
    """The scored FTP pin speaks plaintext on 21, and a new IIS FTP site requires SSL on the
    control channel: every scored login died on 534 (run-e1d455bf-run19). The bootstrap now
    re-asserts the readable policy on every clone and refuses to report success unless the box
    answers an anonymous login itself."""

    def test_ftp_sites_are_made_plaintext_and_proven(self):
        script = _capture_bootstrap_script()
        self.assertIn("Get-Service ftpsvc", script)
        # the section is inline in applicationHost and every config API refuses it there
        self.assertIn("Stop-Service ftpsvc", script)
        self.assertIn("<ftpServer>", script.replace("CreateElement('ftpServer')", "<ftpServer>"))
        self.assertIn("'anonymousAuthentication', 'basicAuthentication'", script)
        self.assertIn("controlChannelPolicy', 'SslAllow'", script)
        self.assertIn("S-1-5-7", script)
        self.assertIn("ftp.exe -v -n", script)
        self.assertIn("does not answer a plaintext anonymous login", script)


class DefaultRoute(unittest.TestCase):
    """Both netsh and New-NetRoute read the same MSFT_NetRoute instance store, and a ghost
    route the cmdlet cannot delete makes New-NetRoute fail with Error 87 ('Instance already
    exists'), which aborts the whole script under $ErrorActionPreference='Stop'
    (run-e1d455bf-run17's 133-ad01 bootstrap died exactly there)."""

    def test_the_route_is_created_defensively_and_read_back(self):
        script = _capture_bootstrap_script()
        self.assertIn("netsh interface ipv4 add route", script)
        self.assertIn("netsh interface ipv4 delete route", script)
        self.assertIn("Get-NetRoute -InterfaceIndex $adapter.ifIndex", script)
        self.assertIn("is not on adapter", script)
        self.assertLess(script.index("New-NetRoute"),
                        script.index("netsh interface ipv4 add route"))
