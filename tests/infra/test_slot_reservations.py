"""The slot ledger: a claim whose holder is gone must not block the next deploy."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from infra import reservations  # noqa: E402


def dead_pid():
    pid = os.fork()
    if pid == 0:                                    # the child exits at once: its pid is gone
        os._exit(0)
    os.waitpid(pid, 0)
    return pid


class StaleHolders(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "slot-reservations.json"
        patch = mock.patch.dict(os.environ, {"TEZ_SLOT_LEDGER": str(self.ledger)})
        patch.start()
        self.addCleanup(patch.stop)
        self.workspace = Path(self.tmp.name) / "runs" / "run-a" / "comp"
        self.other = Path(self.tmp.name) / "runs" / "run-b" / "comp"

    def write_entry(self, pid, owner=None):
        self.ledger.write_text(json.dumps({"2050": {"owner": str(owner or self.other),
                                                    "run_id": "run-dead0001",
                                                    "pid": pid,
                                                    "expires": 9e9}}))

    def test_a_dead_holder_does_not_block(self):
        self.write_entry(dead_pid())
        self.assertEqual(reservations.claim(self.workspace, [2050]), [])

    def test_a_live_holder_still_blocks_and_is_named(self):
        self.write_entry(os.getpid())
        conflicts = reservations.claim(self.workspace, [2050])
        self.assertEqual([r for r, _ in conflicts], ["2050"])
        self.assertEqual(conflicts[0][1]["pid"], os.getpid())

    def test_an_entry_without_a_pid_is_treated_as_live(self):
        self.ledger.write_text(json.dumps({"2050": {"owner": str(self.other),
                                                    "run_id": "run-old00001",
                                                    "expires": 9e9}}))
        self.assertEqual([r for r, _ in reservations.claim(self.workspace, [2050])], ["2050"])

    def test_a_claim_records_the_claiming_pid_and_release_drops_it(self):
        reservations.claim(self.workspace, [2050], run_id="run-abcdef01")
        entry = json.loads(self.ledger.read_text())["2050"]
        self.assertEqual(entry["pid"], os.getpid())
        self.assertEqual(entry["run_id"], "run-abcdef01")
        reservations.release(self.workspace)
        self.assertNotIn("2050", json.loads(self.ledger.read_text()))
