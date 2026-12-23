import base64
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from engine import engine_health_ops  # noqa: E402


class HealthcheckStatusMarker(unittest.TestCase):
    def test_every_failure_increments_the_counter_and_the_run_ends_with_a_status(self):
        script = engine_health_ops.healthcheck_script()
        self.assertIn("STATUS=/var/log/range-healthcheck.status", script)
        self.assertIn("FAILS=0", script)
        self.assertGreaterEqual(script.count('  fail "'), 5)
        direct = [line for line in script.splitlines() if "FAIL" in line and ">>" in line]
        self.assertEqual(len(direct), 1, direct)
        self.assertIn('echo "$(ts) FAIL $1" >> "$LOG"', direct[0])
        self.assertIn("FAILS=$((FAILS + 1))", script)
        self.assertIn('echo "OK $(ts)" > "$STATUS"', script)
        self.assertIn('echo "FAIL $FAILS $(ts)" > "$STATUS"', script)

    def test_gcp_adds_its_egress_check_to_the_same_marker(self):
        script = engine_health_ops.healthcheck_script("gcp")
        self.assertIn("docker-egress MASQUERADE", script)
        self.assertIn('echo "FAIL $FAILS $(ts)" > "$STATUS"', script)

    def test_installer_seeds_a_pending_marker_before_the_first_timer_run(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(engine_health_ops.subprocess, "run", fake_run):
            engine_health_ops.install_range_healthcheck(
                {"ssh_key_path": "/k", "scoring_engine_ip": "10.0.0.10",
                 "vm_username": "ubuntu"})
        remote = calls[0][-1]
        self.assertIn("/var/log/range-healthcheck.status", remote)
        self.assertIn("PENDING", remote)
        blobs = re.findall(r"echo '([A-Za-z0-9+/=]+)' \| base64 -d", remote)
        decoded = [base64.b64decode(blob).decode() for blob in blobs]
        self.assertIn(engine_health_ops.healthcheck_script(), decoded)


if __name__ == "__main__":
    unittest.main()
