"""F-036: the portal container gets the minimal account file, never the whole event.conf.

Quotient's event.conf also carries the scoring/inject passwords and the box checks, so a portal
app compromise was a scoreboard-admin upgrade. The portal only authenticates team/admin logins;
`portal-auth.conf` holds exactly those accounts and is what compose mounts.
"""

import io
import sys
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from portal import portal_ops  # noqa: E402
from portal.auth import EventConfAuth  # noqa: E402

TEAMS = {"team1": {"identifier": "101", "password": "pw1"},
         "team2": {"identifier": "102", "password": "pw2"}}


class MinimalPortalInputs(unittest.TestCase):
    def test_auth_conf_holds_only_the_accounts_the_portal_checks(self):
        auth = portal_ops._auth_conf(TEAMS, "admin-pw")
        parsed = tomllib.loads(auth)
        self.assertEqual(parsed["team"],
                         [{"name": "team1", "pw": "pw1"}, {"name": "team2", "pw": "pw2"}])
        self.assertEqual(parsed["admin"], [{"name": "admin", "pw": "admin-pw"}])
        self.assertNotIn("inject", parsed)
        self.assertNotIn("scoring", [e["name"] for e in parsed["admin"]])

    def test_the_portal_still_authenticates_team_and_admin_logins_from_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "portal-auth.conf"
            path.write_text(portal_ops._auth_conf(TEAMS, "admin-pw"))
            auth = EventConfAuth(path)
            self.assertEqual(auth.check("team1", "pw1"), ("team", "team1"))
            self.assertEqual(auth.check("admin", "admin-pw"), ("admin", "admin"))
            self.assertIsNone(auth.check("team1", "wrong"))
            # The automation account is not a portal login and was never shipped.
            self.assertIsNone(auth.check("scoring", "anything"))

    def test_compose_mounts_the_minimal_file_not_event_conf(self):
        compose = (_REPO / "portal" / "compose.yaml").read_text()
        self.assertIn("./portal-auth.conf:/config/portal-auth.conf:ro", compose)
        self.assertNotIn("/opt/quotient/config/event.conf", compose)

    def test_env_points_the_app_at_the_minimal_file(self):
        env = portal_ops._env_file("session-key", True, "student-key")
        self.assertIn("PORTAL_EVENT_CONF=/config/portal-auth.conf", env)

    def test_the_bundle_ships_the_account_file_0600(self):
        auth = portal_ops._auth_conf(TEAMS, "admin-pw")
        tar = portal_ops.bundle({"comp": "c"}, "PORTAL_SECRET_KEY=x\n", auth)
        with tarfile.open(fileobj=io.BytesIO(tar)) as bundle:
            member = bundle.getmember("portal-auth.conf")
            body = bundle.extractfile(member).read().decode()
        self.assertEqual(member.mode, 0o600)
        self.assertEqual(tomllib.loads(body)["admin"][0]["pw"], "admin-pw")


if __name__ == "__main__":
    unittest.main()
