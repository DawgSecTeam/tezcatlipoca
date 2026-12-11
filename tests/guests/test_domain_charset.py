"""A team domain is composed from Compfile domain_prefix/domain_suffix (competition-authored)
and reaches a shell grep pattern and a PowerShell -Identity argument. The deploy-boundary
validator refuses non-DNS domains, but each sink must still keep the value a data word:
captured commands, nothing executed."""

import shlex
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from guests import domain_ops  # noqa: E402

HOSTILE_DOMAINS = ["team; id", "x'; id; echo '", "team $(id)"]


def _capture_probe_commands(domain, member_ip="192.168.101.10"):
    """Run _probe_joined against patched channels and capture every composed command."""
    commands = []
    box = {"name": "ubuntu-box", "template": "ubuntu-24.04"}

    def fake_agent(node, vmid, script, timeout=0):
        commands.append(script)
        return 0, "NOT", ""

    def fake_ssh(ctx, ip, cmd, *, timeout=60, user="ubuntu"):
        commands.append(cmd)
        return SimpleNamespace(returncode=0, stdout="NOT")

    with patch.object(domain_ops, "guest_agent_exec_root", side_effect=fake_agent), \
            patch.object(domain_ops, "ssh_via_gateway", side_effect=fake_ssh):
        joined = domain_ops._probe_joined(
            "node", box, 1210, domain, member_ip=member_ip,
            engine_ctx={"ssh_key_path": "/tmp/test-key", "scoring_engine_ip": "10.0.0.9"})
    return commands, joined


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


class RealmProbeQuoting(unittest.TestCase):
    def test_a_benign_domain_composes_the_expected_regex(self):
        self.assertEqual(
            domain_ops._realm_probe_cmd("team101.local"),
            "realm list 2>/dev/null | grep -qi 'domain-name: *team101.local' "
            "&& echo JOINED || echo NOT")

    def test_every_probe_sink_keeps_a_hostile_domain_inside_the_pattern(self):
        for domain in HOSTILE_DOMAINS:
            with self.subTest(domain=domain):
                commands, joined = _capture_probe_commands(domain)
                self.assertFalse(joined)
                # both sinks (guest agent + ssh fallback) are captured
                self.assertEqual(len(commands), 2)
                for cmd in commands:
                    argv = shlex.split(cmd)
                    self.assertEqual(argv[argv.index("-qi") + 1],
                                     f"domain-name: *{domain}")
                    # and the grep's own && / || chain is untouched after it
                    self.assertEqual(argv[argv.index("-qi") + 2:],
                                     ["&&", "echo", "JOINED", "||", "echo", "NOT"])
                    self.assertNotIn(";", argv)


class PasswordPolicyScriptQuoting(unittest.TestCase):
    def test_a_hostile_domain_is_one_single_quoted_ps_literal(self):
        for domain in HOSTILE_DOMAINS:
            with self.subTest(domain=domain):
                script = domain_ops._disable_complexity_script(domain)
                self.assertEqual(
                    _ps_single_quoted_tokens(script),
                    [(False, "Set-ADDefaultDomainPasswordPolicy"),
                     (False, "-Identity"),
                     (True, domain),
                     (False, "-ComplexityEnabled"),
                     (False, "$false")])


if __name__ == "__main__":
    unittest.main()
