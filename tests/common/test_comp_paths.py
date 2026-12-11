"""Comp-dir resolution: the comps farm is symlinks into a data dir, but scaffolding must never
be written through a link, and a relative root must not depend on the caller's cwd."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from common import comp_paths
from estate import config


class CompRootTest(unittest.TestCase):
    def test_relative_root_is_made_absolute(self):
        directory = Path(tempfile.mkdtemp())
        previous = config.active().activate({"knobs.competitions_root": str(directory)})
        try:
            self.assertTrue(comp_paths.comps_root().is_absolute())
            self.assertEqual(comp_paths.comps_root(), directory.resolve())
        finally:
            config.active().deactivate(previous)


class ScaffoldingTest(unittest.TestCase):
    def test_writing_new_competition_through_a_symlink_is_refused(self):
        from deploy_lib.cli import write_new_competition
        root = Path(tempfile.mkdtemp())
        target = root / "target"
        target.mkdir()
        link = root / "comp"
        link.symlink_to(target)
        with self.assertRaises(SystemExit) as raised:
            write_new_competition(link, "comp", "scenario", 3)
        self.assertIn("symlink", str(raised.exception))
        self.assertFalse((target / "Compfile").exists())


if __name__ == "__main__":
    unittest.main()
