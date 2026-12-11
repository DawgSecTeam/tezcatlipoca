"""Portal deploy side (portal_ops): portal.json, private origin, bundle, phase-8 hook."""

import contextlib
import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from portal import portal_ops  # noqa: E402

TEAMS = {"team1": {"identifier": "101", "password": "a"},
         "team2": {"identifier": "102", "password": "b"}}
BOXES = [{"name": "web01", "template": "ubuntu24.04-fix", "last_octet": 10},
         {"name": "dc01", "template": "windows-server-2022", "last_octet": 20},
         {"name": "fw01", "template": "pfsense", "last_octet": 1, "unmanaged": True,
          "in_path": True},
         {"name": "appliance", "template": "vyos", "last_octet": 30, "unmanaged": True}]


def _targets():
    out = []
    for team, data in TEAMS.items():
        for i, b in enumerate(BOXES):
            tid = int(data["identifier"])
            out.append({"team_key": team, "box_name": b["name"], "vmid": 200 + tid * 10 + i,
                        "ip": f"192.168.{tid}.{b['last_octet']}"})
    return out


NODES = {"pve": {"pve_node": "proxmox", "endpoint": "https://203.0.113.10:8006",
                 "token_env": "T", "tls_fingerprint": "", "vmids": []}}
TOKENS = {"pve": {"user": "u@pve", "token_id": "u@pve!portal", "secret": "s3"}}

PROBE_TEAMS = {"team1": {"identifier": "101", "password": "pw1"},
               "team2": {"identifier": "102", "password": "pw2"}}


def _config(**kw):
    args = dict(comp_name="probe", run_id="run-abc", event_name="Probe",
                scoreboard_url="http://e", teams=TEAMS, boxes=BOXES, targets=_targets(),
                placement=None, default_node="pve", nodes=NODES, tokens=TOKENS)
    args.update(kw)
    return portal_ops.build_portal_config(**args)


class BuildConfig(unittest.TestCase):
    def test_boxes_per_team_with_os_and_firewall(self):
        cfg = _config()
        boxes = {b["name"]: b for b in cfg["teams"]["team1"]["boxes"]}
        self.assertEqual(sorted(boxes), ["dc01", "fw01", "web01"])  # appliance left out
        self.assertEqual(boxes["dc01"]["os"], "windows")
        self.assertEqual(boxes["web01"]["os"], "linux")
        self.assertTrue(boxes["fw01"]["firewall"])
        self.assertEqual(boxes["web01"]["vmid"], 1210)
        self.assertEqual(cfg["teams"]["team2"]["boxes"][0]["ip"], "192.168.102.10")
        self.assertEqual(cfg["nodes"]["pve"]["token"], "u@pve!portal=s3")


    def test_a_node_without_a_token_is_omitted(self):
        cfg = _config(tokens={})
        self.assertEqual(cfg["nodes"], {})
        self.assertEqual(len(cfg["teams"]["team1"]["boxes"]), 3)  # still listed



def _probe_config(nodes=("pve-a", "pve-b")):
    return {"comp": "probe", "nodes": {n: {} for n in nodes},
            "teams": {"team1": {"boxes": [{"name": "web01", "node": "pve-a"},
                                          {"name": "web02", "node": "pve-a"},
                                          {"name": "db01", "node": "pve-b"}]},
                      "team2": {"boxes": [{"name": "fw01", "node": "pve-a"}]}}}


class ProbeArgs(unittest.TestCase):
    def test_every_node_contributes_a_sample(self):
        args = portal_ops.check_args("probe", PROBE_TEAMS, "admin", _probe_config())
        self.assertEqual({s["node"] for s in args["node_samples"]}, {"pve-a", "pve-b"})
        self.assertEqual(args["missing_nodes"], [])
        self.assertEqual(len(args["relay_targets"]), 2)  # default 1: per-node pass unchanged

    def test_a_node_without_a_box_is_reported_not_skipped(self):
        args = portal_ops.check_args("probe", PROBE_TEAMS, "admin",
                                     _probe_config(nodes=("pve-a", "pve-b", "pve-c")))
        self.assertEqual(args["missing_nodes"], ["pve-c"])

    def test_concurrency_adds_boxes_up_to_n(self):
        args = portal_ops.check_args("probe", PROBE_TEAMS, "admin", _probe_config(),
                                     concurrency=3)
        self.assertEqual(args["concurrency"], 3)
        self.assertEqual(len(args["relay_targets"]), 3)
        self.assertEqual({s["node"] for s in args["node_samples"]}, {"pve-a", "pve-b"})
        self.assertEqual(len({(t["team"], t["box"]) for t in args["relay_targets"]}), 3)


class Bundle(unittest.TestCase):
    def test_bundle_ships_sources_and_secrets_0600(self):
        auth = portal_ops._auth_conf({"team1": {"password": "pw1"}}, "admin-pw")
        tar = portal_ops.bundle({"comp": "c"}, "PORTAL_SECRET_KEY=x\n", auth)
        with tarfile.open(fileobj=io.BytesIO(tar)) as t:
            members = {m.name: m for m in t.getmembers()}
        for name in ("app.py", "auth.py", "console.py", "ops_sync.py",
                     "Dockerfile", "compose.yaml",
                     "frontend/package.json", "frontend/package-lock.json",
                     "frontend/src/pages/Console.jsx", "frontend/src/pages/Packet.jsx",
                     "frontend/src/ui-kit/kit.jsx", "frontend/src/ui-kit/ui.jsx",
                     "frontend/src/ui-kit/tokens.css", "frontend/src/ui-kit/MarkdownView.jsx",
                     "portal.json", "portal-auth.conf", ".env"):
            self.assertIn(name, members)
        self.assertEqual(members[".env"].mode, 0o600)
        self.assertEqual(members["portal.json"].mode, 0o600)
        self.assertEqual(members["portal-auth.conf"].mode, 0o600)
        # Source only: the image runs `npm ci` + `vite build` itself.
        self.assertFalse(any("node_modules" in n or "/dist/" in n or "__pycache__" in n
                             for n in members))


def test_private_origin_gets_its_own_secret():
    env = portal_ops._env_file("session-key", True, "student-key")
    assert "PORTAL_STUDENT_SECRET=student-key" in env
    assert "PORTAL_SECRET_KEY=session-key" in env
    assert "PORTAL_COOKIE_SECURE=0" in env
    assert b"cloudflared" not in (ROOT / "portal" / "compose.yaml").read_bytes()


# deploy_portal is opt-in and must never fail the deploy
class DeployHook(unittest.TestCase):
    def setUp(self):
        # Phase 8 fingerprints the restore point it just took; that is not what the hook is under
        # test for, and the probes reach the hypervisor.
        self.enterContext(patch("deploy_lib.phases._snapshots.record_fingerprint"))

    def _ctx(self, d, compfile):
        (d / "Compfile").write_text(compfile)
        saved = []

        class Ctx:
            comp_dir = d
            state = {}

            def save_state(self):
                saved.append(dict(self.state))
        return Ctx(), saved

    def test_off_without_the_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, saved = self._ctx(Path(tmp), "name probe\n")
            with patch.object(portal_ops, "_deploy_portal") as inner:
                portal_ops.deploy_portal(ctx)
        inner.assert_not_called()

    def test_a_failure_is_a_degradation_not_an_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, saved = self._ctx(Path(tmp), "portal 1\n")
            with patch.object(portal_ops, "_deploy_portal", side_effect=RuntimeError("boom")), \
                    patch.object(portal_ops, "timed",
                                 side_effect=lambda *a, **k: contextlib.nullcontext()), \
                    patch.object(portal_ops, "record_degradation") as degr, \
                    contextlib.redirect_stdout(io.StringIO()):
                portal_ops.deploy_portal(ctx)
        degr.assert_called_once()
        self.assertFalse(ctx.state["portal_up"])

    def test_phase8_calls_the_hook_last(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from _deploy_patch import dpatch
        from deploy_lib.phases import seed as dl_seed

        order = []

        class Ctx:
            from_phase, comp_dir, scoring_ip = 1, Path("/nonexistent"), "10.0.0.9"
            teams, admin_password, injects = {}, "a", []
            boxes, box_creds = [], {}  # falsy: the event.conf drift branch is not under test here
            all_targets, engine_vmid, node = [], 1000, "pve"
            state = {"seeded": True, "engine_unpaused": True}

            def save_state(self):
                pass

        with dpatch("wait_for_http"), dpatch("engine_paused", return_value=False), \
                dpatch("snap_engine"), \
                dpatch("timed", side_effect=lambda *a, **k: contextlib.nullcontext()), \
                dpatch("deploy_portal", side_effect=lambda ctx: order.append("portal")), \
                contextlib.redirect_stdout(io.StringIO()):
            dl_seed.phase8_seed(Ctx())
        self.assertEqual(order, ["portal"])


if __name__ == "__main__":
    unittest.main()
