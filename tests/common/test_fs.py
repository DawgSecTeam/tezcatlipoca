"""common/fs.py: the one atomic writer every state/secret file goes through."""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from common import fs  # noqa: E402


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


class AtomicWrite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_a_stale_world_readable_tmp_cannot_loosen_the_published_mode(self):
        # A crash leftover/planted tmp keeps its own mode through os.replace; the target must
        # still come out 0600 or the state document (every run secret) is world-readable.
        path = self.root / "estate-state.json"
        stale = self.root / "estate-state.json.tmp"
        stale.write_text("stale")
        os.chmod(stale, 0o644)
        fs.write_text_atomic(path, '{"k": 1}', mode=0o600)
        self.assertEqual(path.read_text(), '{"k": 1}')
        self.assertEqual(_mode(path), 0o600)

    def test_the_file_is_fsynced_before_the_rename_and_the_directory_after(self):
        path = self.root / "secret"
        seen = []
        real_fsync = os.fsync

        def record(fd):
            seen.append(("file" if stat.S_ISREG(os.fstat(fd).st_mode) else "dir", fd))
            return real_fsync(fd)

        with mock.patch.object(fs.os, "fsync", side_effect=record), \
                mock.patch.object(fs.os, "replace", wraps=os.replace) as replace:
            fs.write_text_atomic(path, "x")
        self.assertEqual([kind for kind, _ in seen], ["file", "dir"])
        self.assertEqual(replace.call_count, 1)

    def test_an_unfsyncable_directory_does_not_lose_the_write(self):
        path = self.root / "secret"
        real_open = os.open

        def open_dir_fails(target, flags, *args, **kwargs):
            if str(target) == str(self.root):
                raise OSError("directory fd unavailable")
            return real_open(target, flags, *args, **kwargs)

        with mock.patch.object(fs.os, "open", side_effect=open_dir_fails):
            fs.write_text_atomic(path, "durable")
        self.assertEqual(path.read_text(), "durable")

    def test_a_custom_mode_is_applied(self):
        path = self.root / "report"
        fs.write_text_atomic(path, "r", mode=0o640)
        self.assertEqual(_mode(path), 0o640)

    def test_a_failed_replace_leaves_the_target_intact(self):
        path = self.root / "state"
        fs.write_text_atomic(path, "old")
        with mock.patch.object(fs.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                fs.write_text_atomic(path, "new")
        self.assertEqual(path.read_text(), "old")


if __name__ == "__main__":
    unittest.main()
