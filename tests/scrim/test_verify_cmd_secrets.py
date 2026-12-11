"""The verify command must not put the Quotient admin password on a child argv.

--admin-password=… was readable from /proc/<pid>/cmdline for the life of the pre-T0 verify
(F-077); the password now rides the child's environment, which only that child gets.
A password that looks like an option is fine in the environment (no argparse to confuse).
"""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from scrim import compworld  # noqa: E402
from common.utils import local_python  # noqa: E402

CREDS = {"ENGINE_IP": "10.0.0.253", "ADMIN_PW": "-u!c*i8btz-Bcn", "INJECT_PW": "",
         "BOX_PW": "n0t_sus1", "BOX_USER": "sysadmin", "KEY_PATH": "/k", "VM_USER": "ubuntu"}


class VerifyCmdTests(unittest.TestCase):
    def _cmd(self, password):
        creds = dict(CREDS, ADMIN_PW=password)
        with patch.object(compworld, "_verify_flags", return_value=[]):
            return compworld.verify_cmd("/tmp/comp", creds, "--red-identity")

    def test_hyphen_leading_password_is_never_on_the_argv(self):
        cmd = self._cmd("-u!c*i8btz-Bcn")
        self.assertNotIn("--admin-password=-u!c*i8btz-Bcn", cmd)
        self.assertNotIn("--admin-password", cmd)
        self.assertNotIn("-u!c*i8btz-Bcn", " ".join(cmd))

    def test_ordinary_password_is_never_on_the_argv(self):
        cmd = self._cmd("Abc123")
        self.assertNotIn("--admin-password", " ".join(cmd))
        self.assertNotIn("Abc123", " ".join(cmd))

    def test_verify_uses_the_configured_local_python(self):
        with patch.dict("os.environ", {"TEZ_PYTHON": "/opt/verify/bin/python"}):
            self.assertEqual(self._cmd("Abc123")[0], local_python())
            self.assertEqual(self._cmd("Abc123")[0], "/opt/verify/bin/python")

    def test_verify_uses_the_harness_interpreter_by_default(self):
        with patch.dict("os.environ", {"TEZ_PYTHON": ""}), \
                patch.object(sys, "executable", "/usr/bin/python3"):
            self.assertEqual(self._cmd("Abc123")[0], "/usr/bin/python3")


class PasswordEnvironment(unittest.TestCase):
    def test_the_password_rides_the_child_environment(self):
        env = compworld.verify_env(CREDS)
        self.assertEqual(env[compworld.ADMIN_PW_ENV], "-u!c*i8btz-Bcn")
        # the child still needs the parent's PATH/HOME and the other endpoint env it reads
        for key in ("PATH",):
            if key in os.environ:
                self.assertEqual(env[key], os.environ[key])

    def test_no_password_means_inherited_environment(self):
        self.assertIsNone(compworld.verify_env({"ENGINE_IP": "10.0.0.1"}))


class VerifierReadsTheEnvironment(unittest.TestCase):
    def test_the_verifier_prefers_the_environment_over_the_state_document(self):
        import tempfile
        from verifier import creds as vcreds
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"TEZ_VERIFY_ADMIN_PASSWORD": "-env-pw"}):
            self.assertEqual(vcreds.load_admin_password(Path(td), None), "-env-pw")
            # an explicit --admin-password still wins (manual runs)
            self.assertEqual(vcreds.load_admin_password(Path(td), "cli-pw"), "cli-pw")
