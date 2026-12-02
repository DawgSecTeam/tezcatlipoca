"""Regression tests for architecture.md invariants across providers, lifecycle, and hygiene."""

import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


class GcpQuotientIpOffset(unittest.TestCase):
    """Quotient event.conf must match GCP's +1 team box IP shift (architecture.md § 4, § 7)."""

    def test_event_conf_offsets_box_ips_on_gcp_only(self):
        from quotient.setup import build_event_conf

        base = {
            "event_name": "demo",
            "quotient_admin_password": "apw",
            "inject_password": "ipw",
            "scoring_password": "spw",
            "teams": {"team1": "101"},
            "team_passwords": {"team1": "tpw"},
            "boxes_per_team": [{"name": "web01", "template": "base-ubuntu24.04", "last_octet": 10}],
            "credlist_usernames": ["admin", "user1", "user2"],
        }
        services = {"web01": ["nginx"]}
        pve_conf = build_event_conf({**base, "platform": "proxmox"}, services)
        gcp_conf = build_event_conf({**base, "platform": "gcp"}, services)
        self.assertEqual(pve_conf["box"][0]["ip"], "192.168._.10")
        self.assertEqual(gcp_conf["box"][0]["ip"], "192.168._.11")


class ClusterVolumeGcGuard(unittest.TestCase):
    """Orphan volume GC must check cluster-wide QEMU+LXC occupancy before deleting volumes."""

    def test_lxc_or_sibling_node_holder_blocks_volume_gc(self):
        from infra import ownership
        from infra.ownership import Refusal

        def fake_api(method, path, **kw):
            if path == "/nodes/pve-a/qemu":
                return {"data": []}
            if path == "/cluster/resources":
                return {"data": [{"vmid": 1050, "type": "lxc", "node": "pve-b", "name": "ct"}]}
            raise AssertionError(f"unexpected API call: {method} {path}")

        with mock.patch.object(ownership, "proxmox_api", side_effect=fake_api), \
                mock.patch("infra.client.node_routes_active", return_value=False), \
                mock.patch.object(ownership, "gc_orphan_volumes") as gc_mock:
            with self.assertRaises(Refusal):
                ownership.destroy_vm_if_exists(
                    "pve-a", 1050, expect_tags={"tezcatlipoca", "comp-demo", "run-12345678"}
                )
        gc_mock.assert_not_called()

    def test_cluster_lookup_failure_fails_closed(self):
        from infra import ownership

        def fake_api(method, path, **kw):
            if path == "/nodes/pve-a/qemu":
                return {"data": []}
            raise RuntimeError("cluster api down")

        with mock.patch.object(ownership, "proxmox_api", side_effect=fake_api), \
                mock.patch("infra.client.node_routes_active", return_value=False), \
                mock.patch.object(ownership, "gc_orphan_volumes") as gc_mock:
            ownership.destroy_vm_if_exists("pve-a", 1050, expect_tags=None)
        gc_mock.assert_not_called()


class GcpKeptTemplateAndVpcLifecycle(unittest.TestCase):
    """GCP --teams-only keeps custom images for cross-worktree adoption while reclaiming VPC quota."""

    def test_find_kept_template_image_matches_comp_role_and_hash(self):
        from providers.gcp import image_ops, naming

        imgs = [
            {"name": "tz-demo-aaaa1111-golden-web01", "status": "READY",
             "labels": {**naming.labels("demo", "run-aaaa1111", "golden"),
                        "tezcatlipoca-m4": image_ops.hash_value("deadbeef")}},
            {"name": "tz-demo-bbbb2222-golden-web01", "status": "READY",
             "labels": {**naming.labels("demo", "run-bbbb2222", "golden"),
                        "tezcatlipoca-m4": image_ops.hash_value("cafebabe")}},
        ]
        with mock.patch.object(image_ops.compute, "images", return_value=imgs):
            hit = image_ops.find_kept_template_image(
                {"project_id": "proj"}, "demo", "golden", "cafebabe", suffix="-web01"
            )
            self.assertEqual(hit["name"], "tz-demo-bbbb2222-golden-web01")
            miss = image_ops.find_kept_template_image(
                {"project_id": "proj"}, "demo", "golden", "00000000", suffix="-web01"
            )
            self.assertIsNone(miss)

    def test_teams_only_destroy_reclaims_vpc_and_keeps_custom_images(self):
        from estate.state import EstateState
        from providers.gcp import pipeline

        deleted_images = []
        deleted_networks = []
        with tempfile.TemporaryDirectory() as tmp:
            doc = EstateState.load(Path(tmp))
            doc.absorb({"comp_name": "demo", "run_id": "run-12345678", "platform": "gcp"})
            doc.record("golden", "us-central1-a", "tz-demo-12345678-golden-web01", vmid=1150)
            doc.record("network", "", "tz-demo-12345678")
            doc.save()

            with mock.patch.object(pipeline.compute, "session", return_value={"project_id": "p"}), \
                    mock.patch.object(pipeline.compute, "instances", return_value=[]), \
                    mock.patch.object(pipeline.compute, "images", return_value=[]), \
                    mock.patch.object(pipeline.compute, "disks", return_value=[]), \
                    mock.patch.object(pipeline.compute, "network", return_value=None), \
                    mock.patch.object(pipeline.image_ops, "list_marks", return_value=[]), \
                    mock.patch.object(pipeline.image_ops, "delete_image",
                                      side_effect=lambda c, n: deleted_images.append(n)), \
                    mock.patch.object(pipeline.network_ops, "delete_network",
                                      side_effect=lambda c, n, **k: deleted_networks.append(n) or True):
                res = pipeline.destroy_estate(doc, full=False, log=lambda *a: None)
        self.assertEqual(deleted_images, [])
        self.assertEqual(len(res["kept"]), 1)
        self.assertEqual(deleted_networks, ["tz-demo-12345678"])


class PhaseOrderingAndRedLifecycle(unittest.TestCase):
    """Phase 7 fixes services before late mode pins; Phase 8 snapshots before arming/starting."""

    def test_phase7_runs_service_fixups_before_late_mode_pins(self):
        from deploy_lib.phases import final as phase7

        order = []
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp)
            (comp / "Compfile").write_text("name demo\n")
            (comp / "box_services.json").write_text(json.dumps({"web01": ["nginx"]}))
            late_cfg = comp / ".nakon-late.json"
            late_cfg.write_text(json.dumps({"machines": [{"name": "web01-team101"}]}))
            final_cfg = comp / ".nakon-final.json"
            final_cfg.write_text(json.dumps({"machines": []}))
            ctx = SimpleNamespace(
                from_phase=1,
                platform="proxmox",
                node="pve-a",
                comp_dir=comp,
                teams={"team1": {"identifier": "101", "password": "tpw"}},
                boxes=[{"name": "web01", "template": "base-ubuntu24.04"}],
                nakon_config_path=comp / "nakon-config.json",
                final_config_path=final_cfg,
                late_config_path=late_cfg,
                ssh_key="/k",
                scoring_user="ubuntu",
                scoring_ip="10.0.0.250",
                box_password="bpw",
                admin_password="apw",
                managed_targets=[],
                linux_targets=[{"vm_name": "team1-web01", "box": {"name": "web01"}}],
                tf_ctx={"scoring_engine_ip": "10.0.0.250"},
                box_creds=[("admin", "p1"), ("user1", "p2"), ("user2", "p3")],
                nakon_jobs=1,
                state={},
                save_state=lambda: None,
            )
            with mock.patch.object(phase7, "deploy_domain_configs"), \
                    mock.patch.object(phase7, "record_clean_coverage"), \
                    mock.patch("guests.service_fixup_ops.fix_services_on_boxes",
                               side_effect=lambda *a, **kw: order.append("fix_services")), \
                    mock.patch.object(phase7, "reensure_mysql_credlist_users"), \
                    mock.patch.object(phase7.tlaloc_ops, "plant_assume_breach",
                                      side_effect=lambda *a, **kw: order.append("stage_red") or {"vmid": 1660, "red_ip": "10.0.0.241"}), \
                    mock.patch.object(phase7.c3rberus_ops, "selected", return_value=False), \
                    mock.patch.object(phase7, "run_stage",
                                      side_effect=lambda *a, **kw: order.append(kw.get("label")) or SimpleNamespace(failed=[], raw={})), \
                    mock.patch.object(phase7, "record_stage"), \
                    mock.patch.object(phase7, "_wipe_trails",
                                      side_effect=lambda *a, **kw: order.append("wipe_trails")), \
                    mock.patch.object(phase7, "timed",
                                      side_effect=lambda *a, **kw: contextlib.nullcontext()):
                phase7.phase7_domains_and_final(ctx)
        self.assertEqual(order, ["fix_services", "stage_red", "late", "wipe_trails"])

    def test_phase8_takes_prepared_snapshot_before_arming_and_unpausing(self):
        from deploy_lib.phases import seed as phase8

        order = []
        with tempfile.TemporaryDirectory() as tmp:
            ctx = SimpleNamespace(
                from_phase=1,
                name="demo",
                comp_dir=Path(tmp),
                scoring_ip="10.0.0.250",
                admin_password="apw",
                scoring_password="spw",
                inject_password="ipw",
                teams={"team1": {"identifier": "101", "password": "tpw"}},
                boxes=[],
                box_creds=[],
                domain_creds=None,
                tf_ctx={"scoring_engine_ip": "10.0.0.250"},
                injects=[],
                state={"red": {"vmid": 1660, "red_ip": "10.0.0.241"}},
                save_state=lambda: None,
            )
            with mock.patch.object(phase8, "wait_for_http", return_value=True), \
                    mock.patch.object(phase8, "seed_teams",
                                      side_effect=lambda *a, **kw: order.append(("seed", kw.get("start")))), \
                    mock.patch.object(phase8, "deploy_portal",
                                      side_effect=lambda *a, **kw: order.append("portal")), \
                    mock.patch.object(phase8, "snap_prepared",
                                      side_effect=lambda *a, **kw: order.append("snap_prepared")), \
                    mock.patch("deploy_lib.phases.final.begin_red_after_delivery",
                               side_effect=lambda *a, **kw: order.append("arm_red")), \
                    mock.patch.object(phase8, "engine_paused", return_value=True), \
                    mock.patch.object(phase8, "unpause_engine",
                                      side_effect=lambda *a, **kw: order.append("unpause")), \
                    mock.patch.object(phase8, "timed",
                                      side_effect=lambda *a, **kw: contextlib.nullcontext()):
                phase8.phase8_seed(ctx)
        self.assertEqual(
            order,
            [("seed", False), "portal", "snap_prepared", "arm_red", "unpause"],
        )

    def test_freeze_and_end_pause_tlaloc_and_c3rberus(self):
        from quotient import lifecycle_ops

        paused = []
        session = SimpleNamespace(
            post=lambda *a, **kw: SimpleNamespace(status_code=200, raise_for_status=lambda: None),
            get=lambda *a, **kw: SimpleNamespace(status_code=200, text="[]", raise_for_status=lambda: None),
        )
        args = SimpleNamespace(engine_ip="10.0.0.9", scoring_password=None)
        state = {"red": {"red_ip": "10.0.0.242"}, "scoring_password": "pw"}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(lifecycle_ops, "load_state", return_value=state), \
                mock.patch.object(lifecycle_ops, "login", return_value=session), \
                mock.patch.object(lifecycle_ops, "engine_status", return_value={"running": True}), \
                mock.patch.object(lifecycle_ops.estate_state, "EstateState"), \
                mock.patch("estate.config.ssh_key_path", return_value="/k"), \
                mock.patch("red.tlaloc_ops.hold_unit",
                           side_effect=lambda *a, **kw: paused.append("tlaloc")), \
                mock.patch("red.c3rberus_ops.selected", return_value=True), \
                mock.patch("red.c3rberus_ops.end",
                           side_effect=lambda *a, **kw: paused.append("c3rberus")):
            lifecycle_ops.cmd_freeze(args, Path(tmp), pause=True)
        self.assertEqual(paused, ["tlaloc", "c3rberus"])


class ScrimAndFingerprintFixes(unittest.TestCase):
    """Blue preflight keys on (base_url, model); rule parsing preserves rule order."""

    def test_preflight_blue_models_checks_distinct_models_on_same_gateway(self):
        from scrim import blue_agent

        probed = []
        args = SimpleNamespace(
            teams=2,
            blue_base_url="https://gw.example/v1",
            blue_model="model-a",
            blue2_base_url="https://gw.example/v1",
            blue2_model="model-b",
        )
        with mock.patch.object(blue_agent, "assert_model_served",
                               side_effect=lambda u, m: probed.append((u, m))):
            blue_agent.preflight_blue_models(args)
        self.assertEqual(
            probed,
            [("https://gw.example/v1", "model-a"), ("https://gw.example/v1", "model-b")],
        )

    def test_parse_rules_preserves_iptables_order_while_deduping(self):
        from prepared.fingerprint import parse_rules

        a = parse_rules("-A RANGE-RED-FWD -s 10.200.0.0/24 -j ACCEPT\n-A RANGE-RED-FWD -j DROP\n")
        b = parse_rules("-A RANGE-RED-FWD -j DROP\n-A RANGE-RED-FWD -s 10.200.0.0/24 -j ACCEPT\n")
        self.assertNotEqual(a, b)
        self.assertEqual(
            a,
            ["-A RANGE-RED-FWD -s 10.200.0.0/24 -j ACCEPT", "-A RANGE-RED-FWD -j DROP"],
        )


if __name__ == "__main__":
    unittest.main()
