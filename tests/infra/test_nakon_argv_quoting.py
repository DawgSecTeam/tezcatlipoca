"""run_nakon embeds the remote config path in one ssh argv word: it must stay one shell word.

The config file is named after a machine/team (`<team>-<box>.json`); a competition-authored
name carrying `;` or spaces must not become remote nakon command text.
"""

import json
import shlex
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from nakonops import nakon_run_ops  # noqa: E402


class _Lines:
    def __init__(self, lines):
        self._lines = iter(lines)

    def __iter__(self):
        return self._lines


class _FakePopen:
    def __init__(self, line):
        self.stdout = _Lines([line + "\n"])
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode


def _deploy_argv(config_path):
    launches = []
    machines = {"machines": [
        {"name": "web01-1", "ip": "192.168.1.2", "error": None, "exit_status": 0,
         "steps": [{"index": "000", "name": "nginx", "rc": 0}], "failures": []}]}

    def fake_run(argv, **kw):
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    def fake_popen(argv, **kw):
        launches.append(argv)
        return _FakePopen(json.dumps(machines))

    with patch.object(nakon_run_ops.subprocess, "run", side_effect=fake_run), \
            patch.object(nakon_run_ops.subprocess, "Popen", side_effect=fake_popen), \
            patch.object(nakon_run_ops.time, "sleep"):
        nakon_run_ops.run_nakon(
            key="/k", scoring_user="ubuntu", scoring_ip="10.0.0.248",
            bundle=Path("/tmp/b.tar.gz"), config_path=config_path, run_tag="t")
    return launches[-1]


class NakonRemoteConfigQuotingTests(unittest.TestCase):
    @staticmethod
    def _remote_config(argv):
        parts = shlex.split(argv[-1])
        return parts[parts.index("--config") + 1]

    def test_a_hostile_config_name_stays_one_remote_argument(self):
        argv = _deploy_argv(Path("/tmp/web01; id.json"))
        self.assertEqual(self._remote_config(argv), "/opt/nakon/t/web01; id.json")

    def test_a_plain_config_name_is_unaffected(self):
        self.assertEqual(self._remote_config(_deploy_argv(Path("/tmp/c.json"))),
                         "/opt/nakon/t/c.json")


if __name__ == "__main__":
    unittest.main()
