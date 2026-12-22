"""A1 — a resumed deploy must not keep scoring a pre-fix pin set.

run-14ac7f14: attempt-1 baked event.conf at phase 3, the box_services fix (IIS→SMB)
landed at the failure boundary, phases 4–8 resumed — and run-bd70a985 started every
team with a phantom win01-iis pin while win01-smb never scored. ensure_event_conf_current
compares parsed TOML and re-pushes on drift; format-only differences are not drift.

F-081: unreadable inputs refuse instead of silently skipping the check, credlist contents
are compared too, and a rewrite invalidates the `seeded` resume flag.
"""

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))

import toml  # noqa: E402
from engine import engine_cmd_ops, engine_event_ops  # noqa: E402

TEAMS = {"team1": {"identifier": "130", "password": "pw1!"}}
BOXES = [{"name": "win01", "last_octet": 3}]
CTX = {"ssh_key_path": "/k", "scoring_engine_ip": "10.0.0.1", "vm_username": "ops"}
SERVICES = {"win01": ["New SMB Share"]}
CREDS = {"analyst": "pw"}


def _desired():
    conf = engine_event_ops.build_event_conf(
        engine_event_ops._quotient_ctx(TEAMS, BOXES, "c1", "adminpw", None, None),
        SERVICES)
    return toml.dumps(conf)


class _Result:
    def __init__(self, stdout=""):
        self.stdout = stdout


def _fake(calls, live_toml, credlists=None, unreadable=()):
    credlists = credlists if credlists is not None else {
        "win01.credlist": "analyst,pw\n", "linux.credlist": "analyst,pw\n"}

    def run(ctx, cmd, step, check=True, timeout=60, capture=False, input=None):
        calls.append((step, cmd, input))
        if "cat" in cmd:
            if any(name in cmd for name in unreadable):
                raise RuntimeError("ssh refused")
            if cmd.rstrip().endswith("event.conf"):
                return _Result(live_toml)
            return _Result(credlists.get(cmd.rsplit("/", 1)[-1], ""))
        return _Result("")
    return run


def _drift(live_toml, credlists=None, unreadable=(), seeded=False):
    calls = []
    with mock.patch.object(engine_event_ops, "_run_engine_cmd",
                           _fake(calls, live_toml, credlists, unreadable)), \
            mock.patch.object(engine_cmd_ops, "_run_engine_cmd",
                              _fake(calls, live_toml, credlists, unreadable)):
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            (comp / "box_services.json").write_text(json.dumps(SERVICES))
            if seeded:
                from estate import state as estate_state
                document = estate_state.EstateState.load(comp)
                document.absorb({"run_id": "run-abc12345", "seeded": True})
                document.save()
            out = engine_event_ops.ensure_event_conf_current(
                comp, TEAMS, BOXES, CTX, "c1", admin_password="adminpw", box_creds=CREDS)
            stored = None
            if (comp / "estate-state.json").exists():
                from estate import state as estate_state
                stored = estate_state.load_flat(comp)
    return out, calls, stored


def _steps(calls):
    return [step for step, _cmd, _input in calls]


def _pushed(calls, step):
    return [payload for s, _cmd, payload in calls if s == step][0]


class DriftGuard(unittest.TestCase):
    def test_identical_conf_and_credlists_touch_nothing(self):
        out, calls, _ = _drift(_desired())
        self.assertIs(out, True)
        self.assertEqual(_steps(calls), ["read event.conf", "read win01.credlist",
                                         "read linux.credlist"])

    def test_reformatted_but_equal_is_not_drift(self):
        same_but_differently_spaced = _desired().replace("Port = 445", "Port  =  445")
        self.assertNotEqual(same_but_differently_spaced, _desired())
        out, calls, _ = _drift(same_but_differently_spaced)
        self.assertIs(out, True)
        self.assertEqual(len(calls), 3)

    def test_pin_drift_repushes_and_restarts(self):
        stale = json.loads(json.dumps(  # old pin set: win01 scored on IIS, not SMB
            {"RequiredSettings": {"EventName": "c1", "EventType": "rvb",
                                  "BindAddress": "0.0.0.0"},
             "MiscSettings": {"StartPaused": True, "Delay": 60, "Jitter": 10, "Points": 5},
             "admin": [{"name": "admin", "pw": "adminpw"}],
             "team": [{"name": "team1", "pw": "pw1!"}],
             "box": [{"name": "win01", "ip": "192.168._.3",
                      "Web": [{"Display": "iis", "Port": 80, "Scheme": "http",
                               "Url": [{"Path": "/", "Status": 200}]}]}]}))
        out, calls, _ = _drift(toml.dumps(stale))
        self.assertIs(out, False)
        steps = _steps(calls)
        self.assertIn("push event.conf", steps)
        self.assertIn("restart quotient server", steps)
        self.assertNotIn("push quotient .env", steps)   # never rewrite db secrets on drift
        pushed = base64.b64decode(_pushed(calls, "push event.conf")).decode()
        conf = toml.loads(pushed)
        self.assertIn("Tcp", conf["box"][0])            # SMB pin present
        self.assertNotIn("Web", conf["box"][0])         # phantom IIS gone
        # F-055: the payload travels on stdin, never in the (world-readable) ssh command line
        blob = _pushed(calls, "push event.conf").decode()
        self.assertFalse(any(pushed in cmd or blob in cmd for _s, cmd, _i in calls))

    def test_a_changed_credlist_is_drift_and_is_repushed(self):
        out, calls, _ = _drift(_desired(), credlists={
            "win01.credlist": "analyst,pw\n", "linux.credlist": "analyst,oldpw\n"})
        self.assertIs(out, False)
        steps = _steps(calls)
        self.assertNotIn("push event.conf", steps)       # the pins already match
        self.assertIn("push linux.credlist", steps)
        self.assertIn("restart quotient server", steps)
        pushed = _pushed(calls, "push linux.credlist")
        self.assertEqual(base64.b64decode(pushed), b"analyst,pw\n")
        self.assertFalse(any("analyst,pw" in cmd or pushed.decode() in cmd
                             for _s, cmd, _i in calls))

    def test_a_drift_rewrite_invalidates_the_seeded_flag(self):
        stale = _desired().replace("Port = 445", "Port = 446")
        out, _calls, stored = _drift(stale, seeded=True)
        self.assertIs(out, False)
        self.assertNotIn("seeded", stored)

    def test_unreadable_engine_event_conf_refuses(self):
        with self.assertRaises(SystemExit):
            _drift("", unreadable=("event.conf",))

    def test_unreadable_credlists_refuse(self):
        with self.assertRaises(SystemExit):
            _drift(_desired(), unreadable=("win01.credlist",))

    def test_unreadable_box_services_refuses(self):
        calls = []
        with mock.patch.object(engine_event_ops, "_run_engine_cmd", _fake(calls, "")), \
                mock.patch.object(engine_cmd_ops, "_run_engine_cmd", _fake(calls, "")):
            with tempfile.TemporaryDirectory() as td:
                with self.assertRaises(SystemExit):
                    engine_event_ops.ensure_event_conf_current(
                        Path(td), TEAMS, BOXES, CTX, "c1", admin_password="adminpw",
                        box_creds=CREDS)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
