"""F-055: engine secret payloads ride stdin, never the ssh argv.

`ssh host <cmd>` leaves <cmd> in /proc/<pid>/cmdline, readable by any same-uid process on the
ops host (parallel agent sessions are documented normal), so base64ing event.conf / credlists /
Quotient .env into the command string is disclosure, not protection.
"""

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from engine import engine_bootstrap_ops, engine_cmd_ops, engine_event_ops  # noqa: E402

CTX = {"ssh_key_path": "/tmp/key", "vm_username": "ubuntu",
       "scoring_engine_ip": "192.0.2.10"}
ENV_CONTENT = ("POSTGRES_PASSWORD=pg-secret\nPOSTGRES_USER=engineuser\n"
               "POSTGRES_HOST=db\nPOSTGRES_DB=engine\nREDIS_PASSWORD=redis-secret\n")


def _capture_call(fn, *args, **kwargs):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with mock.patch.object(engine_cmd_ops.subprocess, "run", fake_run):
        fn(*args, **kwargs)
    return calls


class PushEngineSecret(unittest.TestCase):
    def test_payload_is_stdin_and_not_in_the_command(self):
        calls = _capture_call(engine_cmd_ops.push_engine_secret, CTX,
                              "/opt/quotient/.env", ENV_CONTENT, step="write .env")
        self.assertEqual(len(calls), 1)
        argv, kw = calls[0]
        self.assertNotIn("pg-secret", " ".join(str(part) for part in argv))
        self.assertNotIn(base64.b64encode(ENV_CONTENT.encode()).decode(), argv[-1])
        self.assertEqual(kw["input"], base64.b64encode(ENV_CONTENT.encode()))
        # The remote side still decodes on stdin and publishes 0600.
        self.assertIn("base64 -d | sudo tee /opt/quotient/.env", argv[-1])
        self.assertIn("sudo chmod 600 /opt/quotient/.env", argv[-1])
        self.assertIn("sudo mkdir -p $(dirname /opt/quotient/.env)", argv[-1])

    def test_an_empty_payload_still_writes_the_file(self):
        calls = _capture_call(engine_cmd_ops.push_engine_secret, CTX,
                              "/opt/quotient/config/credlists/x.credlist", "",
                              step="push credlist")
        self.assertEqual(calls[0][1]["input"], b"")


class PushQuotientEnv(unittest.TestCase):
    def test_the_env_push_goes_through_the_stdin_helper(self):
        seen = []

        def fake_push(ctx, path, content, *, step, timeout=30):
            seen.append((ctx, path, content, step, timeout))

        with mock.patch.object(engine_bootstrap_ops, "push_engine_secret", fake_push):
            engine_bootstrap_ops.push_quotient_env(CTX, "pg-secret", "redis-secret")
        self.assertEqual(len(seen), 1)
        _ctx, path, content, step, timeout = seen[0]
        self.assertEqual(path, "/opt/quotient/.env")
        self.assertIn("POSTGRES_PASSWORD=pg-secret", content)
        self.assertIn("REDIS_PASSWORD=redis-secret", content)
        self.assertEqual(step, "write Quotient .env")
        self.assertEqual(timeout, 10)


class EventConfStdin(unittest.TestCase):
    def test_the_event_conf_write_is_stdin(self):
        toml_text = '[[admin]]\nname = "admin"\npw = "ADMIN-ARGV"\n'
        calls = _capture_call(engine_event_ops._write_event_conf, CTX, toml_text)
        argv, kw = calls[0]
        self.assertNotIn("ADMIN-ARGV", " ".join(str(part) for part in argv))
        self.assertEqual(kw["input"], base64.b64encode(toml_text.encode()))
        self.assertIn("sudo tee /opt/quotient/config/event.conf", argv[-1])

    def test_every_push_in_push_event_conf_keeps_secrets_off_argv(self):
        secrets = {"admin": "ADMIN-ARGV", "team": "TEAM-ARGV", "pg": "PG-ARGV",
                   "redis": "REDIS-ARGV", "cred": "CRED-ARGV", "extra": "EXTRA-ARGV"}
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp)
            (comp / "box_services.json").write_text(json.dumps({}))
            calls = _capture_call(
                engine_event_ops.push_event_conf, comp,
                {"team1": {"identifier": "101", "password": secrets["team"]}},
                [], CTX, "Demo", secrets["admin"], secrets["pg"], secrets["redis"],
                {"linux-admin": secrets["cred"]},
                extra_credlists={"windows": {"administrator": secrets["extra"]}})
        joined = " ".join(" ".join(str(part) for part in argv) for argv, _kw in calls)
        for value in secrets.values():
            self.assertNotIn(value, joined)
        payloads = b"".join(base64.b64decode(kw["input"]) for _argv, kw in calls
                            if kw.get("input") is not None)
        for value in secrets.values():
            self.assertIn(value.encode(), payloads)


if __name__ == "__main__":
    unittest.main()
