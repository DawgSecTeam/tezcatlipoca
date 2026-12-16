"""An Alpine member is probed through Samba; realmd is not installed there."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

import verifier.domains as v_domains  # noqa: E402


class AlpineDomainProbeTests(unittest.TestCase):

    def test_member_probe_uses_net_ads_testjoin(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        comp = Path(tmp.name)
        (comp / "Compfile").write_text("domain_prefix team\ndomain_suffix .local\n")
        (comp / "boxes.json").write_text(json.dumps(
            [{"name": "edge01", "template": "base-alpine3.23-fix"}]))
        (comp / "domain_roles.json").write_text(json.dumps({"edge01": "member"}))
        seen = []

        def fake_agent(node, vmid, script, timeout=120):
            seen.append(script)
            return 0, "JOINED=1\n", ""

        out = io.StringIO()
        with patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "node"}), \
                patch.object(v_domains, "guest_agent_exec_root", side_effect=fake_agent), \
                contextlib.redirect_stdout(out):
            v_domains.check_domains(comp, {"team1": {"identifier": 104}}, [])

        self.assertEqual(len(seen), 1, out.getvalue())
        self.assertIn("net ads testjoin", seen[0])
        self.assertNotIn("realm list", seen[0])


if __name__ == "__main__":
    unittest.main()
