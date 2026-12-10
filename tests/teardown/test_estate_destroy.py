"""estate.destroy: teardown tier order, and a refusal that never aborts the tier."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from estate import destroy  # noqa: E402
from estate.state import EstateState  # noqa: E402
from infra import client, ownership  # noqa: E402
from infra.ownership import bridge_comment  # noqa: E402

COMP = "c1"
RUN = "run-abcdef01"
BASE = {"tezcatlipoca", f"comp-{COMP}", RUN}
GOLD = BASE | {"tezcatlipoca-golden"}
ENGINE_TEMPLATE = BASE | {"engine-template"}


class FakePVE:
    """`/network` reports the PENDING config; only the reload PUT applies it, like real PVE."""

    def __init__(self, nodes):
        self.nodes = nodes
        self.deleted = []
        self.bridges = []
        self.network = {"vmbr101"}
        self.pending_removed = set()
        self.reloads = 0
        self.comment = bridge_comment(COMP, RUN, "team")

    def _visible(self):
        # Bridges carry no tags: the comment is the ownership proof the teardown reads.
        return {"data": [{"iface": name, "comments": self.comment}
                         for name in sorted(self.network - self.pending_removed)]}

    def __call__(self, method, path, **kw):
        if method == "GET" and path.endswith("/qemu"):
            return {"data": [dict(v) for v in self.nodes.get(path.split("/nodes/")[1].split("/")[0], [])]}
        if method == "GET" and path.endswith("/config"):
            vmid = int(path.split("/")[-2])
            return {"data": next((v for vs in self.nodes.values() for v in vs if v["vmid"] == vmid), {})}
        if method == "GET" and path.endswith("/network"):
            return self._visible()
        if method == "PUT" and path.endswith("/network"):
            self.network -= self.pending_removed
            self.pending_removed.clear()
            self.reloads += 1
            return {"data": None}
        if method == "GET" and path.endswith("/storage"):
            return {"data": []}
        if method == "DELETE" and "/network/" in path:
            name = path.rsplit("/", 1)[1]
            self.bridges.append((path.split("/nodes/")[1].split("/")[0], name))
            self.pending_removed.add(name)
            return {"data": None}
        if method == "DELETE" and "/qemu/" in path:
            self.deleted.append((path.split("/nodes/")[1].split("/")[0], int(path.rsplit("/", 1)[1])))
            return {"data": None}
        return {"data": None}


def vm(vmid, name, tags, status="stopped"):
    return {"vmid": vmid, "name": name, "tags": ";".join(sorted(tags)), "status": status}


def full_state(comp_dir, tags_by_vmid=None):
    tags_by_vmid = tags_by_vmid or {}
    state = EstateState.load(comp_dir)
    state.data["identity"] = {"comp_name": COMP, "run_id": RUN}
    for kind, name, vmid, tags in (
            ("team_box", "team1-web01", 2001, BASE),
            ("jump", "jump-a", 2002, BASE),
            ("golden", "web01-golden", 1151, GOLD),
            ("engine_template", "engine-template", 1140, ENGINE_TEMPLATE),
            ("engine", "scoring-engine", 1000, BASE)):
        state.record(kind, "pve", name, vmid=vmid, tags=sorted(tags_by_vmid.get(vmid, tags)))
    state.record("bridge", "pve", "vmbr101")
    return state


def fake_for(state, tags_by_vmid=None):
    tags_by_vmid = tags_by_vmid or {}
    vms = []
    for row in state.resources():
        if row["vmid"] is not None:
            vms.append(vm(row["vmid"], row["name"], tags_by_vmid.get(row["vmid"], set(row["tags"]))))
    return FakePVE({"pve": vms})


class FakeAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.comp = Path(self.tmp.name) / "comp-a"
        self.comp.mkdir()

    def patch_api(self, state, tags_by_vmid=None, fake=None):
        self.fake = fake or fake_for(state, tags_by_vmid)
        patch.object(ownership, "wait_for_proxmox_task", lambda *a, **k: None).start()
        for module in (ownership, client):
            patch.object(module, "proxmox_api", self.fake).start()
        self.addCleanup(patch.stopall)
        return self.fake

    def kinds_of(self, entries):
        return [e["kind"] for e in entries]


class TierOrder(FakeAPI):
    def test_clones_die_before_goldens_and_the_engine_before_its_own_template(self):
        state = full_state(self.comp)
        fake = self.patch_api(state)
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertEqual(sorted(self.kinds_of(summary["destroyed"])),
                         ["bridge", "engine", "engine_template", "golden", "jump", "team_box"])
        self.assertEqual([vmid for _, vmid in fake.deleted], [2001, 2002, 1151, 1000, 1140])
        self.assertEqual(fake.bridges, [("pve", "vmbr101")])
        # PVE DELETE only stages the removal; without the reload PUT the bridge
        # stays on the node while the row leaves the document.
        self.assertEqual(fake.reloads, 1)
        # the deployed engine IS a linked clone of the engine template:
        # every clone must die before its own base.
        self.assertLess(fake.deleted.index(("pve", 1151)), fake.deleted.index(("pve", 1000)))
        self.assertLess(fake.deleted.index(("pve", 1000)), fake.deleted.index(("pve", 1140)))




class RefusalNeverAborts(FakeAPI):
    def test_refused_team_box_stays_in_state_and_the_rest_still_dies(self):
        state = full_state(self.comp, tags_by_vmid={2001: {"tezcatlipoca", f"comp-{COMP}"}})
        fake = self.patch_api(state, tags_by_vmid={2001: {"tezcatlipoca", f"comp-{COMP}"}})
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertEqual([vmid for _, vmid in fake.deleted], [2002, 1000, 1140],
                         "the jump must die despite a refused sibling")
        self.assertEqual([r["entry"]["vmid"] for r in summary["refused"]], [2001])
        self.assertIn("refusing to destroy", summary["refused"][0]["reason"])
        self.assertIn(RUN, summary["refused"][0]["reason"])
        self.assertEqual([e["vmid"] for e in state.resources(kind="team_box")], [2001])
        # Golden is SKIPPED, not attempted: its clone (2001) is still live,
        # deleting the base volume would abort the whole tier.
        self.assertEqual([e["vmid"] for e in summary["skipped"]], [1151])
        self.assertEqual([e["vmid"] for e in state.resources(kind="golden")], [1151])
        self.assertEqual(len(summary["destroyed"]), 4)


class Idempotent(FakeAPI):
    def test_already_absent_vms_are_forgotten_and_nothing_is_refused(self):
        state = full_state(self.comp)
        self.patch_api(state, fake=FakePVE({"pve": []}))
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertEqual(summary["refused"], [])
        self.assertEqual(len(summary["destroyed"]), 6)
        self.assertEqual(state.resources(), [])


class BridgeAttribution(FakeAPI):
    def test_a_foreign_bridge_comment_is_refused_not_deleted(self):
        state = full_state(self.comp)
        fake = self.patch_api(state)
        fake.comment = bridge_comment("other", "run-99999999", "team")
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertEqual(fake.bridges, [])
        self.assertTrue(any(e["entry"]["kind"] == "bridge" for e in summary["refused"]))
        self.assertEqual([r["kind"] for r in state.resources()], ["bridge"])

    def test_an_uncommented_bridge_is_refused(self):
        state = full_state(self.comp)
        fake = self.patch_api(state)
        fake.comment = "Quotient team 101 — isolated, no uplink"   # no ownership marker
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertEqual(fake.bridges, [])
        self.assertEqual([r["kind"] for r in state.resources()], ["bridge"])


class ForgetAndSave(FakeAPI):
    def test_destroyed_entries_leave_the_state_and_it_is_saved(self):
        state = full_state(self.comp)
        self.patch_api(state)
        state.save = Mock(wraps=state.save)
        destroy.destroy_estate(state, log=lambda *a: None)
        self.assertTrue(state.save.called)
        self.assertEqual(state.resources(), [])
        self.assertEqual(EstateState.load(self.comp).resources(), [])


class TeamsOnly(FakeAPI):
    def test_templates_survive_and_are_reported_skipped(self):
        state = full_state(self.comp)
        self.patch_api(state)
        summary = destroy.destroy_estate(state, full=False, log=lambda *a: None)
        self.assertEqual(sorted(self.kinds_of(summary["skipped"])), ["engine_template", "golden"])
        self.assertEqual(sorted((e["kind"], e["vmid"]) for e in summary["destroyed"]),
                         [("bridge", None), ("engine", 1000), ("jump", 2002), ("team_box", 2001)])
        self.assertEqual([e["kind"] for e in state.resources()], ["golden", "engine_template"])
        self.assertEqual(summary["refused"], [])


class RecordedTemplatesAreACompetitionCache(FakeAPI):
    """A later deploy of the same competition re-stamps its kept templates; the earlier run's
    record must not turn that adoption into a permanent failed teardown."""

    def test_a_template_a_later_run_owns_is_kept_and_its_record_dropped(self):
        other = {"tezcatlipoca", f"comp-{COMP}", "run-99999999", "tezcatlipoca-golden"}
        state = full_state(self.comp, tags_by_vmid={1151: other})
        fake = self.patch_api(state, tags_by_vmid={1151: other})
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertEqual([vmid for _, vmid in fake.deleted], [2001, 2002, 1000, 1140])
        self.assertEqual(summary["refused"], [])
        self.assertEqual([(e["kind"], e["vmid"]) for e in summary["kept"]], [("golden", 1151)])
        self.assertIn("run-99999999", summary["kept"][0]["reason"])
        self.assertEqual(state.resources("golden"), [])

    def test_a_kept_template_with_no_run_tag_is_reclaimed_by_the_competition(self):
        # Pre-run-id builds tagged templates with the competition set only; no run can claim
        # them, and a full teardown is the documented path that reclaims them.
        no_run = {"tezcatlipoca", f"comp-{COMP}", "engine-template"}
        state = full_state(self.comp, tags_by_vmid={1140: no_run})
        fake = self.patch_api(state, tags_by_vmid={1140: no_run})
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertIn(("pve", 1140), fake.deleted)
        self.assertEqual(summary["kept"], [])
        self.assertEqual(summary["refused"], [])
        self.assertEqual(state.resources("engine_template"), [])

    def test_a_foreign_competitions_template_is_refused_and_stays_recorded(self):
        foreign = {"tezcatlipoca", "comp-other", RUN, "tezcatlipoca-golden"}
        state = full_state(self.comp, tags_by_vmid={1151: foreign})
        fake = self.patch_api(state, tags_by_vmid={1151: foreign})
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertNotIn(("pve", 1151), fake.deleted)
        self.assertEqual([r["entry"]["vmid"] for r in summary["refused"]], [1151])
        self.assertEqual([e["vmid"] for e in state.resources("golden")], [1151])


class NodeFilter(FakeAPI):
    def test_an_entry_outside_the_placement_hosts_is_skipped_untouched(self):
        state = EstateState.load(self.comp)
        state.data["identity"] = {"comp_name": COMP, "run_id": RUN}
        state.record("team_box", "pve", "team1-web01", vmid=2001, tags=sorted(BASE))
        state.record("team_box", "other", "team2-web01", vmid=2002, tags=sorted(BASE))
        fake = self.patch_api(state)
        summary = destroy.destroy_estate(state, nodes={"pve"}, log=lambda *a: None)
        self.assertEqual([vmid for _, vmid in fake.deleted], [2001])
        self.assertEqual([e["vmid"] for e in summary["skipped"]], [2002])
        self.assertEqual([e["vmid"] for e in state.resources()], [2002])


class BridgeSurvives(FakeAPI):
    def test_a_bridge_that_survives_its_delete_is_refused_not_forgotten(self):
        state = full_state(self.comp)
        self.patch_api(state)
        with patch.object(destroy, "destroy_bridge_if_exists", return_value=False):
            summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertEqual([r["entry"]["kind"] for r in summary["refused"]], ["bridge"])
        self.assertIn("still on pve", summary["refused"][0]["reason"])
        self.assertEqual([r["name"] for r in state.resources("bridge")], ["vmbr101"])
        # refusal is a verdict, not an abort: the later tiers still ran.
        self.assertEqual([vmid for _, vmid in self.fake.deleted], [2001, 2002, 1151, 1000, 1140])


if __name__ == "__main__":
    unittest.main()


def red_state(comp_dir):
    """A range whose recorded estate includes red01 — a linked clone of a golden."""
    state = full_state(comp_dir)
    state.record("red", "pve", "tlaloc-red01", vmid=1160, tags=sorted(BASE))
    return state


class Red01IsAClone(FakeAPI):
    def test_red01_dies_before_the_golden_it_was_cloned_from(self):
        state = red_state(self.comp)
        fake = self.patch_api(state)
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertEqual([vmid for _, vmid in fake.deleted][:3], [2001, 2002, 1160])
        self.assertLess(fake.deleted.index(("pve", 1160)), fake.deleted.index(("pve", 1151)))
        self.assertEqual(summary["refused"], [])
        self.assertEqual(state.resources("red"), [])

    def test_a_stranded_red01_makes_the_golden_skip_instead_of_failing(self):
        # 1160 keeps foreign tags, so the red tier refuses it; the golden whose base volume it
        # holds is skipped (recorded, retried) instead of failing on "base volume is in use".
        state = red_state(self.comp)
        foreign = {"tezcatlipoca", f"comp-{COMP}", "run-99999999"}
        fake = self.patch_api(state, tags_by_vmid={1160: foreign})
        summary = destroy.destroy_estate(state, log=lambda *a: None)
        self.assertNotIn(("pve", 1160), fake.deleted)
        self.assertEqual([r["entry"]["vmid"] for r in summary["refused"]], [1160])
        self.assertEqual([e["vmid"] for e in summary["skipped"]], [1151])
        self.assertIn("red", _CLONE_KINDS_OF_GOLDEN)
        self.assertEqual([e["vmid"] for e in state.resources("golden")], [1151])

    def test_keep_red_leaves_red01_and_its_golden_recorded(self):
        state = red_state(self.comp)
        fake = self.patch_api(state)
        summary = destroy.destroy_estate(state, keep_red=True, log=lambda *a: None)
        self.assertNotIn(("pve", 1160), fake.deleted)
        self.assertEqual(sorted(e["kind"] for e in summary["skipped"]), ["golden", "red"])
        self.assertEqual(sorted(r["kind"] for r in state.resources()), ["golden", "red"])


_CLONE_KINDS_OF_GOLDEN = destroy._CLONE_KINDS["golden"]
