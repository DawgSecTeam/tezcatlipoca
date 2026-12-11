"""F-079 — placement bookkeeping must use the estate state's one serialized writer.

write_placement used to load the document outside the lock and save it (a lost-update window
against every other document writer), and read_placement wrote a v1 migration back during a
read. Writes now go through estate.state.update(); the v1 upgrade is in-memory only.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from estate import state as estate_state  # noqa: E402
from multinode import placement_record  # noqa: E402


class WriteUsesTheSerializedUpdater(unittest.TestCase):

    def test_write_placement_goes_through_state_update(self):
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            with mock.patch.object(estate_state, "update",
                                   wraps=estate_state.update) as updater:
                placement_record.write_placement(
                    comp, {"version": 2, "engine_vmid": 2200})
            updater.assert_called_once()
            self.assertEqual(estate_state.EstateState.load(comp).data["placement"],
                             {"version": 2, "engine_vmid": 2200})

    def test_a_round_trip_survives_the_update_path(self):
        placement = {"version": 2, "engine_vmid": 2200,
                     "nodes": {"n1": {"name": "n1", "node": "N1", "endpoint": "https://n1:8006",
                                      "datastore": "ds", "token_env": "TOK",
                                      "engine_base_vmid": 900}},
                     "slots": {"n1": 0}, "team_nodes": {}, "team_slots": {},
                     "team_identifiers": {}, "satellites": [], "jump_mgmt_ips": {},
                     "probe_summary": {}, "engine_node": "n1"}
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            placement_record.write_placement(comp, placement)
            self.assertEqual(placement_record.read_placement(comp), placement)

    def test_another_writers_commit_survives_a_placement_write(self):
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            placement_record.write_placement(comp, {"version": 2, "engine_vmid": 2200})
            estate_state.update(comp, lambda doc: doc.absorb(
                {"run_id": "run-abc12345", "last_phase": 3}))
            placement_record.write_placement(comp, {"version": 2, "engine_vmid": 2300})
            flat = estate_state.load_flat(comp)
            self.assertEqual(flat["run_id"], "run-abc12345")
            self.assertEqual(flat["last_phase"], 3)
            self.assertEqual(estate_state.EstateState.load(comp).data["placement"]["engine_vmid"],
                             2300)


class ReadIsNotAWrite(unittest.TestCase):
    def test_a_v1_read_leaves_the_document_byte_identical(self):
        placement = {"version": 1, "comp": "c", "engine_vmid": 2000, "engine_node": "n1",
                     "nodes": {"n1": {"name": "n1", "node": "N1",
                                      "endpoint": "https://n1:8006", "datastore": "ds",
                                      "token_env": "TOK", "engine_base_vmid": 900}},
                     "slots": {"n1": 0}, "team_nodes": {"team1": "n1"},
                     "team_slots": {"team1": 0},
                     "team_identifiers": {"team1": "101"},
                     "satellites": [], "jump_mgmt_ips": {}, "probe_summary": {}}
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            (comp / "Compfile").write_text("name c\n")
            placement_record.write_placement(comp, placement)
            path = estate_state.state_path(comp)
            before = path.read_text()
            upgraded = placement_record.read_placement(comp)
            self.assertEqual(path.read_text(), before)
            self.assertEqual(estate_state.EstateState.load(comp).data["placement"],
                             json.loads(json.dumps(placement)))
        self.assertEqual(upgraded["version"], placement_record.PLACEMENT_VERSION)


if __name__ == "__main__":
    unittest.main()
