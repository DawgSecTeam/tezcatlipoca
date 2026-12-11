"""Regression tests for the 2026-12-11 security assessment's teardown findings.

- F-059: a tagless clone-marker-only VM of this competition survives teardown but the clean
  verdict counted tags only, so the CLI exited 0 "verified clean".
- F-062: the clone marker was matched as a bare substring, so competition `X` claimed
  interrupted clones of prefix-sibling `X-…`.
- F-063: the verified node scope followed the profile's CURRENT node, not the deploy's
  recorded one, so a cross-node profile copy exited 0 with the range intact.
- F-064: orphan reclaim dispatched before the frozen state was read and was not freeze-aware
  anywhere, so `--allow-templates` could destroy a frozen run's templates.
- F-082: the clean verdict never listed bridges and the unrecorded-bridge sweep only visited
  the active node, so a bridge created just before a crash survived exit 0.

Offline: the Proxmox API, the provider surface and the dashboard are all faked.
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

import estate.destroy as destroy  # noqa: E402
import teardown.machinery as machinery  # noqa: E402
import teardown.runner as trunner  # noqa: E402
from estate import state as estate_state  # noqa: E402
from infra import ownership  # noqa: E402
from infra.ownership import (Ownership, Refusal, bridge_comment, clone_marker,  # noqa: E402
                             marker_in_description)
from teardown import orphan_ops  # noqa: E402
from teardown.engine import TeardownEngine  # noqa: E402
from teardown.inventory import Inventory  # noqa: E402
from teardown.steps import EstateStep, TeardownContext  # noqa: E402

COMP = "c1"
RUN = "run-abcdef01"
OURS = Ownership(COMP, RUN)
OTHER_RUN = "run-12345678"


def vm(vmid, name, tags="", status="stopped", template=None):
    return {"vmid": vmid, "name": name, "tags": tags, "status": status,
            "template": template}


class FakePVE:
    """VMs, configs and bridges per node; the config GET is the only way a marker is visible."""

    def __init__(self, nodes=None, cfgs=None, networks=None, listing_fails=(),
                 bridge_fails=()):
        self.nodes = {k: [dict(v) for v in vs] for k, vs in (nodes or {}).items()}
        self.cfgs = cfgs or {}
        self.networks = networks or {}
        self.listing_fails = set(listing_fails)
        self.bridge_fails = set(bridge_fails)
        self.deleted = []

    def __call__(self, method, path, **kw):
        if method == "GET" and path.endswith("/qemu"):
            node = path.split("/nodes/")[1].split("/")[0]
            if node in self.listing_fails:
                raise ConnectionError(f"{node} unreachable")
            return {"data": [dict(v) for v in self.nodes.get(node, [])]}
        if method == "GET" and path.endswith("/config"):
            return {"data": self.cfgs.get(int(path.split("/")[-2]), {})}
        if method == "GET" and path.endswith("/network"):
            node = path.split("/nodes/")[1].split("/")[0]
            if node in self.bridge_fails:
                raise ConnectionError(f"{node} network unreadable")
            return {"data": [{"iface": iface, "type": "bridge", "comments": comment}
                             for iface, comment in self.networks.get(node, {}).items()]}
        if method == "DELETE" and "/qemu/" in path:
            self.deleted.append(int(path.rsplit("/", 1)[1].split("?")[0]))
            return {"data": None}
        return {"data": None}


def marked(vmid, name, comp=COMP, **cfg):
    """A tagless VM whose description carries `comp`'s clone marker (the crash window)."""
    return vm(vmid, name), {vmid: {"description": clone_marker(comp), **cfg}}


def write_state(comp, *, node=None, rows=(), placement=None, platform=None):
    comp = Path(comp)
    comp.mkdir(parents=True, exist_ok=True)
    document = estate_state.EstateState.load(comp)
    identity = {"comp_name": COMP, "run_id": RUN}
    if node:
        identity["node"] = node
    if platform:
        identity["platform"] = platform
    document.data["identity"] = identity
    if placement:
        document.data["placement"] = placement
    for kind, row_node, name, vmid in rows:
        document.record(kind, row_node, name, vmid=vmid)
    document.save()
    return comp


def ctx_for(comp_dir, fake, nodes=None, full=True):
    nodes = nodes or ["n"]
    return TeardownContext(
        comp_dir=Path(comp_dir), env={}, teams={}, boxes=[],
        deployed_state={"run_id": RUN}, ownership=OURS, placement=None,
        nodes=nodes, default_node=nodes[0],
        inventory=Inventory(nodes, api=fake), full=full)


def terminal_plan():
    from teardown.modes import build_terminal_plan
    return build_terminal_plan()


def clean_report(comp_dir, fake, nodes=None, full=True):
    return TeardownEngine(ctx_for(comp_dir, fake, nodes, full)).verify_clean(terminal_plan())


class MarkerMatchingIsTokenExact(unittest.TestCase):
    """F-062: `X` must never claim a prefix-sibling `X-…`'s interrupted clone."""

    def test_prefix_sibling_slug_is_not_this_competitions_marker(self):
        self.assertFalse(marker_in_description(clone_marker("range-2026"), "range"))
        self.assertTrue(marker_in_description(clone_marker("range-2026"), "range-2026"))

    def test_full_slug_inside_a_longer_word_is_not_a_match(self):
        self.assertFalse(marker_in_description(
            "tezcatlipoca-clone xcomp-range", "range"))

    def test_unrelated_competition_is_not_a_match(self):
        self.assertFalse(marker_in_description(clone_marker("cde-2026"), COMP))

    def test_the_marker_may_be_followed_by_our_suffix_tokens(self):
        self.assertTrue(marker_in_description(
            clone_marker(COMP) + " from-template=1150", COMP))
        self.assertTrue(marker_in_description("preface " + clone_marker(COMP), COMP))

    def test_teardown_refuses_a_prefix_siblings_interrupted_clone(self):
        fake = FakePVE(nodes={"n": [vm(51, "half-clone")]},
                       cfgs={51: {"description": clone_marker("c1-2026")}})
        with mock.patch.object(ownership, "proxmox_api", fake), \
                mock.patch.object(ownership, "wait_for_proxmox_task"):
            with self.assertRaises(Refusal) as ctx:
                ownership.destroy_vm_if_exists(
                    "n", 51, expect_tags=Ownership("c1").tags)
        self.assertIn("UNTAGGED vmid 51", str(ctx.exception))
        self.assertEqual(fake.deleted, [])

    def test_the_documented_exception_still_claims_our_own_interrupted_clone(self):
        fake = FakePVE(nodes={"n": [vm(52, "half-clone")]},
                       cfgs={52: {"description": clone_marker(COMP)}})
        with mock.patch.object(ownership, "proxmox_api", fake), \
                mock.patch.object(ownership, "wait_for_proxmox_task"):
            ownership.destroy_vm_if_exists("n", 52, expect_tags=OURS.tags)
        self.assertEqual(fake.deleted, [52])


class MarkerOnlyCloneFailsTheCleanVerdict(unittest.TestCase):
    """F-059: the tag-only sweep/clean check must see the clone-marker crash window."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.comp = write_state(Path(self.tmp.name) / "comp")

    def test_a_tagless_clone_marker_vm_is_not_clean(self):
        tagged, cfg = marked(9, "half-clone")
        fake = FakePVE(nodes={"n": [tagged]}, cfgs=cfg)
        report = clean_report(self.comp, fake)
        self.assertFalse(report.clean)
        self.assertTrue(any("9" in p and "clone marker" in p for p in report.problems),
                        report.problems)

    def test_a_prefix_sibling_marker_is_not_this_ranges_leftover(self):
        sibling, sibling_cfg = marked(10, "someone-else", comp="c1-2026")
        foreign, foreign_cfg = marked(11, "unrelated", comp="other")
        fake = FakePVE(nodes={"n": [sibling, foreign]},
                       cfgs={**sibling_cfg, **foreign_cfg})
        report = clean_report(self.comp, fake)
        self.assertTrue(report.clean, report.problems)

    def test_a_marker_vm_on_a_scope_node_is_seen_wherever_it_lives(self):
        tagged, cfg = marked(9, "half-clone")
        fake = FakePVE(nodes={"n": [], "sat": [tagged]}, cfgs=cfg)
        report = clean_report(self.comp, fake, nodes=["n", "sat"])
        self.assertFalse(report.clean)
        self.assertTrue(any("sat" in p and "9" in p for p in report.problems),
                        report.problems)

    def test_a_tag_only_sweep_still_does_not_destroy_a_marker_only_vm(self):
        # The marker names the competition, never the run: the clean check reports it, the
        # run-scoped sweep (safety rail) never claims it.
        tagged, cfg = marked(9, "half-clone")
        fake = FakePVE(nodes={"n": [tagged]}, cfgs=cfg)
        with mock.patch.object(machinery, "proxmox_api", fake), \
                mock.patch.object(machinery, "wait_for_proxmox_task"):
            machinery.sweep_tagged_leftovers(["n"], OURS)
        self.assertEqual(fake.deleted, [])


class RecordedNodeIsTheVerifiedScope(unittest.TestCase):
    """F-063: teardown follows the deploy's recorded node(s), never the profile's current one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _run(self, comp):
        captured = {}
        engine = SimpleNamespace(execute=lambda plan: [],
                                 verify_clean=lambda plan, results: "ok")
        ownership_stub = SimpleNamespace(run_id=RUN, tags=[f"comp-{COMP}", RUN])
        profile = SimpleNamespace(proxmox=SimpleNamespace(node="nodeB"))
        with mock.patch.object(trunner, "read_placement", return_value=None), \
                mock.patch.object(trunner, "config") as config_mod, \
                mock.patch.object(trunner, "frozen_state", return_value={}), \
                mock.patch.object(trunner, "refuse_frozen_full_teardown",
                                  lambda *a, **k: None), \
                mock.patch.object(trunner, "load_ownership",
                                  return_value=(estate_state.load_flat(comp), ownership_stub)), \
                mock.patch.object(trunner, "TeardownContext",
                                  side_effect=lambda **kw: captured.update(kw)
                                  or SimpleNamespace(**kw)), \
                mock.patch.object(trunner, "TeardownEngine", return_value=engine), \
                mock.patch("infra.reservations.release"):
            config_mod.active.return_value = profile
            trunner.run_terminal_teardown(comp, {}, [], "demo")
        return captured

    def test_the_profile_node_does_not_replace_the_recorded_identity_node(self):
        comp = write_state(Path(self.tmp.name) / "comp", node="nodeA")
        captured = self._run(comp)
        self.assertEqual(captured["nodes"], ["nodeA"])
        self.assertEqual(captured["default_node"], "nodeA")

    def test_recorded_rows_add_their_nodes_to_the_scope(self):
        comp = write_state(Path(self.tmp.name) / "comp", node="nodeA",
                           rows=[("team_box", "nodeC", "team1-web01", 2001)])
        captured = self._run(comp)
        self.assertEqual(captured["nodes"], ["nodeA", "nodeC"])

    def test_a_state_with_no_recorded_node_falls_back_to_the_profile(self):
        comp = write_state(Path(self.tmp.name) / "comp")
        captured = self._run(comp)
        self.assertEqual(captured["nodes"], ["nodeB"])

    def test_verify_clean_refuses_recorded_rows_outside_the_verified_scope(self):
        comp = write_state(Path(self.tmp.name) / "comp", node="nodeB")
        report = clean_report(comp, FakePVE(nodes={"nodeA": []}), nodes=["nodeA"])
        self.assertFalse(report.clean)
        self.assertTrue(any("nodeB" in p and "did not verify" in p
                            for p in report.problems), report.problems)

    def test_a_skipped_row_outside_the_scope_fails_the_estate_step(self):
        comp = write_state(Path(self.tmp.name) / "comp", node="nodeB")
        ctx = TeardownContext(
            comp_dir=comp, env={}, teams={}, boxes=[], deployed_state={"run_id": RUN},
            ownership=OURS, placement=None, nodes=["nodeA"], default_node="nodeA",
            inventory=None, full=True)
        summary = {"destroyed": [], "refused": [], "kept": [], "skipped": [
            {"kind": "team_box", "node": "nodeB", "name": "team1-web01", "vmid": 2001,
             "bridge": None}]}
        with mock.patch("estate.destroy.destroy_estate", return_value=summary), \
                mock.patch.object(machinery, "sweep_tagged_leftovers"), \
                mock.patch.object(machinery, "teardown_templates", return_value=[]):
            result = EstateStep().run(ctx)
        self.assertEqual(result.status, "failed")
        self.assertIn("nodeB", result.detail)

    def test_the_vmid_math_template_fallback_targets_the_recorded_node(self):
        comp = write_state(Path(self.tmp.name) / "comp", node="nodeA")
        ctx = TeardownContext(
            comp_dir=comp, env={}, teams={}, boxes=[], deployed_state={"run_id": RUN},
            ownership=OURS, placement=None, nodes=["nodeA"], default_node="nodeA",
            inventory=None, full=True)
        summary = {"destroyed": [], "refused": [], "kept": [], "skipped": []}
        with mock.patch("estate.destroy.destroy_estate", return_value=summary), \
                mock.patch.object(machinery, "sweep_tagged_leftovers"), \
                mock.patch.object(machinery, "teardown_templates",
                                  return_value=[]) as templates:
            result = EstateStep().run(ctx)
        self.assertEqual(result.status, "ok")
        self.assertEqual(templates.call_args.kwargs["node"], "nodeA")


class FrozenStateRefusesOrphanReclaim(unittest.TestCase):
    """F-064: the frozen lock applies to orphan reclaim, from any visible comps root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "competitions"
        self.root.mkdir()
        self.other_root = Path(self.tmp.name) / "other-competitions"
        self.other_root.mkdir()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ("TEZ_DASHBOARD_HOST", "TEZ_DASHBOARD_PORT", "TEZ_DASHBOARD_TOKENS"):
            os.environ.pop(key, None)
        self.fake = FakePVE(nodes={"pve": []})
        self.destroyed = []
        patches = [
            mock.patch.object(orphan_ops, "proxmox_api", self.fake),
            mock.patch.object(orphan_ops, "destroy_vm_if_exists", self._destroy),
            mock.patch.object(orphan_ops, "node_bridges", return_value={}),
            mock.patch.object(orphan_ops, "destroy_bridge_if_exists", return_value=True),
            mock.patch.object(orphan_ops, "retire_range", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _destroy(self, node, vmid, **kw):
        self.destroyed.append(vmid)

    def _frozen(self, root, name, run_id, frozen=True):
        comp = Path(root) / name
        comp.mkdir(parents=True, exist_ok=True)
        estate_state.write_flat(comp, {"run_id": run_id, "comp_name": name})
        if frozen:
            document = estate_state.EstateState.load(comp)
            document.section("templates")["frozen"] = {
                "frozen_at": "2026-12-11 12:00:00", "code": {}}
            document.save()
        return comp

    def _reclaim(self, roots, **kw):
        with mock.patch("common.comp_paths.visible_comps_roots", return_value=list(roots)):
            return orphan_ops.reclaim(COMP, RUN, node="pve", log=lambda *a: None, **kw)

    def test_a_frozen_record_in_another_comps_root_refuses_and_names_it(self):
        self._frozen(self.other_root, COMP, RUN)
        with self.assertRaises(Refusal) as ctx:
            self._reclaim([self.root, self.other_root])
        message = str(ctx.exception)
        self.assertIn("FROZEN", message)
        self.assertIn(str(self.other_root), message)
        self.assertIn("--end-of-competition", message)
        self.assertEqual(self.destroyed, [])

    def test_end_of_competition_is_the_only_bypass(self):
        self._frozen(self.root, COMP, RUN)
        result = self._reclaim([self.root], end_of_competition=True)
        self.assertEqual(result["remaining"], [])

    def test_a_frozen_run_of_this_competition_blocks_template_reclaim_even_other_run(self):
        self._frozen(self.root, COMP, OTHER_RUN)
        with self.assertRaises(Refusal):
            self._reclaim([self.root], allow_templates=True)

    def test_team_only_reclaim_of_a_frozen_competition_is_still_allowed(self):
        # §5.3: only destroying the verified templates is frozen; the range itself may go.
        self._frozen(self.root, COMP, OTHER_RUN)
        result = self._reclaim([self.root], allow_templates=False)
        self.assertEqual(result["remaining"], [])

    def test_refuse_when_state_exists_scans_every_visible_root(self):
        comp = self._frozen(self.other_root, COMP, RUN, frozen=False)
        with mock.patch("common.comp_paths.visible_comps_roots",
                        return_value=[self.root, self.other_root]):
            with self.assertRaises(Refusal) as ctx:
                orphan_ops.refuse_when_state_exists(COMP, RUN)
        self.assertIn(str(self.other_root), str(ctx.exception))
        self.assertIn(f"--comp-dir {comp}", str(ctx.exception))


class VisibleCompsRoots(unittest.TestCase):
    def test_every_visible_farm_is_listed(self):
        from common.comp_paths import visible_comps_roots
        with tempfile.TemporaryDirectory() as td:
            local = Path(td) / "competitions"
            local.mkdir()
            main = Path(td) / "main"
            (main / "competitions").mkdir(parents=True)
            with mock.patch("common.comp_paths.comps_root", return_value=local), \
                    mock.patch("common.comp_paths._main_worktree", return_value=main):
                roots = visible_comps_roots()
        self.assertEqual(roots, [local, main / "competitions"])


class OrphanCliPassesTheFrozenIntent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "destroy_orphan_frozen_test", _REPO / "destroy-competition.py")
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def _args(self, **over):
        base = dict(orphan_comp=COMP, orphan_run=RUN, allow_templates=True, yes=True,
                    end_of_competition=True)
        base.update(over)
        return SimpleNamespace(**base)

    def _run(self, args, reclaim):
        out = []
        with mock.patch("estate.config.require_proxmox_identity"), \
                mock.patch("estate.config.active",
                           return_value=SimpleNamespace(
                               proxmox=SimpleNamespace(node="pve"))), \
                mock.patch("multinode.nodes_config.load_nodes_config",
                           return_value=([], [])), \
                mock.patch("teardown.orphan_ops.refuse_when_state_exists"), \
                mock.patch("teardown.orphan_ops.refuse_frozen_reclaim"), \
                mock.patch("teardown.orphan_ops.reclaim", side_effect=reclaim), \
                mock.patch("builtins.print",
                           side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = self.mod.orphan_reclaim(args)
        return rc, "\n".join(out)

    def test_the_end_of_competition_intent_reaches_the_reclaim(self):
        seen = {}
        result = {"destroyed": [], "kept_templates": [], "notes": [],
                  "remaining": [], "scanned": 0, "nodes": ["pve"]}

        def reclaim(comp, run_tag, **kw):
            seen.update(kw)
            return result

        rc, _ = self._run(self._args(), reclaim)
        self.assertEqual(rc, 0)
        self.assertTrue(seen.get("end_of_competition"))

    def test_a_frozen_reclaim_is_refused_before_the_confirm_prompt(self):
        def frozen(*a, **k):
            raise Refusal(saw="FROZEN record in /other/competitions/c1",
                          expected="end-of-competition intent",
                          remedy="re-run with --end-of-competition")

        prompt = mock.Mock(return_value=RUN)
        out = []
        args = self._args(yes=False)
        with mock.patch("estate.config.require_proxmox_identity"), \
                mock.patch("estate.config.active",
                           return_value=SimpleNamespace(
                               proxmox=SimpleNamespace(node="pve"))), \
                mock.patch("multinode.nodes_config.load_nodes_config",
                           return_value=([], [])), \
                mock.patch("teardown.orphan_ops.refuse_frozen_reclaim",
                           side_effect=frozen), \
                mock.patch("teardown.orphan_ops.reclaim") as reclaim, \
                mock.patch("builtins.input", prompt), \
                mock.patch("builtins.print",
                           side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = self.mod.orphan_reclaim(args)
        self.assertEqual(rc, 1)
        self.assertIn("FROZEN", "\n".join(out))
        prompt.assert_not_called()
        reclaim.assert_not_called()

    def test_a_frozen_refusal_exits_nonzero_and_prints_the_reason(self):
        def reclaim(comp, run_tag, **kw):
            raise Refusal(saw="frozen at /other/comp",
                          expected="end-of-competition intent",
                          remedy="re-run with --end-of-competition")

        rc, out = self._run(self._args(), reclaim)
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED", out)
        self.assertIn("FROZEN", out.upper())


class BridgesArePartOfTheCleanVerdict(unittest.TestCase):
    """F-082: an owned bridge left by the create crash window must fail the verdict."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.comp = write_state(Path(self.tmp.name) / "comp")

    def test_our_bridge_left_on_a_node_is_not_clean(self):
        fake = FakePVE(nodes={"n": []},
                       networks={"n": {"vmbr151": bridge_comment(COMP, RUN, "team 151")}})
        report = clean_report(self.comp, fake)
        self.assertFalse(report.clean)
        self.assertTrue(any("vmbr151" in p and "bridge" in p for p in report.problems),
                        report.problems)

    def test_another_runs_bridge_is_not_ours(self):
        fake = FakePVE(nodes={"n": []},
                       networks={"n": {"vmbr101": bridge_comment(COMP, OTHER_RUN, "team 101"),
                                       "vmbr0": ""}})
        report = clean_report(self.comp, fake)
        self.assertTrue(report.clean, report.problems)

    def test_an_unlistable_bridge_listing_is_not_clean(self):
        report = clean_report(self.comp, FakePVE(nodes={"n": []}, bridge_fails={"n"}))
        self.assertFalse(report.clean)
        self.assertTrue(any("could not list bridges" in p for p in report.problems),
                        report.problems)

    def test_an_unrecorded_bridge_on_the_recorded_identity_node_is_swept(self):
        with tempfile.TemporaryDirectory() as td:
            document = estate_state.EstateState.load(td)
            document.data["identity"] = {"comp_name": COMP, "run_id": RUN, "node": "pve2"}
            looked_at = []

            def node_bridges(node):
                looked_at.append(node)
                return {"vmbr151": bridge_comment(COMP, RUN, "team 151")}

            with mock.patch.object(destroy, "destroy_tier",
                                   return_value=([], [], [], [])), \
                    mock.patch.object(destroy, "node_bridges", side_effect=node_bridges), \
                    mock.patch.object(destroy, "destroy_bridge_if_exists",
                                      return_value=True):
                summary = destroy.destroy_estate(document, log=lambda *a: None)
        self.assertEqual(looked_at, ["pve2"])
        self.assertIn("vmbr151", [e["name"] for e in summary["destroyed"]
                                  if e["kind"] == "bridge"])

    def test_a_recorded_placement_node_is_swept_even_when_only_the_active_node_is_scoped(self):
        with tempfile.TemporaryDirectory() as td:
            document = estate_state.EstateState.load(td)
            document.data["identity"] = {"comp_name": COMP, "run_id": RUN, "node": "pve"}
            document.data["placement"] = {"nodes": {"sat-a": {"name": "sat-a", "node": "pve3"}}}
            looked_at = []

            def node_bridges(node):
                looked_at.append(node)
                return {"vmbr151": bridge_comment(COMP, RUN, "team 151")}

            with mock.patch.object(destroy, "destroy_tier",
                                   return_value=([], [], [], [])), \
                    mock.patch.object(destroy, "node_bridges", side_effect=node_bridges), \
                    mock.patch.object(destroy, "destroy_bridge_if_exists",
                                      return_value=True):
                # the ambient/active node is pve; the satellite is part of the recorded placement
                destroy.destroy_estate(document, nodes={"pve"}, log=lambda *a: None)
        self.assertIn("pve3", looked_at)


if __name__ == "__main__":
    unittest.main()
