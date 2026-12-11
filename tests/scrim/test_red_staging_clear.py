"""Collected red staging (/tmp/ba) is removed on the scrim teardown path (F-058)."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from scrim import red_link


class ClearRedStagingTest(unittest.TestCase):
    def test_it_removes_the_staging_dir_over_red_ssh(self):
        args = SimpleNamespace(competition="c", comp_dir=None, red_ip="10.200.0.10")
        with mock.patch.object(red_link, "_red_ssh_ctx",
                               return_value=("root@10.200.0.10", ["-i", "k"], None)), \
                mock.patch.object(red_link.procs, "run_tree") as run:
            red_link.clear_red_staging(args)
        command = run.call_args.args[0]
        self.assertIn("sudo -n rm -rf /tmp/ba", command[-1])
        self.assertIn("root@10.200.0.10", command)

    def test_an_unresolvable_red_target_is_a_logged_no_op(self):
        args = SimpleNamespace(competition="c", comp_dir=None, red_ip=None)
        with mock.patch.object(red_link, "_red_ssh_ctx",
                               side_effect=RuntimeError("no red recorded")), \
                mock.patch.object(red_link, "log") as log, \
                mock.patch.object(red_link.procs, "run_tree") as run:
            red_link.clear_red_staging(args)
        run.assert_not_called()
        self.assertTrue(log.called)


if __name__ == "__main__":
    unittest.main()
