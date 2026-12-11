"""Windows bootstrap/probe PowerShell scripts take competition-authored values: the local
Administrator password (`net user`) and the composed team domain (the DC DNS probe's -Name).
In the old double-quoted / bare forms a `$(`, `"` or `;` broke out of the string and the rest
became PowerShell (F-016). Captured scripts; nothing is executed or dialed."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from common import windows_ops  # noqa: E402


def _capture_bootstrap_script(admin_password):
    calls = []

    def fake_exec(node, vmid, script, timeout=0):
        calls.append(script)
        return 0, "", ""

    with patch.object(windows_ops, "_wait_for_windows_setup_complete", return_value=True), \
            patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec), \
            patch.object(windows_ops, "wait_for_guest_agent", return_value=True), \
            patch.object(windows_ops.time, "sleep"):
        windows_ops.bootstrap_windows_box("n", 1, "192.168.125.3", "192.168.125.1",
                                          "192.168.125.2", admin_password)
    return calls[0]


def _ps_single_quoted_tokens(script):
    """PowerShell command line as [(is_single_quoted_literal, text)], doubling-aware."""
    tokens, i = [], 0
    while i < len(script):
        if script[i].isspace():
            i += 1
        elif script[i] == "'":
            i += 1
            buf = []
            while True:
                if script[i] == "'":
                    if i + 1 < len(script) and script[i + 1] == "'":
                        buf.append("'")
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    buf.append(script[i])
                    i += 1
            tokens.append((True, "".join(buf)))
        else:
            start = i
            while i < len(script) and not script[i].isspace() and script[i] != "'":
                i += 1
            tokens.append((False, script[start:i]))
    return tokens


def _net_user_tokens(script):
    line = next(l for l in script.splitlines() if l.strip().startswith("net user"))
    return _ps_single_quoted_tokens(line.strip())


class NetUserPasswordQuoting(unittest.TestCase):
    def test_a_command_substitution_password_is_one_single_quoted_literal(self):
        password = "pw$(id)"
        script = _capture_bootstrap_script(password)
        self.assertEqual(_net_user_tokens(script),
                         [(False, "net"), (False, "user"), (False, "Administrator"),
                          (True, password)])
        # the old double-quoted interpolation let $() run; that form must not come back
        self.assertNotIn(f'"{password}"', script)

    def test_a_password_carrying_a_quote_is_doubled_not_a_breakout(self):
        password = "pw'\"$(id)"
        script = _capture_bootstrap_script(password)
        self.assertEqual(_net_user_tokens(script)[-1], (True, password))
        self.assertNotIn(f'"{password}"', script)

    def test_a_benign_password_is_still_the_expected_argument(self):
        self.assertEqual(_net_user_tokens(_capture_bootstrap_script("S3cretPW"))[-1],
                         (True, "S3cretPW"))


def _capture_dc_dns_script(domain):
    scripts = []

    def fake_exec(node, vmid, script, timeout=0):
        scripts.append(script)
        return 0, "true", ""

    with patch.object(windows_ops, "guest_agent_exec_windows", side_effect=fake_exec):
        found = windows_ops.wait_for_dc_dns("n", 1, domain, "192.168.101.10", timeout=60)
    assert found
    return scripts[0]


class DcDnsProbeQuoting(unittest.TestCase):
    def test_a_hostile_domain_is_one_single_quoted_ps_literal(self):
        tokens = _ps_single_quoted_tokens(_capture_dc_dns_script("team; id"))
        self.assertEqual(tokens[tokens.index((False, "-Name")) + 1],
                         (True, "_ldap._tcp.dc._msdcs.team; id"))
        self.assertNotIn((False, "id"), tokens)

    def test_a_benign_domain_is_still_the_expected_argument(self):
        tokens = _ps_single_quoted_tokens(_capture_dc_dns_script("team101.local"))
        self.assertEqual(tokens[tokens.index((False, "-Name")) + 1],
                         (True, "_ldap._tcp.dc._msdcs.team101.local"))


if __name__ == "__main__":
    unittest.main()
