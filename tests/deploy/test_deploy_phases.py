"""deploy() phase-boundary defects, offline: golden hash, resume guard, coverage persistence."""

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from deploy_lib import estate_inputs as dl_estate_inputs
from infra import gates as dl_gates  # noqa: E402

ENGINE = 1000
MANAGED_BOXES = [{"name": "dc01", "template": "base-windows-server"},
                 {"name": "web01", "template": "base-ubuntu24.04-fix"}]
UNMANAGED = {"name": "fw01", "template": "pfsense-fix", "unmanaged": True}
BASE_IDS = {"base-windows-server": 9000, "base-ubuntu24.04-fix": 9001, "pfsense-fix": 9300}


def _bundle(tmp):
    # Empty manifest: golden_payload_hash returns None, yet the hash must still be produced.
    d = Path(tmp) / "bundle"
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps({"inventory": [], "plans": {}}))
    return d


class ResumeFromPhaseGuard(unittest.TestCase):
    def test_next_phase_after_last_completed_is_allowed(self):
        dl_gates.guard_resume_from_phase(4, 3, "estate-state.json")


    def test_far_beyond_last_completed_is_refused(self):
        with self.assertRaises(SystemExit) as ctx:
            dl_gates.guard_resume_from_phase(6, 3, "estate-state.json")
        msg = str(ctx.exception)
        self.assertIn("--from-phase 6", msg)
        self.assertIn("records phase 3", msg)
        self.assertIn("--from-phase 4", msg)
        self.assertIn("--force-from-phase", msg)

    def test_state_without_last_phase_is_treated_as_zero(self):
        # Missing last_phase reads as 0: refuse rather than assume anything completed.
        with self.assertRaises(SystemExit) as ctx:
            dl_gates.guard_resume_from_phase(2, None, "estate-state.json")
        self.assertIn("records phase 0", str(ctx.exception))




SECRET_WRITES = [
    ("teams.json", '{"team1": {"identifier": "120", "password": "hunter2"}}'),
    ("estate-state.json",
     '{"secrets": {"box_password": "hunter2", "teams": {}}, "identity": {}}'),
    ("credentials.txt", "team1 / hunter2\nbox-credlist-linux-admin  hunter2\n"),
]


class AtomicSecretWrites(unittest.TestCase):
    # Secret writes must get 0600 at CREATION (os.open), not by chmod after the umask
    # already exposed the file; the temp must not survive the rename.

    def test_mode_0600_at_creation_and_no_tmp_survives(self):
        for name, text in SECRET_WRITES:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / name
                seen = {}
                real_replace = os.replace

                def spy(src, dst):
                    # The swap instant is what a round-trip test cannot see: the temp must
                    # already hold the complete content at 0600.
                    seen["tmp_mode"] = stat.S_IMODE(Path(src).stat().st_mode)
                    seen["tmp_text"] = Path(src).read_text()
                    return real_replace(src, dst)

                with patch("os.replace", side_effect=spy):
                    dl_estate_inputs.write_text_atomic(path, text)

                self.assertEqual(seen["tmp_mode"], 0o600)
                self.assertEqual(seen["tmp_text"], text)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                # No .tmp left behind (the signature of an aborted/torn write).
                self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), [name])

if __name__ == "__main__":
    unittest.main()
