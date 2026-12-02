"""The manual-run tool installs the four things a hand-cut worktree lacks.

Each miss aborted a run on 2026-11-23: no key (fire test read a dead box), no
vendor/nakon (`FileNotFoundError` at red staging), a KEY_PATH from another worktree.
"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import importlib.util

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("scrim_run", REPO / "tools" / "scrim-run.py")
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)


def _engine(tmp):
    checkout = Path(tmp) / "engine"
    (checkout / "vendor").mkdir(parents=True)
    (checkout / "run-agent-scrim.py").write_text("")
    (checkout / ".git").mkdir()
    env = Path(tmp) / "engine.env"
    env.write_text("TEZ_SSH_PRIVATE_KEY_PATH=proxmox\n")
    (Path(tmp) / "id").write_text("KEY")
    (checkout / "proxmox").write_text("KEY")
    (Path(tmp) / "nakon" / "nakon").mkdir(parents=True)
    return checkout, env


class Resolve(unittest.TestCase):

    def test_resolves_the_four_prerequisites(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            checkout, env = _engine(tmp)
            with mock.patch.dict("os.environ", {"TEZ_NAKON_PATH": str(Path(tmp) / "nakon")}):
                plan = tool.resolve(["--engine-repo", str(checkout), "--env-file", str(env),
                                     "--data-dir", tmp, "--teams", "2"])
            self.assertEqual(plan["key"], (checkout / "proxmox").resolve())
            self.assertEqual(plan["nakon"], Path(tmp) / "nakon")
            self.assertEqual(plan["args"], ["--teams", "2"])
            self.assertEqual(plan["worktree"].parent.parent, Path(tmp) / "runs")

    def test_a_missing_env_file_is_named(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            checkout, env = _engine(tmp)
            with mock.patch.dict("os.environ", {}, clear=False):
                with self.assertRaises(SystemExit) as raised:
                    tool.resolve(["--engine-repo", str(checkout), "--env-file",
                                  str(Path(tmp) / "nope")])
            self.assertIn("engine env file", str(raised.exception))

    def test_a_missing_key_is_named_not_worked_around(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            checkout, env = _engine(tmp)
            (checkout / "proxmox").unlink()
            with self.assertRaises(SystemExit) as raised:
                tool.resolve(["--engine-repo", str(checkout), "--env-file", str(env)])
            self.assertIn("SSH key", str(raised.exception))


class Prepare(unittest.TestCase):

    def test_installs_env_key_and_nakon_link(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            checkout, env = _engine(tmp)
            plan = {"ref": "HEAD", "checkout": checkout, "env_file": env,
                    "key": Path(tmp) / "id", "nakon": Path(tmp) / "nakon",
                    "worktree": Path(tmp) / "wt" / "engine", "args": []}

            def fake_run(argv, **kw):
                if "rev-parse" in argv:
                    return SimpleNamespace(returncode=0, stdout="abc123\n", stderr="")
                if "worktree" in argv:
                    Path(plan["worktree"]).mkdir(parents=True, exist_ok=True)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch.object(tool.subprocess, "run", fake_run):
                wt = tool.prepare(plan)
            self.assertTrue((wt / ".env").exists())
            self.assertTrue((wt / "proxmox").exists())
            self.assertEqual((wt / "proxmox").stat().st_mode & 0o777, 0o600)
            self.assertTrue((wt / "vendor" / "nakon").is_symlink())


if __name__ == "__main__":
    unittest.main()
