"""Archive copies are swapped atomically and the folder key cannot escape the test dir."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from artifacts_lib import archive, cli_common
from artifacts_lib.paths import test_dir as artifacts_test_dir


def _folder(root, key, payload="v1"):
    comp = Path(root) / "comp"
    folder = artifacts_test_dir(comp, key)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "REPORT.md").write_text(payload)
    return comp, folder


class ArchiveAtomicityTest(unittest.TestCase):
    def test_archive_copies_and_verifies(self):
        with tempfile.TemporaryDirectory() as root:
            comp, _ = _folder(root, "run-1")
            dest = archive.archive_test(comp, "run-1", dest_root=Path(root) / "archive")
            self.assertEqual((dest / "REPORT.md").read_text(), "v1")

    def test_interrupted_rearchive_leaves_the_previous_copy_intact(self):
        with tempfile.TemporaryDirectory() as root:
            comp, folder = _folder(root, "run-1")
            dest_root = Path(root) / "archive"
            archive.archive_test(comp, "run-1", dest_root=dest_root)
            (folder / "REPORT.md").write_text("v2")
            with mock.patch.object(archive.shutil, "copytree",
                                   side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    archive.archive_test(comp, "run-1", dest_root=dest_root)
            dest = dest_root / comp.name / "run-1"
            self.assertEqual((dest / "REPORT.md").read_text(), "v1")
            self.assertFalse((dest_root / comp.name / "run-1.staging").exists())


class TestKeyTest(unittest.TestCase):
    def test_hostile_keys_are_refused(self):
        for key in ("..", ".", "../escape", "a/b", "/etc", "", "run/../x"):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                with tempfile.TemporaryDirectory() as root:
                    archive.archive_test(Path(root) / "comp", key,
                                         dest_root=Path(root) / "archive")

    def test_resolve_test_refuses_the_same_keys(self):
        with tempfile.TemporaryDirectory() as root:
            comp = Path(root) / "comp"
            for key in ("..", "../x", "/etc"):
                with self.subTest(key=key):
                    path, why = cli_common.resolve_test(comp, key)
                    self.assertIsNone(path)
                    self.assertIn("invalid", why)

    def test_normal_key_is_accepted(self):
        self.assertTrue(archive.valid_test_key("run-1a2b3c4d"))
        self.assertTrue(archive.valid_test_key("2026-12-11T10-00-00Z"))


if __name__ == "__main__":
    unittest.main()
