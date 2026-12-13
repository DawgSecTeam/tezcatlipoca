"""Every destruction path requires the full ownership set (comp tag + per-comp-dir run id); untagged and other-run VMs are never touched — fail-closed."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

import infra.ownership  # noqa: E402
from infra import ownership  # noqa: E402
from common.comp_paths import comps_root  # noqa: E402

RUN = "run-abcdef01"
OTHER_RUN = "run-12345678"
COMP = "c1"
OURS = f"tezcatlipoca,comp-{COMP},{RUN}"
OTHER = f"tezcatlipoca,comp-{COMP},{OTHER_RUN}"
_PACKET = comps_root() / "cde-2026" / "packet.yaml"


def load_destroy():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "destroy_competition_ownership", _REPO / "destroy-competition.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


destroy = load_destroy()


def _terminal_plan(ctx):
    from teardown.modes import build_terminal_plan
    return build_terminal_plan()
from teardown import machinery as destroy_sweep_ops  # noqa: E402
from infra.ownership import Ownership  # noqa: E402
import deploy  # noqa: E402
from _deploy_patch import dpatch  # noqa: E402
from deploy_lib import secrets as dl_secrets  # noqa: E402
from deploy_lib.context import DeployContext  # noqa: E402
from deploy_lib import estate_inputs as dl_estate_inputs  # noqa: E402
from config import config_ops  # noqa: E402
from estate import state as estate_state  # noqa: E402
from multinode import placement_record  # noqa: E402
from infra import client  # noqa: E402
from infra.gates import run_preflight  # noqa: E402
from infra.plan import multinode_plan  # noqa: E402


class FakePVE:
    def __init__(self, nodes=None, cfgs=None, listing_fails=(), vols=None):
        self.nodes = nodes or {}
        self.cfgs = cfgs or {}
        self.listing_fails = set(listing_fails)
        self.vols = vols or {}
        self.deleted = []
        self.freed = []
        self.puts = []

    def __call__(self, method, path, **kw):
        if method == "GET" and path.endswith("/qemu"):
            node = path.split("/nodes/")[1].split("/")[0]
            if node in self.listing_fails:
                raise ConnectionError(f"{node} unreachable")
            return {"data": self.nodes.get(node, [])}
        if method == "GET" and path.endswith("/config"):
            return {"data": self.cfgs.get(int(path.split("/")[-2]), {})}
        if method == "PUT" and path.endswith("/config"):
            self.puts.append((int(path.split("/")[-2]), kw.get("data")))
            self.cfgs.setdefault(int(path.split("/")[-2]), {}).update(kw.get("data") or {})
            return {"data": None}
        if method == "POST" and path.endswith("/status/stop"):
            return {"data": None}
        if method == "DELETE" and "/qemu/" in path:
            self.deleted.append(int(path.rsplit("/", 1)[1].split("?")[0]))
            return {"data": None}
        if method == "GET" and path.endswith("/network"):
            return {"data": []}
        if method == "GET" and path.endswith("/storage"):
            return {"data": [{"storage": "hdd"}]}
        if method == "GET" and path.endswith("/content"):
            return {"data": self.vols.get(int(kw.get("params", {}).get("vmid", -1)), [])}
        if method == "DELETE" and "/content/" in path:
            self.freed.append(path.split("/content/", 1)[1])
            return {"data": None}
        return {"data": None}


def vm(vmid, name, tags, status="stopped", template=None):
    # template= is PVE's own listing flag; keep_templates targets exactly those entries.
    return {"vmid": vmid, "name": name, "tags": tags, "status": status, "template": template}


@patch.object(ownership, "wait_for_proxmox_task", lambda *a, **k: None)
class DestroyVmOwnership(unittest.TestCase):
    def test_a_vm_that_vanishes_between_listing_and_read_is_not_a_failure(self):
        # run26's estate teardown aborted on 500 "configuration file ... does not exist"
        import requests
        fake = FakePVE(nodes={"n": [vm(4150, "ours", OURS)]}, cfgs={4150: {"tags": OURS}})

        class Vanishing(FakePVE):
            def __call__(self, method, path, **kw):
                if method == "GET" and path.endswith("/config"):
                    raise requests.exceptions.HTTPError(
                        "500", response=SimpleNamespace(text="Configuration file 'x' does not exist"))
                return fake(method, path, **kw)

        with patch.object(ownership, "proxmox_api", Vanishing(nodes=fake.nodes, cfgs=fake.cfgs)):
            infra.ownership.destroy_vm_if_exists("n", 4150, expect_tags={RUN, "tezcatlipoca", "comp-c1"})
        self.assertEqual(fake.deleted, [], "a vanished VM must not be deleted or raise")

    def test_a_destroyed_vm_sweeps_disks_left_in_its_slot(self):
        # a qmdestroy that reports only warnings leaves the linked clone's child volume behind,
        # and that strands the base template ("still in use by linked cloned")
        fake = FakePVE(nodes={"n": [vm(4150, "ours", OURS)]}, cfgs={4150: {"tags": OURS}},
                       vols={4150: [{"volid": "hdd:base-9-disk-0/vm-4150-disk-0", "vmid": 4150}]})
        with patch.object(ownership, "proxmox_api", fake):
            infra.ownership.destroy_vm_if_exists("n", 4150, expect_tags={RUN, "tezcatlipoca", "comp-c1"})
        self.assertEqual(fake.deleted, [4150])
        self.assertEqual(fake.freed, ["hdd:base-9-disk-0/vm-4150-disk-0"])

    def test_untagged_vm_is_refused(self):
        fake = FakePVE(nodes={"n": [vm(4150, "mystery-box", "")]},
                       cfgs={4150: {}})
        with patch.object(ownership, "proxmox_api", fake):
            with self.assertRaisesRegex(RuntimeError, "UNTAGGED vmid 4150"):
                infra.ownership.destroy_vm_if_exists("n", 4150, expect_tags={RUN, "tezcatlipoca"})
        self.assertEqual(fake.deleted, [])

    def test_untagged_vm_with_this_comps_clone_marker_is_destroyed(self):
        fake = FakePVE(nodes={"n": [vm(4150, "half-clone", "")]},
                       cfgs={4150: {"description": infra.ownership.clone_marker(COMP)}})
        with patch.object(ownership, "proxmox_api", fake):
            infra.ownership.destroy_vm_if_exists(
                "n", 4150, expect_tags={"tezcatlipoca", f"comp-{COMP}", RUN})
        self.assertEqual(fake.deleted, [4150])

    def test_untagged_vm_with_another_comps_clone_marker_is_refused(self):
        fake = FakePVE(nodes={"n": [vm(4150, "half-clone", "")]},
                       cfgs={4150: {"description": infra.ownership.clone_marker("other")}})
        with patch.object(ownership, "proxmox_api", fake):
            with self.assertRaisesRegex(RuntimeError, "UNTAGGED vmid 4150"):
                infra.ownership.destroy_vm_if_exists(
                    "n", 4150, expect_tags={"tezcatlipoca", f"comp-{COMP}", RUN})
        self.assertEqual(fake.deleted, [])

    def test_the_clone_marker_is_not_enough_when_a_run_must_be_proven(self):
        fake = FakePVE(nodes={"n": [vm(4150, "half-clone", "")]},
                       cfgs={4150: {"description": infra.ownership.clone_marker(COMP)}})
        with patch.object(ownership, "proxmox_api", fake):
            with self.assertRaisesRegex(RuntimeError, "clone marker, which names no run"):
                infra.ownership.destroy_vm_if_exists(
                    "n", 4150, expect_tags={"tezcatlipoca", f"comp-{COMP}", RUN},
                    require_owned=True)
        self.assertEqual(fake.deleted, [])

    def test_same_comp_different_run_is_refused(self):
        fake = FakePVE(nodes={"n": [vm(4150, "someone-elses-box", OTHER)]},
                       cfgs={4150: {"tags": OTHER}})
        with patch.object(ownership, "proxmox_api", fake):
            with self.assertRaisesRegex(RuntimeError, "outside this deploy's ownership set"):
                infra.ownership.destroy_vm_if_exists("n", 4150, expect_tags={RUN, "tezcatlipoca"})
        self.assertEqual(fake.deleted, [])

    def test_full_ownership_set_passes(self):
        fake = FakePVE(nodes={"n": [vm(4150, "ours", OURS)]},
                       cfgs={4150: {"tags": OURS}})
        with patch.object(ownership, "proxmox_api", fake):
            infra.ownership.destroy_vm_if_exists(
                "n", 4150, expect_tags={"tezcatlipoca", f"comp-{COMP}", RUN})
        self.assertEqual(fake.deleted, [4150])


class LeftoverSweep(unittest.TestCase):
    def test_run_scoped_sweep_leaves_other_runs_alone(self):
        fake = FakePVE(nodes={"n": [vm(2300, "ours", OURS),
                                    vm(2313, "other-run", OTHER, status="running"),
                                    vm(1080, "foreign", "tezcatlipoca;comp-other")]})
        with patch.object(destroy_sweep_ops, "proxmox_api", fake), \
                patch.object(destroy_sweep_ops, "wait_for_proxmox_task"):
            destroy_sweep_ops.sweep_tagged_leftovers(["n"], Ownership(COMP, RUN))
        self.assertEqual(fake.deleted, [2300])

    def test_partial_overlap_is_never_a_candidate(self):
        fake = FakePVE(nodes={"n": [vm(1080, "foreign", "tezcatlipoca;comp-other"),
                                    vm(1333, "golden", "template")]})
        with patch.object(destroy_sweep_ops, "proxmox_api", fake), \
                patch.object(destroy_sweep_ops, "wait_for_proxmox_task"):
            destroy_sweep_ops.sweep_tagged_leftovers(["n"], Ownership(COMP, RUN))
        self.assertEqual(fake.deleted, [])

    def test_a_teams_only_teardown_keeps_the_role_templates(self):
        # Regression: re-stamped reused templates match the sweep; keep_templates must spare them.
        fake = FakePVE(nodes={"n": [vm(2241, "engine-template", OURS, template=1),
                                    vm(2300, "leftover", OURS)]})
        with patch.object(destroy_sweep_ops, "proxmox_api", fake), \
                patch.object(destroy_sweep_ops, "wait_for_proxmox_task"):
            destroy_sweep_ops.sweep_tagged_leftovers(["n"], Ownership(COMP, RUN),
                                                     keep_templates=True)
        self.assertEqual(fake.deleted, [2300])

    def test_a_full_teardown_still_sweeps_the_templates(self):
        fake = FakePVE(nodes={"n": [vm(2241, "engine-template", OURS, template=1)]})
        with patch.object(destroy_sweep_ops, "proxmox_api", fake), \
                patch.object(destroy_sweep_ops, "wait_for_proxmox_task"):
            destroy_sweep_ops.sweep_tagged_leftovers(["n"], Ownership(COMP, RUN))
        self.assertEqual(fake.deleted, [2241])


class PreStopOwnership(unittest.TestCase):
    # Ownership must be proven before a hard-stop: a name match alone is another run's box.
    TEAMS = {"team1": {"identifier": "101", "password": "x"}}
    BOXES = [{"name": "web01"}]

    def test_other_run_same_name_is_not_stopped(self):
        fake = FakePVE(nodes={"n": [vm(301, "team1-web01", OTHER, status="running"),
                                    vm(302, "team1-web01", OURS, status="running")]})
        stopped = []
        with patch.object(destroy_sweep_ops, "proxmox_api", fake), \
                patch.object(destroy_sweep_ops, "wait_for_proxmox_task",
                             side_effect=lambda n, u: stopped.append(n)):
            destroy_sweep_ops.pre_stop_windows_boxes(self.TEAMS, self.BOXES, "n",
                                           ownership=Ownership(COMP, RUN))
        self.assertEqual(stopped, ["n"])


class ReportRemainingClassification(unittest.TestCase):
    def test_ours_other_run_and_untagged_run_are_distinguished(self):
        from teardown import TeardownContext, TeardownEngine, Inventory
        fake = FakePVE(nodes={"n": [vm(2300, "ours", OURS),
                                    vm(2313, "other-run", OTHER),
                                    vm(2314, "legacy", f"tezcatlipoca,comp-{COMP}")]})
        ctx = TeardownContext(
            comp_dir=Path("."), env={}, teams={"team1": {"identifier": "101"}},
            boxes=[], deployed_state={"run_id": RUN}, ownership=Ownership(COMP, RUN),
            placement=None, nodes=["n"], default_node="n", inventory=Inventory(["n"], api=fake),
            full=True)
        report = TeardownEngine(ctx).verify_clean(
            _terminal_plan(ctx))
        self.assertTrue(any("ours" in p and "2300" in p for p in report.problems),
                        report.problems)
        self.assertTrue(any("DIFFERENT run" in n and "other-run" in n for n in report.notes),
                        report.notes)
        self.assertTrue(any("no run tag" in n and "legacy" in n for n in report.notes),
                        report.notes)


class RetagOwnership(unittest.TestCase):
    def test_missing_run_tag_is_added(self):
        fake = FakePVE(cfgs={4150: {"tags": f"tezcatlipoca,comp-{COMP}"}})
        with patch.object(ownership, "proxmox_api", fake):
            infra.ownership.retag_ownership("n", 4150,
                                      {"tezcatlipoca", f"comp-{COMP}", RUN})
        self.assertEqual(fake.puts[0][1]["tags"], f"comp-{COMP};run-abcdef01;tezcatlipoca")


    def test_foreign_vm_is_never_retagged(self):
        fake = FakePVE(cfgs={4150: {"tags": "tezcatlipoca;comp-something-else"}})
        out = io.StringIO()
        with patch.object(ownership, "proxmox_api", fake), \
                contextlib.redirect_stdout(out):
            infra.ownership.retag_ownership("n", 4150,
                                      {"tezcatlipoca", f"comp-{COMP}", RUN})
        self.assertEqual(fake.puts, [])
        self.assertIn("not provably this competition's", out.getvalue())


class DeployContextTags(unittest.TestCase):
    def _ctx(self, **kw):
        fields = dict(
            comp_dir=Path("."), comp_name=COMP, state_path=Path("."), from_phase=1,
            resuming=False, assume_yes=True, name=COMP, scenario="", box_username="ubuntu",
            credlist_usernames=[], nakon_jobs=4, apt_cache=True, injects=[], packet_pw=None,
            state={}, teams={}, number_of_teams=0, admin_password="a", scoring_password="s",
            postgres_password="p",
            redis_password="r", box_password="b", box_creds={}, domain_creds=None,
            inject_password=None, placement=None, node="pve", engine_vmid=1000,
            engine_mgmt_ip="10.0.0.1", boxes=[], boxes_by_name={}, unbooted=set(),
            nakon_config_path=Path("n.json"), golden_config_path=Path("g.json"),
            predomain_config_path=Path("r.json"), final_config_path=Path("f.json"),
            golden_inputs={}, golden_hashes={},
 ssh_key_abs="/k", all_targets=[],
            managed_targets=[], linux_targets=[], windows_targets=[])
        fields.update(kw)
        return deploy.DeployContext(**fields)

    def test_creation_tags_carry_the_run_id(self):
        ctx = self._ctx(run_id=RUN)
        self.assertEqual(ctx.comp_tags, {"tezcatlipoca", f"comp-{COMP}", RUN})

    def test_reclaim_tags_prefer_the_prior_run_id(self):
        ctx = self._ctx(run_id=RUN, reclaim_run_id=OTHER_RUN)
        self.assertEqual(ctx.reclaim_tags, {"tezcatlipoca", f"comp-{COMP}", OTHER_RUN})
        self.assertEqual(ctx.reclaim_tag, OTHER_RUN)



class RunIdMinting(unittest.TestCase):
    # The run id is minted once per comp dir and reused forever after.

    def _ctx(self, state_path, **kw):
        fields = dict(comp_name=COMP, credlist_usernames=[], state_path=state_path,
                      previous_state={}, resuming=False, engine_vmid=1000)
        fields.update(kw)
        return DeployContext(**fields)

    def test_fresh_deploy_mints_a_run_id_into_state(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = self._ctx(Path(d) / "s.json")
            with dpatch("persist_state"), \
                    dpatch("collect_teams",
                                 return_value={"team1": {"identifier": "101",
                                                         "password": "x"}}):
                dl_secrets.resolve_competition_teams(ctx, 1, 1)
                dl_secrets.mint_competition_secrets(ctx)
        self.assertRegex(ctx.run_id, r"^run-[0-9a-f]{8}$")
        self.assertEqual(ctx.state["run_id"], ctx.run_id)

    def test_fresh_skeleton_carries_the_platform_through_the_replacement(self):
        # prepare() wrote ctx.platform onto the dict this skeleton replaces; absorb
        # deletes flat keys the saved dict omits, so a platform-less skeleton dropped
        # identity.platform from every state doc (live: gcp-acc13 refused its own
        # relaunch, its state read as a proxmox host mismatch).
        with tempfile.TemporaryDirectory() as d:
            ctx = self._ctx(Path(d) / "s.json", platform="gcp")
            with dpatch("persist_state"), \
                    dpatch("collect_teams",
                                 return_value={"team1": {"identifier": "101",
                                                         "password": "x"}}):
                dl_secrets.resolve_competition_teams(ctx, 1, 1)
        self.assertEqual(ctx.state["platform"], "gcp")

    def test_fresh_deploy_uses_saved_identifiers_but_not_saved_passwords(self):
        with tempfile.TemporaryDirectory() as d:
            state_path = estate_state.state_path(Path(d))
            ctx = self._ctx(state_path, previous_state={
                "teams": {"team1": {"identifier": "120", "password": "old-secret"}}})
            calls = {}

            def collect(count, engine_vmid, identifier_defaults=None, **kw):
                calls["defaults"] = identifier_defaults
                calls["password"] = config_ops.random_password()
                return {"team1": {"identifier": identifier_defaults[0],
                                  "password": calls["password"]}}

            with dpatch("persist_state"), dpatch("collect_teams", side_effect=collect):
                dl_secrets.resolve_competition_teams(ctx, 1, 1)
            self.assertEqual(calls["defaults"], ["120"])
            self.assertNotEqual(ctx.teams["team1"]["password"], "old-secret")


    def test_resume_reuses_the_prior_run_id(self):
        with tempfile.TemporaryDirectory() as d:
            state_path = estate_state.state_path(Path(d))
            document = estate_state.EstateState.load(Path(d))
            document.absorb({"run_id": RUN, "last_phase": 3,
                             "teams": {"team1": {"identifier": "101", "password": "x"}}})
            document.save()
            ctx = self._ctx(state_path, previous_state={"run_id": RUN}, resuming=True)
            with dpatch("persist_state"):
                dl_secrets.resolve_competition_teams(ctx, None, 4)
        self.assertEqual(ctx.run_id, RUN)
        self.assertEqual(ctx.state["run_id"], RUN)


class MultinodePreflightRunAware(unittest.TestCase):
# A same-comp VM without the run tag is a COLLISION, not 'ours'.

    PLACEMENT = {
        "engine_node": "n1", "team_nodes": {"team1": "n1"},
        "satellites": [], "nodes": {"n1": {}}, "slots": {"n1": 0},
        "team_slots": {"team1": 0},
        "team_identifiers": {"team1": "101"},
    }
    TEAMS = {"team1": {"identifier": "101"}}

    def _run(self, engine_tags):
        # The comp dir is built here: a CWD-relative fixtures path made the tag depend on
        # whether a `competitions/` checkout happened to sit beside the tree.
        boxes = [{"name": "web01", "template": "ubuntu-fix", "memory_mb": 512}]
        colliding = dict(vm(1000, "quotient-engine", engine_tags, status="running"),
                         node="n1")
        base_template = dict(vm(900, "ubuntu-fix", "template"), node="n1")
        base_template["template"] = 1
        with patch.dict(os.environ, {"TOK_N1": "t"}), \
                patch.object(placement_record, "record_of",
                             side_effect=lambda pl, n: SimpleNamespace(
                                 node=n, engine_base_vmid=900, datastore="local-zfs")), \
                patch.object(placement_record, "teams_on_node",
                             side_effect=lambda pl, n: [k for k, v in
                                                        pl["team_nodes"].items() if v == n]), \
                patch.object(client, "cluster_vms_for",
                             return_value=[colliding, base_template]), \
                patch.object(ownership, "has_clone_marker", return_value=False), \
                patch("infra.resources.proxmox_api",
                      return_value={"data": {"ostype": "l26",
                                             "ide2": "local:vm-900-cloudinit"}}), \
                patch("infra.collisions.proxmox_api",
                      return_value={"data": [{"iface": "vmbr0"}]}), \
                patch("infra.resources.proxmox_api", return_value={"data": {"avail": 1 << 50}}), \
                patch("infra.gates.remote_access_gate"), \
                patch("infra.gates.catalog_gate"):
            with tempfile.TemporaryDirectory() as td:
                comp = Path(td) / "example"
                comp.mkdir()
                (comp / "Compfile").write_text("name Example Competition\n")
                run_preflight(multinode_plan(
                    comp, boxes, self.TEAMS, 1000, self.PLACEMENT,
                    engine_mgmt_ip=None, check_free=True, our_run_tag=RUN))

    # The tag is the slug of the competition's NAME (Compfile "Example Competition"),
    # not the directory id: the dir-name fixture predates the slug fix (b5e977e).
    OUR_TAG = "comp-example-competition"

    def test_same_comp_tag_without_run_tag_is_a_collision(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run(f"tezcatlipoca,{self.OUR_TAG}")
        self.assertIn("ANOTHER worktree", str(ctx.exception))

    def test_full_ownership_match_is_still_a_leftover(self):
        # A fresh deploy never tears down a prior full-ownership run: resume it or destroy-competition.py.
        with self.assertRaises(SystemExit) as ctx:
            self._run(f"tezcatlipoca,{self.OUR_TAG},{RUN}")
        self.assertIn("destroy-competition.py", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
