"""The blue cycle runs in a bubblewrap sandbox: its own workdir, nothing else of the estate.

run-c5625d98-run11: team 1's agent, while its jumppath was failing, read other runs'
`proxmox` keys off the operator's data dir and authenticated to the engine with one.
"""

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scrim import blue_agent


def _tree(tmp_path):
    """A dashboard-shaped data root with a workdir and a second run's key."""
    data = Path(tmp_path) / "data"
    wd = (data / "runs" / "run-a" / "comp" / ".automated-tests" / "k" / "blue-team1")
    wd.mkdir(parents=True)
    other = data / "runs" / "run-b" / "engine"
    other.mkdir(parents=True)
    (other / "proxmox").write_text("KEY")
    return data, wd


class SandboxArgv(unittest.TestCase):

    def test_the_data_root_is_masked_and_the_workdir_bound_back(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            data, wd = _tree(tmp)
            argv = blue_agent.sandbox_argv(wd, wd)
            self.assertIn(str(data), argv)
            self.assertIn("--tmpfs", argv)
            self.assertEqual(argv[argv.index(str(data)) - 1], "--tmpfs")
            # the workdir is re-bound over the mask, rw, after it
            i = argv.index(str(wd))
            self.assertEqual(argv[i - 1], "--bind")
            self.assertGreater(argv.index(str(wd)), argv.index(str(data)))
            self.assertIn("--die-with-parent", argv)

    def test_ssh_can_read_its_config_inside(self):
        """bwrap's user namespace shows a host root-owned file as nobody; ssh refuses that
        config, so the sandbox binds an /etc/ssh overlay owned by the invoking user."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            data, wd = _tree(tmp)
            argv = blue_agent.sandbox_argv(wd, wd)
            i = argv.index("/etc/ssh")
            self.assertEqual(argv[i - 2], "--ro-bind")
            overlay = Path(argv[i - 1])
            self.assertTrue((overlay / "ssh_config").is_file())
            self.assertTrue((overlay / "ssh_config.d").is_dir())
            # our uid must map to root inside, or the overlay reads as nobody again
            self.assertEqual(argv[argv.index("0") - 1], "--uid")

    def test_entire_home_is_masked_and_opencode_bin_exposed_ro(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            data, wd = _tree(tmp)
            fake_bin = Path.home() / ".opencode" / "bin" / "opencode"
            with mock.patch.object(blue_agent.shutil, "which",
                                   side_effect=lambda name: "/usr/bin/bwrap" if name == "bwrap" else str(fake_bin)):
                argv = blue_agent.sandbox_argv(wd, wd)
            home = str(Path.home().resolve())
            self.assertIn(home, argv)
            self.assertEqual(argv[argv.index(home) - 1], "--tmpfs")
            bin_dir = str(fake_bin.resolve().parent)
            i = argv.index(bin_dir)
            self.assertEqual(argv[i - 1], "--ro-bind")
            self.assertGreater(argv.index(str(wd)), argv.index(home))

    def test_bwrap_live_hides_home_and_allows_workdir_jar_and_key(self):
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("bwrap"):
            self.skipTest("bwrap not installed")
        with tempfile.TemporaryDirectory() as tmp:
            data, wd = _tree(tmp)
            (wd / ".scrim-key").write_text("KEY")
            (wd / ".quotient.jar").write_text("COOKIE")
            argv = blue_agent.sandbox_argv(wd, wd) + [
                "bash", "-c",
                f"test ! -e {Path.home() / '.ssh'} && "
                f"test ! -e {Path.home() / 'dev'} && "
                f"test -r {wd / '.scrim-key'} && "
                f"echo ok >> {wd / '.quotient.jar'}"
            ]
            r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, f"stdout={r.stdout} stderr={r.stderr}")
            self.assertIn("ok", (wd / ".quotient.jar").read_text())

    def test_the_switch_off_is_explicit(self):
        with mock.patch.dict(os.environ, {"TEZ_BLUE_SANDBOX": "0"}):
            self.assertEqual(blue_agent.sandbox_argv("/tmp/x", "/tmp/x"), [])

    def test_a_missing_bwrap_refuses_rather_than_running_unsandboxed(self):
        with mock.patch.dict(os.environ, {"TEZ_BLUE_SANDBOX": "1"}), \
                mock.patch.object(blue_agent.shutil, "which", return_value=None):
            with self.assertRaises(RuntimeError):
                blue_agent.sandbox_argv("/tmp/x", "/tmp/x")


class StagedKey(unittest.TestCase):

    def test_scrim_env_points_at_a_key_inside_the_workdir(self):
        """The agent must never need a key from outside its sandbox."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            wd = tmp / "blue-team1"
            wd.mkdir()
            operator_key = tmp / "operator-key"
            operator_key.write_text("KEY")
            copy = blue_agent._stage_agent_key(wd, {"KEY_PATH": str(operator_key)})
            self.assertEqual(copy, wd / ".scrim-key")
            self.assertEqual(copy.read_text(), "KEY")
            self.assertEqual(copy.stat().st_mode & 0o777, 0o600)

    def test_a_resumed_workdir_does_not_copy_onto_itself(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            wd = Path(tmp) / "blue-team1"
            wd.mkdir()
            (wd / ".scrim-key").write_text("KEY")
            copy = blue_agent._stage_agent_key(wd, {"KEY_PATH": str(wd / ".scrim-key")})
            self.assertEqual(copy.read_text(), "KEY")


if __name__ == "__main__":
    unittest.main()
