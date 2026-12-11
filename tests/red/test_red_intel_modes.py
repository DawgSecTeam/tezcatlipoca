"""F-041: staged red intel (team/box/engine passwords) must be root-only 0600.

`sudo -n tee` creates its target 0644 whatever the umask, so every staged intel file needs an
explicit chmod in the same remote command — a non-root context on red01 (Mythic container,
docker breakout, future service) could otherwise read the keys to the whole range.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from red import tlaloc_ops as to  # noqa: E402

INTEL_FILES = ("teams.json", "boxes.json", "users.json", "box_services.json",
               "box_vulns.json", "nakon-config.json", ".deploy_state.json",
               "credentials.txt", "Compfile")


def _ok(stdout=b""):
    return SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")


def _comp(tmp):
    comp = Path(tmp) / "comp"
    comp.mkdir()
    (comp / "Compfile").write_text("name demo\nscenario x\nred_yaml extra.yaml\n")
    (comp / "extra.yaml").write_text("assume_breach: full\n")
    for name in INTEL_FILES:
        if name != "Compfile":
            (comp / name).write_text("secret\n")
    return comp


def _staged_commands(comp):
    seen = []

    def runner(argv, **kw):
        seen.append(argv[-1])
        return _ok()

    with mock.patch.object(to.subprocess, "run", return_value=_ok(b"tar-bytes")):
        out = to.stage_red01("/k", "10.0.0.241", comp, runner=runner)
    assert out["ok"]
    return seen


class StageIntelModes(unittest.TestCase):
    def test_every_staged_intel_file_gets_an_explicit_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen = _staged_commands(_comp(tmp))
        intel_tees = [cmd for cmd in seen if f"tee {to.INTEL_DIR}/" in cmd]
        self.assertTrue(intel_tees, "nothing from the intel dir was staged")
        for cmd in intel_tees:
            self.assertIn("chmod 600", cmd, f"staged world-readable: {cmd}")
        for name in INTEL_FILES + ("extra.yaml",):
            path = f"{to.INTEL_DIR}/{name}"
            self.assertTrue(any(f"tee {path}" in cmd and f"chmod 600 {path}" in cmd
                                for cmd in intel_tees), f"{name} not staged 0600")

    def test_the_payload_tar_stream_is_untouched(self):
        # The binary tar already goes on stdin; only the intel tee chain grows a chmod.
        with tempfile.TemporaryDirectory() as tmp:
            seen = _staged_commands(_comp(tmp))
        self.assertTrue(any("/tmp/tlaloc-stage.tgz" in cmd for cmd in seen))


if __name__ == "__main__":
    unittest.main()
