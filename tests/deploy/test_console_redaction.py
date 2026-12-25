# The dashboard persists and serves run stdout, so the live banner must redact credential values (TEZ_REDACT_CONSOLE).
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from deploy_lib.phases import finish  # noqa: E402

SECRETS = {
    "admin": "ADMIN-PW-SECRET",
    "scoring": "SCORING-PW-SECRET",
    "inject": "INJECT-PW-SECRET",
    "team": "TEAM-PW-SECRET",
    "box": "BOX-PW-SECRET",
    "cred": "CRED-PW-SECRET",
}


def _ctx(**overrides):
    ctx = SimpleNamespace(
        name="Demo Comp", comp_name="demo", scenario="red-vs-blue",
        scoring_ip="10.0.0.2", state={},
        admin_password=SECRETS["admin"], scoring_password=SECRETS["scoring"],
        inject_password=SECRETS["inject"], injects=[{"title": "t"}],
        teams={"team1": {"password": SECRETS["team"], "identifier": "101"}},
        box_username="ubuntu", box_password=SECRETS["box"],
        box_creds={"linux-admin": SECRETS["cred"]},
        ssh_key="/k", scoring_user="sysadmin", comp_dir="/comp",
        platform="proxmox")
    for key, value in overrides.items():
        setattr(ctx, key, value)
    return ctx


def _summary(**env):
    out = io.StringIO()
    with mock.patch.dict(os.environ, env, clear=False), contextlib.redirect_stdout(out):
        finish.print_live_summary(_ctx())
    return out.getvalue()


class RedactedBanner(unittest.TestCase):
    def test_no_credential_value_reaches_captured_stdout(self):
        text = _summary(TEZ_REDACT_CONSOLE="1")
        for name, value in SECRETS.items():
            self.assertNotIn(value, text, f"{name} password printed under redaction")
        self.assertIn("is live", text)
        self.assertIn("credentials.txt, mode 0600", text)
        self.assertIn("Admin login:   admin / <redacted>", text)
        self.assertIn("Team logins:", text)
        self.assertIn("team1 / <redacted>", text)
        self.assertIn("Box credlist:  linux-admin/<redacted>", text)

    def test_unset_env_keeps_the_operator_banner(self):
        text = _summary()
        for value in SECRETS.values():
            self.assertIn(value, text)

    def test_empty_value_does_not_enable_redaction(self):
        text = _summary(TEZ_REDACT_CONSOLE="")
        self.assertIn(SECRETS["admin"], text)


class TeardownWarning(unittest.TestCase):
    def _render(self, ctx):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            finish.print_live_summary(ctx)
        return out.getvalue()

    def test_proxmox_warns_vms_stay_up_and_names_the_destroy_command(self):
        text = self._render(_ctx())
        self.assertIn("WARNING: these VMs remain UP on the shared Proxmox hosts", text)
        self.assertIn("python3 destroy-competition.py --comp-dir /comp --yes", text)

    def test_gcp_warns_resources_accrue_cloud_charges_daily(self):
        text = self._render(_ctx(platform="gcp"))
        self.assertIn("WARNING: these GCP resources remain UP and accrue cloud charges", text)
        self.assertIn("every day they stand", text)
        self.assertIn("python3 destroy-competition.py --comp-dir /comp --yes", text)


if __name__ == "__main__":
    unittest.main()
