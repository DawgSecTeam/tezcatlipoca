"""GCP provider backend: naming, image resolution, the network stack, restore points,
teardown ownership verdicts and the preflight refusals — all against an in-memory
compute API (no network, no mocks of internals beyond the gapi seam)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from estate import config as estate_config
from common.constants import RED_SEGMENT_GW  # noqa: E402
from providers.gcp import (compute, image_ops, instance_ops, network_ops, naming, pipeline,
                           preflight, windows_bootstrap)
from providers.gcp.naming import LABEL_RANGE, LABEL_ROLE, LABEL_UNIT


class FakeGcp:
    """A synchronous, in-memory compute API: network/subnet/instance/image/address
    collections with label filtering on list, and operations that answer DONE."""

    def __init__(self, project="t-proj", region="us-central1", zone="us-central1-a"):
        self.project, self.region, self.zone = project, region, zone
        self.networks, self.subnets, self.instances = {}, {}, {}
        self.images, self.machine_images = {}, {}
        self.addresses, self.firewalls, self.routers, self.routes = {}, {}, {}, {}
        self.disks = {}
        self.region_quotas = {"CPUS": 200, "E2_CPUS": 200,
                              "DISKS_TOTAL_GB": 4096, "IN_USE_ADDRESSES": 8}
        self.machine_image_quota = 100
        self.calls = []

    # --- fake plumbing ---
    def _op(self):
        return {"status": "DONE", "selfLink": f"https://fake/{len(self.calls)}"}

    def _404(self, what):
        raise RuntimeError(f"GCP GET .../{what} -> 404: not found")

    def __call__(self, creds, method, path, params=None, data=None, timeout=120):
        self.calls.append((method, path, data))
        params = params or {}
        p = path.split("compute/v1/", 1)[-1]
        ours = f"projects/{self.project}/"
        if p.startswith(ours):              # our project's paths go bare (regions/…, global/…)
            p = p[len(ours):]
        if method == "GET":
            return self._get(p, params)
        if method == "DELETE":
            return self._delete(p)
        return self._post(p, data)

    def _get(self, p, params):
        if "/operations/" in p:
            return {"status": "DONE"}
        if p == "":
            return {"quotas": [{"metric": "NETWORKS", "limit": 5, "usage": 1},
                               {"metric": "IMAGES", "limit": 100, "usage": 0},
                               {"metric": "MACHINE_IMAGES", "limit": self.machine_image_quota, "usage": 0}],
                    "defaultServiceAccount": "sa@t-proj.iam.gserviceaccount.com"}
        if p == f"regions/{self.region}":
            return {"quotas": [{"metric": metric, "limit": limit, "usage": 0}
                               for metric, limit in self.region_quotas.items()]}
        if p == f"regions/{self.region}/addresses":
            return {"items": list(self.addresses.values())}
        if p == "global/images":
            items = self._labeled(list(self.images.values()), params)
            return {"items": items}
        if "/global/images/" in p or p.startswith("global/images/"):
            if "/family/" in p:
                family = p.rsplit("/", 1)[-1]
                found = [i for i in self.images.values()
                         if i.get("family") == family and i.get("status") != "DEPRECATED"]
                if not found:
                    return self._404(p)
                return sorted(found, key=lambda i: i["name"])[-1]
            name = p.rsplit("/", 1)[-1]
            return self.images.get(name) or self._404(p)
        if p == "global/machineImages":
            return {"items": list(self.machine_images.values())}
        if p == "global/networks":
            return {"items": list(self.networks.values())}
        if p.startswith("global/networks/"):
            name = p.rsplit("/", 1)[-1]
            return self.networks.get(name) or self._404(p)
        if p == f"regions/{self.region}/subnetworks":
            return {"items": list(self.subnets.values())}
        if p.startswith(f"regions/{self.region}/subnetworks/"):
            name = p.rsplit("/", 1)[-1]
            return self.subnets.get(name) or self._404(p)
        if p == f"regions/{self.region}/addresses/":
            return {"items": list(self.addresses.values())}
        if p.startswith(f"regions/{self.region}/addresses/"):
            name = p.rsplit("/", 1)[-1]
            return self.addresses.get(name) or self._404(p)
        if p == "global/firewalls":
            return {"items": list(self.firewalls.values())}
        if p == "global/routes":
            return {"items": list(self.routes.values())}
        if p.startswith("global/routes/"):
            name = p.rsplit("/", 1)[-1]
            return self.routes.get(name) or self._404(p)
        if p == f"regions/{self.region}/routers":
            return {"items": list(self.routers.values())}
        if p.startswith(f"regions/{self.region}/routers/"):
            return self.routers.get(p.rsplit("/", 1)[-1]) or self._404(p)
        if p == f"zones/{self.zone}/disks":
            return {"items": list(self.disks.values())}
        if p == f"zones/{self.zone}/instances":
            return {"items": self._labeled(list(self.instances.values()), params)}
        if p.startswith(f"zones/{self.zone}/instances/"):
            name = p.rsplit("/", 1)[-1]
            return self.instances.get(name) or self._404(p)
        if p.startswith("global/machineImages/"):
            name = p.rsplit("/", 1)[-1]
            return self.machine_images.get(name) or self._404(p)
        raise AssertionError(f"unfake'd GET {p}")

    def _post(self, p, data):
        data = data or {}
        if p == "global/networks":
            self.networks[data["name"]] = {
                **data,
                "selfLink": f"https://compute.googleapis.com/compute/v1/projects/"
                            f"{self.project}/global/networks/{data['name']}"}
            return self._op()
        if p == f"regions/{self.region}/subnetworks":
            self.subnets[data["name"]] = {
                **data,
                "selfLink": f"https://compute.googleapis.com/compute/v1/projects/"
                            f"{self.project}/regions/{self.region}/subnetworks/{data['name']}"}
            return self._op()
        if p == f"regions/{self.region}/addresses":
            self.addresses[data["name"]] = {"name": data["name"],
                                            "address": "192.0.2.10"}
            return self._op()
        if p == "global/firewalls":
            self.firewalls[data["name"]] = {"name": data["name"], **data}
            return self._op()
        if p.startswith("global/firewalls/"):     # the converge PATCH per rule
            name = p.rsplit("/", 1)[-1]
            self.firewalls[name] = {"name": name, **data}
            return self._op()
        if p == "global/routes":
            self.routes[data["name"]] = {
                "name": data["name"], "network": data.get("network"), **data,
                "selfLink": f"https://compute.googleapis.com/compute/v1/projects/"
                            f"{self.project}/global/routes/{data['name']}"}
            return self._op()
        if p == f"regions/{self.region}/routers" or p.startswith(f"regions/{self.region}/routers/"):
            name = data.get("name") or p.rsplit("/", 1)[-1]
            if p == f"regions/{self.region}/routers" and name in self.routers:
                raise RuntimeError(f"GCP POST ... -> 409: alreadyExists: {name}")
            self.routers[name] = {
                **self.routers.get(name, {}), **data, "name": name,
                "selfLink": f"https://compute.googleapis.com/compute/v1/projects/"
                            f"{self.project}/regions/{self.region}/routers/{name}"}
            return self._op()
        if p == "global/machineImages":
            instance = self.instances.get(data["sourceInstance"].rsplit("/", 1)[-1], {})
            self.machine_images[data["name"]] = {
                **data, "status": "READY", "instanceProperties": dict(instance)}
            return self._op()
        if p == "global/images":
            self.images[data["name"]] = {"name": data["name"], "labels": data.get("labels") or {},
                                         "status": "READY"}
            return self._op()
        if p.startswith(f"zones/{self.zone}/instances") and p.endswith("/start"):
            name = p.removeprefix(f"zones/{self.zone}/instances/").removesuffix("/start")
            self.instances[name]["status"] = "RUNNING"
            return self._op()
        if p.startswith(f"zones/{self.zone}/instances") and p.endswith("/stop"):
            name = p.removeprefix(f"zones/{self.zone}/instances/").removesuffix("/stop")
            self.instances[name]["status"] = "TERMINATED"
            return self._op()
        if p == f"zones/{self.zone}/instances":
            nics = []
            for index, n in enumerate(data["networkInterfaces"]):
                nic = dict(n)
                access = nic.get("accessConfigs") or []
                if access:
                    # GCE auto-assigns the ephemeral external IP when natIP is absent
                    access[0] = dict(access[0])
                    access[0].setdefault("natIP", f"34.59.10.{len(self.instances) + index + 1}")
                    nic["accessConfigs"] = access
                nics.append(nic)
            info = {"name": data["name"], "labels": data["labels"], "status": "RUNNING",
                    "machineType": data["machineType"], "metadata": data["metadata"],
                    "canIpForward": bool(data.get("canIpForward")),
                    "disks": [{"boot": True, "source": f"disk/{data['name']}"}],
                    "tags": data.get("tags") or {},
                    "networkInterfaces": nics}
            self.instances[data["name"]] = info
            return self._op()
        raise AssertionError(f"unfake'd POST {p}")

    def _delete(self, p):
        for table, marker in ((self.networks, "global/networks/"),
                              (self.subnets, "/subnetworks/"),
                              (self.addresses, "/addresses/"),
                              (self.routers, "/routers/"),
                              (self.routes, "global/routes/"),
                              (self.instances, "/instances/"),
                              (self.images, "/images/"),
                              (self.machine_images, "/machineImages/"),
                              (self.firewalls, "global/firewalls/"),
                              (self.disks, "/disks/")):
            if marker in p:
                name = p.rsplit("/", 1)[-1]
                if name in table:
                    del table[name]
                    return self._op()
                raise RuntimeError(f"DELETE -> 404: {p}")
        raise AssertionError(f"unfake'd DELETE {p}")

    def _labeled(self, items, params):
        filtr = params.get("filter")
        if not filtr:
            return items
        wanted = dict(pair.split("=", 1) for pair in filtr.split())
        out = []
        for info in items:
            labels = info.get("labels") or {}
            if all(labels.get(k.removeprefix("labels.")) == v for k, v in wanted.items()):
                out.append(info)
        return out

    # --- helper seeds ---
    def add_instance(self, name, comp, run="", role=None, unit=None, status="RUNNING"):
        self.instances[name] = {
            "name": name, "status": status,
            "machineType": "e2-custom-2-2048",
            "labels": naming.labels(comp, run, role, unit),
            "networkInterfaces": [{"networkIP": "10.0.0.1", "accessConfigs": []}]}
        return self.instances[name]

    def add_disk(self, name, users=()):
        self.disks[name] = {"name": name, "users": list(users),
                            "selfLink": f"https://compute.googleapis.com/compute/v1/projects/"
                                        f"{self.project}/zones/{self.zone}/disks/{name}"}

    def add_image(self, name, comp, run="", role=None, hash_label=None):
        self.images[name] = {"name": name, "status": "READY",
                             "labels": {**naming.labels(comp, run, role),
                                        **({image_ops.HASH_LABEL: hash_label}
                                           if hash_label else {})}}
        return self.images[name]


class GcpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / ".gcp-sa.json").write_text(json.dumps({
            "project_id": "t-proj", "private_key": "x", "client_email": "sa@t.iam"}))
        self.config = estate_config.active()
        previous = self.config.activate({
            "gcp.credentials_path": str(root / ".gcp-sa.json"),
            "gcp.zone": "us-central1-a",
            "gcp.ingress_sources": "203.0.113.7/32",
            "gcp.image_map": {
                "engine-base": {"project": "ubuntu-os-cloud", "image": "ubuntu-2404-lts-amd64"},
                "red01-base": {"project": "ubuntu-os-cloud", "image": "ubuntu-2404-lts-amd64"},
                "base-ubuntu24.04-fix": {"project": "ubuntu-os-cloud", "image": "ubuntu-2404-lts-amd64"},
            }})
        self.addCleanup(lambda: self.config.deactivate(previous))
        self.fake = FakeGcp()
        self.fake.add_image("ubuntu-2404-noble-amd64-v20261105", "", None)
        self.fake.images["ubuntu-2404-noble-amd64-v20261105"]["family"] = \
            "ubuntu-2404-lts-amd64"
        # every module that binds gapi calls the fake through ITS own binding; gapi_all
        # lives in client and resolves gapi there, so the client binding is patched too
        from providers.gcp import client as gcp_client
        for module in (compute, image_ops, instance_ops, network_ops, preflight, gcp_client):
            patcher = patch.object(module, "gapi", self.fake)
            patcher.start()
            self.addCleanup(patcher.stop)


class NamingTest(unittest.TestCase):
    def test_owned_matches_the_full_set_only(self):
        ours = {"labels": naming.labels("c1", "run-a", "engine", unit=1)}
        self.assertTrue(naming.owned(ours, "c1", "run-a"))
        self.assertTrue(naming.owned(ours, "c1", "run-a", role="engine"))
        self.assertFalse(naming.owned(ours, "c1", "run-a", role="golden"))
        self.assertFalse(naming.owned(ours, "c1", "run-b"))
        self.assertFalse(naming.owned(ours, "c2", "run-a"))
        self.assertFalse(naming.owned({}, "c1", "run-a"))

    def test_long_names_refuse_rather_than_truncate(self):
        with self.assertRaises(SystemExit):
            naming.instance_name("tz-" + "x" * 60, "team1-web01")


class ResolveBaseTest(GcpBase):
    def test_missing_entry_refuses_by_template_name(self):
        with self.assertRaises(SystemExit) as caught:
            image_ops.resolve_base({}, "base-centos8-fix")
        self.assertIn("base-centos8-fix", str(caught.exception))
        self.assertIn("gcp.image_map", str(caught.exception))

    def test_family_resolves_to_newest_live_image(self):
        self.fake.add_image("ubuntu-2404-lts-amd64-and-more-v20261101", "", None)  # older
        self.fake.images["ubuntu-2404-lts-amd64-and-more-v20261101"] = {
            "name": "ubuntu-2404-lts-amd64-and-more-v20261101", "status": "READY",
            "labels": {}, "family": "ubuntu-2404-lts-amd64"}
        url = image_ops.resolve_base({}, "engine-base")
        self.assertEqual(url, "projects/ubuntu-os-cloud/global/images/"
                              "ubuntu-2404-noble-amd64-v20261105")

    def test_concrete_build_name_is_used_as_is(self):
        self.fake.add_image("ubuntu-pro-2404-v20261105", "", None)
        self.config.activate({"gcp.image_map": {
            "engine-base": {"project": "ubuntu-os-cloud", "image": "ubuntu-pro-2404-v20261105"}}})
        url = image_ops.resolve_base({}, "engine-base")
        self.assertEqual(url, "projects/ubuntu-os-cloud/global/images/ubuntu-pro-2404-v20261105")


class EnsureNetworkTest(GcpBase):
    def test_creates_vpc_subnets_rule_and_records_them(self):
        document = _Document()
        net = network_ops.ensure_network(
            document, comp_name="c1", run_id="run-0e6474eb",
            team_identifiers=["101", "102"], in_path=False, red=True,
            record=lambda *_: None)
        self.assertEqual(net["vpc"], "tz-c1-0e6474eb")
        self.assertEqual(sorted(self.fake.subnets), [
            "tz-c1-0e6474eb-net-mgmt", "tz-c1-0e6474eb-net-red",
            "tz-c1-0e6474eb-net-t101", "tz-c1-0e6474eb-net-t102"])
        self.assertIn("tz-c1-0e6474eb-fw-mgmt", self.fake.firewalls)
        # red's ops rule: tlaloc stages over red01's EPHEMERAL public IP (SSH only,
        # same operator sources as the engine's mgmt rule).
        self.assertIn("tz-c1-0e6474eb-fw-red-mgmt", self.fake.firewalls)
        self.assertEqual(self.fake.firewalls["tz-c1-0e6474eb-fw-red-mgmt"]["allowed"],
                         [{"IPProtocol": "tcp", "ports": ["22"]}])
        self.assertEqual(self.fake.firewalls["tz-c1-0e6474eb-fw-red-mgmt"]["targetTags"],
                         ["tz-red01"])
        # no static reservation: the engine takes its EPHEMERAL address at create
        self.assertEqual(net["engine_public_ip"], "")
        self.assertEqual([r["name"] for r in document.resources("network")], [net["vpc"]])

    def test_idempotent_second_pass_adds_nothing(self):
        document = _Document()
        network_ops.ensure_network(document, comp_name="c1", run_id="run-0e6474eb",
                                   team_identifiers=["101"], record=lambda *_: None)
        creations = [c for c in self.fake.calls if c[0] == "POST"]
        network_ops.ensure_network(document, comp_name="c1", run_id="run-0e6474eb",
                                   team_identifiers=["101"], record=lambda *_: None)
        after = [c for c in self.fake.calls if c[0] == "POST"]
        self.assertEqual({c[1] for c in creations}, {c[1] for c in after},
                         "the second pass must not create anything new")

    def test_the_engines_red_address_may_reach_red01_for_c2_callbacks(self):
        # The callback path is box -> engine (DNAT) -> red01, and on gcp the engine SNATs
        # it to its own red address; the reply cannot return through the engine because
        # the fabric delivers subnet traffic directly. Without this allow, red01's
        # default-deny dropped every check-in (live 2026-11-29: 6/6 boxes, no channel).
        document = _Document()
        network_ops.ensure_network(document, comp_name="c1", run_id="run-0e6474eb",
                                   team_identifiers=["101", "102"], red=True,
                                   record=lambda *_: None)
        rule = self.fake.firewalls["tz-c1-0e6474eb-fw-red-to-red01"]
        self.assertEqual(rule["sourceRanges"], ["10.200.0.0/24"])
        self.assertEqual(rule["targetTags"], ["tz-red01"])

    def test_no_ingress_sources_refuses(self):
        previous = self.config.activate({"gcp.ingress_sources": ""})
        try:
            with self.assertRaises(SystemExit) as caught:
                network_ops.ensure_network(_Document(), comp_name="c1", run_id="run-x",
                                           team_identifiers=["101"],
                                           record=lambda *_: None)
            self.assertIn("gcp.ingress_sources", str(caught.exception))
        finally:
            self.config.deactivate(previous)


class EngineRouteTest(GcpBase):
    """The via-engine default is a TEAM-tag route: scored boxes (no external IPs) route
    through the engine; red01 — an ops box with its own 1:1 NAT — escapes it and rides
    the VPC's implied internet route. Scoped in, its replies left through the engine,
    whose MASQUERADE covers team subnets only, and every dial to red01's public IP
    timed out (live, gcp-acc17)."""

    def _ensure(self, teams=("101",)):
        network_ops.ensure_engine_route(
            {"project_id": self.fake.project}, "tz-c1-0e6474eb",
            "tz-c1-0e6474eb-quotient-engine",
            team_identifiers=list(teams), record=lambda *_: None)

    def test_the_via_route_carries_team_tags_and_the_wan_route_the_engine_tag(self):
        self._ensure()
        via = self.fake.routes[naming.route_name("tz-c1-0e6474eb")]
        self.assertEqual(via["tags"], ["tz-team-101"])
        wan = self.fake.routes[naming.route_wan_name("tz-c1-0e6474eb")]
        self.assertEqual(wan["tags"], ["tz-engine"])

    def test_a_changed_team_set_replaces_the_route_not_stacks_a_stale_scope(self):
        self._ensure(teams=("101",))
        posts_before = sum(1 for m, p, _ in self.fake.calls
                           if m == "POST" and p == "global/routes")
        self._ensure(teams=("101", "102"))
        via = self.fake.routes[naming.route_name("tz-c1-0e6474eb")]
        self.assertEqual(via["tags"], ["tz-team-101", "tz-team-102"])
        self.assertEqual(sum(1 for m, p, _ in self.fake.calls
                             if m == "POST" and p == "global/routes"),
                         posts_before + 1)

    def test_the_same_team_set_adopts_the_existing_route(self):
        self._ensure(teams=("101",))
        posts_before = sum(1 for m, p, _ in self.fake.calls
                           if m == "POST" and p == "global/routes")
        self._ensure(teams=("101",))
        self.assertEqual(sum(1 for m, p, _ in self.fake.calls
                             if m == "POST" and p == "global/routes"),
                         posts_before)


class _Document:
    """estate.state.EstateState against a tmp comp dir (the real document, no fake)."""

    def __init__(self, comp_dir=None):
        self._tmp = tempfile.TemporaryDirectory()
        self._root = comp_dir or Path(self._tmp.name)
        from estate import state
        self.document = state.EstateState.load(self._root)
        self.document.load = self.document.save

    # estate-state API surface used by the network/teardown ops
    def record(self, *args, **kwargs):
        self.document.record(*args, **kwargs)

    def forget(self, *args, **kwargs):
        self.document.forget(*args, **kwargs)

    def resources(self, kind=None, node=None):
        return self.document.resources(kind, node)

    def save(self):
        self.document.save()

    @property
    def data(self):
        return self.document.data

    def section(self, name):
        return self.document.section(name)


class RestorePointsTest(GcpBase):
    def _ctx(self, comp="c1", run="run-0e6474eb"):
        import types
        return types.SimpleNamespace(comp_name=comp, run_id=run)

    def test_create_stops_marks_and_restarts(self):
        self.fake.add_instance("tz-c1-0e6474eb-team1-web01", "c1", "run-0e6474eb",
                               unit=1010)
        ok = pipeline.restore_point_create(
            self._ctx(), {"vm_name": "team1-web01", "vmid": 1010}, "tz-base")
        self.assertTrue(ok)
        self.assertIn("tz-c1-0e6474eb-team1-web01-tz-base", self.fake.machine_images)
        self.assertEqual(self.fake.instances["tz-c1-0e6474eb-team1-web01"]["status"],
                         "RUNNING")
        # the machine image carries this run's labels
        marks = pipeline.restore_points_list(self._ctx(), {"vm_name": "team1-web01",
                                                           "vmid": 1010})
        self.assertEqual(marks, {"tz-base"})

    def test_missing_instance_refuses_snapshot(self):
        with self.assertRaisesRegex(RuntimeError, "does not exist"):
            pipeline.restore_point_create(
                self._ctx(), {"vm_name": "team1-web01", "vmid": 1010}, "tz-base")


class DestroyEstateTest(GcpBase):
    def _document_with_range(self, comp, run):
        doc = _Document()
        doc.document.data["identity"] = {"comp_name": comp, "run_id": run}
        for kind, name in (("team_box", "tz-c1-0e6474eb-team1-web01"),
                           ("engine", "tz-c1-0e6474eb-quotient-engine"),
                           ("engine_template", "tz-c1-0e6474eb-engine-img"),
                           ("network", "tz-c1-0e6474eb")):
            doc.record(kind, "", name)
        return doc

    def test_an_unrecorded_labeled_instance_is_swept_before_the_network_tier(self):
        # A crash between create and record leaves a live, labeled, INVISIBLE-to-the-
        # inventory machine; its subnet refuses to die while it stands, and the
        # machinery's sweep only ran after the estate step had already failed.
        comp, run = "c1", "run-0e6474eb"
        self.fake.add_instance("tz-c1-0e6474eb-loose-box", comp, run, unit=1234)
        self.fake.networks["tz-c1-0e6474eb"] = {
            "name": "tz-c1-0e6474eb",
            "selfLink": "https://compute.googleapis.com/compute/v1/projects/"
                        "t-proj/global/networks/tz-c1-0e6474eb"}
        doc = self._document_with_range(comp, run)
        lines = []
        summary = pipeline.destroy_estate(doc.document, full=True, log=lines.append)
        self.assertNotIn("tz-c1-0e6474eb-loose-box", self.fake.instances)
        self.assertTrue(any("swept instance tz-c1-0e6474eb-loose-box" in ln for ln in lines))

    def test_an_unrecorded_labeled_golden_image_is_swept_on_a_full_teardown(self):
        # The build labels every golden image; a run whose document never recorded them
        # leaked six of them past --full and the estate refused to verify clean (live
        # 2026-11-29, scrim-one-gcp).
        comp, run = "c1", "run-0e6474eb"
        from common.constants import GOLDEN_TAG
        self.fake.add_image("tz-c1-0e6474eb-golden-web01-img", comp, run, GOLDEN_TAG)
        self.fake.add_image("tz-other-run-golden-web01-img", "c1", "run-deadbeef", GOLDEN_TAG)
        doc = self._document_with_range(comp, run)
        lines = []
        pipeline.destroy_estate(doc.document, full=True, log=lines.append)
        self.assertNotIn("tz-c1-0e6474eb-golden-web01-img", self.fake.images)
        self.assertIn("tz-other-run-golden-web01-img", self.fake.images)
        self.assertTrue(any("swept image" in ln and "golden" in ln for ln in lines))

    def test_an_orphan_boot_disk_is_swept_and_an_attached_one_is_left(self):
        # A machine-image recreate leaves the previous boot disk behind under a suffixed
        # name; ownership labels (A1) gate deletion so unlabeled/foreign disks are never swept.
        comp, run = "c1", "run-0e6474eb"
        self.fake.add_disk("tz-c1-0e6474eb-quotient-engine-phzf")
        self.fake.disks["tz-c1-0e6474eb-quotient-engine-phzf"]["labels"] = naming.labels(comp, run)
        self.fake.add_disk("tz-c1-0e6474eb-unlabeled-foreign")
        self.fake.add_disk("tz-c1-0e6474eb-team1-web01", users=["some-instance"])
        self.fake.disks["tz-c1-0e6474eb-team1-web01"]["labels"] = naming.labels(comp, run)
        self.fake.add_disk("tz-other-quotient-engine")
        doc = self._document_with_range(comp, run)
        lines = []
        pipeline.destroy_estate(doc.document, full=True, log=lines.append)
        self.assertNotIn("tz-c1-0e6474eb-quotient-engine-phzf", self.fake.disks)
        self.assertIn("tz-c1-0e6474eb-unlabeled-foreign", self.fake.disks)
        self.assertIn("tz-c1-0e6474eb-team1-web01", self.fake.disks)
        self.assertIn("tz-other-quotient-engine", self.fake.disks)
        self.assertTrue(any("destroyed orphan disk" in ln for ln in lines))

    def test_standing_owned_flags_an_unattached_leftover_disk(self):
        self.fake.add_disk("tz-c1-0e6474eb-quotient-engine")
        self.fake.disks["tz-c1-0e6474eb-quotient-engine"]["labels"] = naming.labels("c1", "run-0e6474eb")
        problems = pipeline.standing_owned("c1", "run-0e6474eb")
        self.assertTrue(any("still carries this run's labels" in p for p in problems))

    def test_a_network_delete_sweeps_this_runs_firewalls_first(self):
        # GCP refuses to delete a network a firewall still references (live, gcp-acc's
        # teardown stalled on fw-fw-t101-to-engine with everything else already gone).
        vpc = "tz-c1-0e6474eb"
        self.fake.networks[vpc] = {
            "name": vpc,
            "description": "tezcatlipoca run-0e6474eb",
            "selfLink": "https://compute.googleapis.com/compute/v1/projects/"
                        "t-proj/global/networks/" + vpc}
        link = ("https://compute.googleapis.com/compute/v1/projects/"
                "t-proj/global/firewalls/")
        self.fake.firewalls[vpc + "-fw-t101"] = {"name": vpc + "-fw-t101",
                                                "network": self.fake.networks[vpc]["selfLink"],
                                                "selfLink": link + vpc + "-fw-t101"}
        self.fake.firewalls[vpc + "-fw-red-mgmt"] = {"name": vpc + "-fw-red-mgmt",
                                                   "network": self.fake.networks[vpc]["selfLink"],
                                                   "selfLink": link + vpc + "-fw-red-mgmt"}
        self.fake.firewalls["someone-else-fw"] = {"name": "someone-else-fw",
                                                 "selfLink": link + "someone-else-fw"}
        foreign = vpc + "-fw-foreign"
        self.fake.firewalls[foreign] = {"name": foreign, "selfLink": link + foreign,
                                        "network": "projects/t-proj/global/networks/other"}
        deletions = []
        ok = network_ops.delete_network(
            {"project_id": self.fake.project}, vpc, run_id="run-0e6474eb",
            log=deletions.append)
        self.assertTrue(ok)
        self.assertNotIn(vpc + "-fw-t101", self.fake.firewalls)
        self.assertNotIn(vpc + "-fw-red-mgmt", self.fake.firewalls)
        self.assertIn("someone-else-fw", self.fake.firewalls)
        self.assertIn(foreign, self.fake.firewalls)
        self.assertTrue(deletions[0].strip().endswith("destroyed firewall " + vpc + "-fw-t101"))

    def test_owned_resources_die_and_the_network_lasts_till_last(self):
        comp, run = "c1", "run-0e6474eb"
        self.fake.add_instance("tz-c1-0e6474eb-team1-web01", comp, run, unit=1010)
        self.fake.add_instance("tz-c1-0e6474eb-quotient-engine", comp, run, unit=1000)
        self.fake.add_image("tz-c1-0e6474eb-engine-img", comp, run, "engine-template")
        self.fake.networks["tz-c1-0e6474eb"] = {
            "name": "tz-c1-0e6474eb",
            "selfLink": "https://compute.googleapis.com/compute/v1/projects/"
                        "t-proj/global/networks/tz-c1-0e6474eb"}
        doc = self._document_with_range(comp, run)
        summary = pipeline.destroy_estate(doc.document, full=True,
                                          log=lambda *_: None)
        self.assertEqual(summary["destroyed"] and sorted(r["name"] for r in summary["destroyed"]),
                         ["tz-c1-0e6474eb", "tz-c1-0e6474eb-engine-img",
                          "tz-c1-0e6474eb-quotient-engine",
                          "tz-c1-0e6474eb-team1-web01"])
        self.assertEqual(summary["refused"], [])

    def test_foreign_labeled_resources_are_refused_never_deleted(self):
        comp, run = "c1", "run-0e6474eb"
        self.fake.add_instance("tz-c1-0e6474eb-team1-web01", comp, "run-other", unit=1010)
        doc = _Document()
        doc.document.data["identity"] = {"comp_name": comp, "run_id": run}
        doc.record("team_box", "", "tz-c1-0e6474eb-team1-web01")
        summary = pipeline.destroy_estate(doc.document, full=True, log=lambda *_: None)
        self.assertEqual(len(summary["refused"]), 1)
        self.assertIn("not this run's", summary["refused"][0]["reason"])
        self.assertIn("tz-c1-0e6474eb-team1-web01", self.fake.instances)

    def test_teams_only_keeps_templates(self):
        comp, run = "c1", "run-0e6474eb"
        self.fake.add_image("tz-c1-0e6474eb-engine-img", comp, run, "engine-template")
        self.fake.add_instance("tz-c1-0e6474eb-team1-web01", comp, run, unit=1010)
        doc = self._document_with_range(comp, run)
        summary = pipeline.destroy_estate(doc.document, full=False, log=lambda *_: None)
        # kept, with a reason — teardown's step reads `r['reason']` off every entry, so a
        # bare row fails the whole estate step with KeyError (live 2026-11-29).
        self.assertEqual([r["kind"] for r in summary["kept"]], ["engine_template"])
        self.assertTrue(all(r.get("reason") for r in summary["kept"]), summary["kept"])
        self.assertEqual(summary["skipped"], [])
        self.assertIn("tz-c1-0e6474eb-engine-img", self.fake.images)


class LiveUnitsTest(GcpBase):
    def test_unit_labels_are_the_liveness_proof(self):
        self.fake.add_instance("a", "c1", "run-x", unit=1010)
        self.fake.add_instance("b", "c1", "run-x", unit=1020)
        self.fake.instances["b"]["labels"][LABEL_UNIT] = "not-a-number"
        self.assertEqual(pipeline.live_unit_numbers(), {1010})


class PreflightTest(GcpBase):
    def _ctx(self, boxes, teams, comp="c1"):
        import types
        return types.SimpleNamespace(
            comp_name=comp, comp_dir=Path(self.tmp.name), boxes=boxes, teams=teams,
            placement=None, previous_state={"run_id": ""},
            all_targets=[{"box": b} for b in boxes])

    def test_matrix_refuses_inpath_and_unmanaged_admits_windows(self):
        boxes = [
            {"name": "w1", "template": "Windows-Server", "cpu": 2, "memory_mb": 2048},
            {"name": "f1", "template": "pfsense", "cpu": 1, "memory_mb": 512,
             "in_path": True},
            {"name": "u1", "template": "appliance", "cpu": 1, "memory_mb": 512,
             "unmanaged": True},
            {"name": "ok", "template": "base-ubuntu24.04-fix", "cpu": 1, "memory_mb": 1024},
        ]
        with self.assertRaises(SystemExit) as caught:
            preflight.run_capacity_preflight(self._ctx(boxes, {"team1": {"identifier": 101}}),
                                             Path(self.tmp.name), from_phase=1)
        text = str(caught.exception)
        # Windows rides the startup-script boot channel — a windows box alone is not
        # a matrix refusal (only the appliance tiers are).
        self.assertNotIn("w1", text)
        self.assertIn("f1", text)
        self.assertIn("u1", text)
        self.assertNotIn("'ok'", text)

    def test_a_windows_only_lineup_passes_the_gates(self):
        boxes = [{"name": "win01", "template": "Windows-Server", "cpu": 2,
                  "memory_mb": 2048}]
        self.fake.add_image("windows-2022-v20261105", "", None)
        self.fake.images["windows-2022-v20261105"]["family"] = "windows-2022"
        self.config.activate({"gcp.image_map": {
            **self.config.get("gcp.image_map"),
            "Windows-Server": {"project": "windows-cloud", "image": "windows-2022"}}})
        (Path(self.tmp.name) / "Compfile").write_text("name c1\nremote_access 0\n")
        preflight.run_capacity_preflight(self._ctx(boxes, {"team1": {"identifier": 101}}),
                                         Path(self.tmp.name), from_phase=1)

    def test_leftover_range_of_this_comp_refuses(self):
        # A6: disjoint concurrent run_ids coexist, but an instance with no run label or
        # colliding with our VPC prefix is refused.
        boxes = [{"name": "web01", "template": "base-ubuntu24.04-fix", "cpu": 1,
                  "memory_mb": 1024}]
        self.fake.add_instance("tz-c1-0e6474eb-team1-web01", "c1", "", unit=1010)
        with self.assertRaises(SystemExit) as caught:
            preflight.run_capacity_preflight(self._ctx(boxes, {"team1": {"identifier": 101}}),
                                             Path(self.tmp.name), from_phase=1)
        self.assertIn("colliding gcp resource standing", str(caught.exception))

    def test_nic_ceiling_refuses_oversized_ranges(self):
        boxes = [{"name": "web01", "template": "base-ubuntu24.04-fix", "cpu": 1,
                  "memory_mb": 1024}]
        teams = {f"team{i}": {"identifier": 100 + i} for i in range(1, 9)}
        with self.assertRaises(SystemExit) as caught:
            preflight.run_capacity_preflight(self._ctx(boxes, teams),
                                             Path(self.tmp.name), from_phase=1)
        self.assertIn("gcp.max_engine_nics", str(caught.exception))

    def test_four_vcpu_engine_refuses_five_nics_even_with_a_higher_config_limit(self):
        self.config.activate({"gcp.max_engine_nics": 8})
        teams = {f"team{i}": {"identifier": 100 + i} for i in range(1, 4)}
        with self.assertRaisesRegex(SystemExit, "needs 5 network interfaces"):
            preflight._nic_gate(self._ctx([], teams))

    def test_machine_image_quota_counts_targets_before_roster_enumeration(self):
        self.fake.machine_image_quota = 3
        ctx = self._ctx(self._mixed_lineup()[:1], {"team1": {"identifier": 101}})
        ctx.all_targets = []
        with self.assertRaisesRegex(SystemExit, "MACHINE_IMAGES"):
            preflight._quota_gate({}, ctx)

    def _mixed_lineup(self):
        # scrim-one-gcp's box sizes: 13 vCPUs across six boxes.
        return [{"name": "dc01", "template": "base-ubuntu24.04-fix", "cpu": 4,
                 "memory_mb": 6144},
                {"name": "win02", "template": "base-ubuntu24.04-fix", "cpu": 4,
                 "memory_mb": 6144},
                {"name": "web01", "template": "base-ubuntu24.04-fix", "cpu": 1,
                 "memory_mb": 2048},
                {"name": "mail01", "template": "base-ubuntu24.04-fix", "cpu": 1,
                 "memory_mb": 2048},
                {"name": "db01", "template": "base-ubuntu24.04-fix", "cpu": 1,
                 "memory_mb": 2048},
                {"name": "splunk01", "template": "base-ubuntu24.04-fix", "cpu": 2,
                 "memory_mb": 4096}]

    def test_e2_family_quota_is_checked_at_the_peak_not_the_conservative_sum(self):
        # The regional CPUS count (33 here) over-counts transient builds; the e2 family
        # quota that creation actually bills against only hits 21 (13 boxes + engine 4 +
        # red01 4). A 24-vCPU project must pass, or a real lineup is refused for nothing.
        self.fake.region_quotas["E2_CPUS"] = 24
        (Path(self.tmp.name) / "Compfile").write_text("name c1\nremote_access 0\n")
        preflight.run_capacity_preflight(
            self._ctx(self._mixed_lineup(), {"team1": {"identifier": 101}}),
            Path(self.tmp.name), from_phase=1)

    def test_e2_family_quota_refuses_when_the_peak_exceeds_it(self):
        self.fake.region_quotas["E2_CPUS"] = 20
        (Path(self.tmp.name) / "Compfile").write_text("name c1\nremote_access 0\n")
        with self.assertRaises(SystemExit) as caught:
            preflight.run_capacity_preflight(
                self._ctx(self._mixed_lineup(), {"team1": {"identifier": 101}}),
                Path(self.tmp.name), from_phase=1)
        self.assertIn("E2_CPUS", str(caught.exception))
        self.assertIn("21", str(caught.exception))


if __name__ == "__main__":
    unittest.main()


class HashLabelTest(GcpBase):
    def test_a_64_char_digest_stamps_within_the_63_char_label_cap(self):
        import hashlib
        digest = hashlib.sha256(b"engine").hexdigest()
        self.assertEqual(len(digest), 64)
        image_ops.create_from_instance(
            {}, "tz-c1-0e6474eb-engine-img",
            {"disks": [{"boot": True, "source": "disk/x"}]},
            {"tz-comp": "c1", image_ops.HASH_LABEL: digest})
        stored = self.fake.images["tz-c1-0e6474eb-engine-img"]["labels"][image_ops.HASH_LABEL]
        self.assertEqual(len(stored), 63)
        self.assertEqual(stored, image_ops.hash_value(digest))
        # the reuse compare goes through the same clamp, so stamps match expectations
        self.assertEqual(image_ops.image_hash(self.fake.images["tz-c1-0e6474eb-engine-img"]),
                         image_ops.hash_value(digest))


class ReclaimOursRefuseOthersTest(GcpBase):
    def _ctx(self, comp="c1", run="run-x", prior=None):
        import types
        return types.SimpleNamespace(
            comp_name=comp, comp_dir=Path(self.tmp.name), run_id=run,
            previous_state=prior if prior is not None else {"run_id": run},
            boxes=[], teams={"team1": {"identifier": 101}}, placement=None,
            all_targets=[])

    def test_reclaim_sweeps_this_runs_instances_and_leaves_others(self):
        import types
        self.fake.add_instance("tz-c1-abc123-mine", "c1", "run-abc123", role="golden-build", unit=1010)
        self.fake.add_instance("tz-c1-other12d-theirs", "c1", "run-other12d", unit=1020)
        ctx = types.SimpleNamespace(comp_name="c1", run_id="run-abc123")
        pipeline.reclaim_interrupted(ctx)
        self.assertNotIn("tz-c1-abc123-mine", self.fake.instances)
        self.assertIn("tz-c1-other12d-theirs", self.fake.instances)

    def test_fresh_deploy_refuses_a_standing_range_of_its_own(self):
        ctx = self._ctx(run="run-abc123")
        name = "tz-c1-abc123-quotient-engine"
        self.fake.add_instance(name, "c1", "run-abc123", role="engine")
        with self.assertRaisesRegex(SystemExit, "resume or explicitly destroy"):
            preflight._leftover_gate({}, ctx)
        with self.assertRaisesRegex(RuntimeError, "deployed GCP instance"):
            pipeline.reclaim_interrupted(ctx)
        self.assertIn(name, self.fake.instances)

    def test_the_leftover_gate_reads_the_persisted_run_id(self):
        boxes = [{"name": "web01", "template": "base-ubuntu24.04-fix", "cpu": 1,
                  "memory_mb": 1024}]
        (Path(self.tmp.name) / "Compfile").write_text("name c1\nremote_access 0\n")
        # our own crash leftover (state's run id), another comp's machine standing
        self.fake.add_instance("tz-c1-abc123-mine", "c1", "run-abc123", role="golden-build", unit=1010)
        self.fake.add_instance("tz-c2-42424-a-live", "c2", "run-00042424", unit=1030)
        # run_capacity_preflight gates BEFORE the mint: ctx.run_id is empty, the
        # persisted previous_state carries it
        self.assertEqual(
            preflight._leftover_gate({}, self._ctx(run="", prior={"run_id": "run-abc123"})),
            ["instance tz-c1-abc123-mine (run abc123)"])

    def test_the_leftover_gate_refuses_a_standing_range_of_another_run(self):
        # A6: disjoint concurrent run_ids of the same competition coexist cleanly on GCP.
        self.fake.add_instance("tz-c1-abcd1234-live", "c1", "run-abcd1234", unit=1030)
        self.assertEqual(preflight._leftover_gate({}, self._ctx(run="run-9999")), [])


class CreateEngineTest(GcpBase):
    def test_engine_create_takes_nic_order_and_records_the_ephemeral_public_ip(self):
        doc = _Document()
        import types

        def save_state():
            doc.save()

        ctx = types.SimpleNamespace(
            comp_name="c1", run_id="run-0e6474eb", comp_dir=Path(self.tmp.name),
            placement=None, boxes=[], teams={"team1": {"identifier": 101}},
            engine_vmid=1000, engine_mgmt_ip="", state={},
            document=lambda: doc, save_state=save_state)
        pipeline.create_estate(ctx)
        engine = "tz-c1-0e6474eb-quotient-engine"
        info = self.fake.instances[engine]
        nics = info["networkInterfaces"]
        # NIC order is create order: mgmt (ephemeral public), team interface (.2 — the
        # VCP owns .1), red interface (.2)
        self.assertEqual(len(nics), 3)
        self.assertEqual(nics[0]["networkIP"], network_ops.MGMT_ENGINE_IP)
        self.assertTrue(nics[0]["accessConfigs"][0].get("natIP"))
        self.assertEqual(nics[1]["networkIP"], "192.168.101.2")
        self.assertEqual(nics[2]["networkIP"], "10.200.0.2")
        # the range's router: forwarding enabled, and the VPC default route lands here
        self.assertTrue(info["canIpForward"])
        route = self.fake.routes[f"tz-c1-0e6474eb-route-engine"]
        self.assertEqual(route["destRange"], "0.0.0.0/0")
        self.assertEqual(route["priority"], 900)
        self.assertIn("tz-c1-0e6474eb-quotient-engine", route["nextHopInstance"])
        # ... while the ENGINE'S OWN egress rides a higher-priority TAGGED WAN route
        # (next-hop instances are NOT exempt from their own routes)
        wan = self.fake.routes[f"tz-c1-0e6474eb-route-engine-wan"]
        self.assertEqual(wan["priority"], 800)
        self.assertEqual(wan["tags"], ["tz-engine"])
        self.assertIn("default-internet-gateway", wan["nextHopGateway"])
        # the realized ephemeral address is the run's recorded mgmt identity
        self.assertEqual(ctx.engine_mgmt_ip, nics[0]["accessConfigs"][0]["natIP"])
        self.assertEqual(doc.document.data["identity"]["engine_mgmt_ip"],
                         ctx.engine_mgmt_ip)
        self.assertIn(engine, [r["name"] for r in doc.resources("engine")])


class Red01UserDataTest(GcpBase):
    def test_team_and_transit_nets_route_via_the_red_segment(self):
        # DHCP leaves red01 with no route for nets it does not sit on: without this
        # pair the seed's dials left through the mgmt NIC (src 10.224.0.20) and
        # fw-red-to-t<id> refused every one (live, gcp-acc19).
        data = pipeline._red01_user_data("KEY pub")
        self.assertIn("to: 192.168.0.0/16", data)
        self.assertIn("to: 172.31.0.0/16", data)
        self.assertEqual(data.count(f"via: {RED_SEGMENT_GW}"), 2)
        self.assertIn("netplan, apply", data)
        # a real sudoers rule — `ALL:(ALL)` is a parse error cloud-init copies verbatim
        self.assertIn("sudo: ALL=(ALL) NOPASSWD:ALL", data)
        # the fabric's second NIC must not gate the guest's boot (a stop/start hung it)
        self.assertIn("optional: true", data)
        # the red-segment address arrives via DHCP (this file takes the NIC over from the
        # image's wildcard); the routes point at the SUBNET gateway — the engine detour for
        # red01's team traffic is a VPC nextHopInstance route, because a guest cannot use a
        # peer as an on-link next hop
        self.assertIn("dhcp4: true", data)
        self.assertNotIn("on-link: true", data)
        # netplan 1.1.2 ignores `optional:`; the drop-in is what keeps wait-online off ens5
        self.assertIn("10-netplan-ens5.network.d/override.conf", data)
        self.assertIn("RequiredForOnline=no", data)
        # the stock image bakes none of tlaloc's deps (the seed died on paramiko)
        self.assertIn("python3-paramiko", data)
        self.assertIn("python3-requests", data)


class TeamAddressTest(unittest.TestCase):
    def test_netplan_writes_the_platform_anchor(self):
        from estate.engine_setup import netplan_yaml
        gcp = netplan_yaml(["101"], red_segment={"subnet": "10.200.0.0/24",
                                                 "gw": "10.200.0.2"}, platform="gcp")
        # GCE leaves the box's NIC without an on-link route to its own subnet
        # (VPC routes cross subnets on the fabric), so the engine writes /32s
        # plus explicit per-subnet routes via itself.
        self.assertIn('192.168.101.2/32', gcp)
        self.assertIn('10.200.0.2/32', gcp)
        self.assertIn('to: 192.168.101.0/24', gcp)
        self.assertIn('via: 192.168.101.1', gcp)
        self.assertIn('to: 10.200.0.0/24', gcp)
        self.assertIn('via: 10.200.0.1', gcp)
        # GCE exposes no MACs: the pin is the interface NAME, ens5+ in create order
        self.assertRegex(gcp, r"(?m)^    ens5:")
        self.assertFalse(gcp.count("macaddress"))
        pve = netplan_yaml(["101"])
        self.assertIn('192.168.101.1/24', pve)
        self.assertIn("ens19:", pve)

    def test_red_dnat_targets_follow_the_platform_anchor(self):
        from red import red01_ops
        self.assertIn("192.168.101.1",
                      red01_ops.dnat_destinations(["101"]))
        self.assertIn("192.168.101.2",
                      red01_ops.dnat_destinations(["101"], platform="gcp"))


class WindowsBootChannelTest(unittest.TestCase):
    def test_startup_script_carries_the_proxmox_bootstrap_contract(self):
        script = pipeline.windows_startup_script(("Web-Scripting-Tools",), "S3cretPW")
        self.assertIn('net user Administrator "S3cretPW"', script)
        # defender: the uninstall AND the realtime scanners (they quarantine red's
        # payloads on sight even while the uninstall pends a restart)
        self.assertIn("Uninstall-WindowsFeature -Name Windows-Defender", script)
        self.assertIn("DisableRealtimeMonitoring", script)
        self.assertIn("sc.exe config WinDefend start= disabled", script)
        # RDP: the scored 3389 dial and every blue admin's mstsc
        self.assertIn("fDenyTSConnections -Value 0", script)
        self.assertIn("RemoteDesktop-UserMode-In-TCP", script)
        # firewall profiles on BEFORE the sshd rule lands
        self.assertLess(script.index("Set-NetFirewallProfile"),
                        script.index("New-NetFirewallRule"))
        # the marker is written before, and only when nothing pends a restart
        self.assertLess(script.rindex("Restart-Computer"), script.index("New-Item $marker"))
        # the feature block retries the transient sharing violation and reads RestartNeeded
        self.assertIn("0x80070020", script)
        self.assertIn("RestartNeeded", script)
        # The metadata header is `Metadata-Flavor` (hyphen). The old `MetadataFlavor`
        # spelling got 403, so no user/key was created while sshd still came up and the
        # marker was written — a box that answered the banner and refused every key.
        self.assertIn("'Metadata-Flavor' = 'Google'", script)
        self.assertNotIn("MetadataFlavor", script)
        self.assertIn("ssh-keys metadata unavailable", script)
        # A failed key sync must abort before the marker, or the next boot's guard
        # suppresses the retry.
        self.assertIn("ssh-key sync failed", script)
        self.assertIn("BUILTIN\\Administrators", script)

    def test_startup_script_without_features_never_installs_or_reboots(self):
        script = pipeline.windows_startup_script((), "pw")
        self.assertNotIn("Install-WindowsFeature", script)
        self.assertNotIn("Restart-Computer", script)
        # the old empty-features shape emitted `if () {} else {}` — a PowerShell PARSE
        # error that left the whole script (password, sshd, marker) unrun
        self.assertNotIn("if ()", script)
        self.assertIn("if (Test-Path $marker)", script)

    def test_bootstrap_waits_for_the_marker_through_the_gateway(self):
        # The wait rides the engine gateway: team boxes carry no external IP on gcp and
        # no firewall rule admits the operator to a team tag — the old direct-socket
        # probe could never leave the driver host.
        import subprocess
        import types
        calls = []

        def fake_probe(ctx, ip, cmd, timeout=60, user="ubuntu"):
            calls.append((ip, cmd, user))
            r = subprocess.CompletedProcess([], 0)
            r.returncode = 0
            return r

        ctx = types.SimpleNamespace(
            tf_ctx={"scoring_engine_ip": "34.1.1.1", "ssh_key_path": "k",
                    "vm_username": "op", "box_username": "boxuser"})
        with patch("time.sleep", lambda *_: None), \
             patch("common.ssh_ops.ssh_via_gateway", fake_probe), \
             patch.object(windows_bootstrap, "BOOTSTRAP_STABLE_S", 0):
            result = pipeline.windows_bootstrap(
                ctx, {"ip": "192.168.101.50", "vmid": 1010}, timeout=60)
        self.assertTrue(result["ok"])
        self.assertEqual(calls[0][0], "192.168.101.50")
        self.assertIn("bootstrap.done", calls[0][1])
        self.assertEqual(calls[0][2], "boxuser")

    def test_a_silent_sysprep_hop_is_not_a_failure(self):
        # A fresh clone's sshd accepts the TCP hop and then says nothing while specialize
        # runs, so ssh raises TimeoutExpired — the wait's own subject, not a deploy failure
        # (live 2026-11-29, scrim-one-gcp team1-win02).
        import subprocess
        import types
        hops = []

        def fake_probe(ctx, ip, cmd, timeout=60, user="ubuntu"):
            hops.append(ip)
            if len(hops) == 1:
                raise subprocess.TimeoutExpired(cmd, timeout)
            r = subprocess.CompletedProcess([], 0)
            r.returncode = 0
            return r

        ctx = types.SimpleNamespace(tf_ctx={"scoring_engine_ip": "34.1.1.1",
                                            "ssh_key_path": "k", "vm_username": "op",
                                            "box_username": "boxuser"})
        with patch("time.sleep", lambda *_: None), \
             patch("common.ssh_ops.ssh_via_gateway", fake_probe), \
             patch.object(windows_bootstrap, "BOOTSTRAP_STABLE_S", 0):
            result = pipeline.windows_bootstrap(ctx, {"ip": "192.168.101.50", "vmid": 1010},
                                                timeout=60)
        self.assertTrue(result["ok"])
        self.assertEqual(len(hops), 3, "one silent hop, then the two marker sightings")

    def test_bootstrap_raises_when_the_marker_never_lands(self):
        import subprocess
        import types

        def fake_probe(ctx, ip, cmd, timeout=60, user="ubuntu"):
            r = subprocess.CompletedProcess([], 1)
            r.returncode = 1
            return r

        ctx = types.SimpleNamespace(tf_ctx={"scoring_engine_ip": "34.1.1.1",
                                            "ssh_key_path": "k", "vm_username": "op",
                                            "box_username": "boxuser"})
        with patch("time.sleep", lambda *_: None), \
             patch("common.ssh_ops.ssh_via_gateway", fake_probe):
            with self.assertRaises(RuntimeError) as caught:
                pipeline.windows_bootstrap(
                    ctx, {"ip": "192.168.101.50", "vmid": 1010}, timeout=0)
        self.assertIn("bootstrap", str(caught.exception))


class ConvergeRuleTest(GcpBase):
    def _ensure(self):
        document = _Document()
        return network_ops.ensure_network(document, comp_name="c1", run_id="run-0e6474eb",
                                          team_identifiers=["101"], red=True,
                                          record=lambda *_: None)

    def test_the_api_url_shape_of_the_network_is_not_drift(self):
        self._ensure()
        # The API returns firewall.network as the FULL url where the profile carries
        # the short project path; equality against it PATCHed every rule on every
        # ensure_network pass (two per deploy).
        for fw in self.fake.firewalls.values():
            fw["network"] = (f"https://www.googleapis.com/compute/v1/"
                             f"projects/{self.fake.project}/{fw['network']}")
        before = len(self.fake.calls)
        self._ensure()
        # the router's NAT PATCH is the adopt path on every pass; only FIREWALL
        # patches would mean the url shape read as drift
        self.assertEqual(
            [c for c in self.fake.calls[before:]
             if c[0] == "PATCH" and "firewalls" in c[1]], [])

    def test_a_real_drift_is_patched_into_line(self):
        self._ensure()
        self.fake.firewalls["tz-c1-0e6474eb-fw-t101"]["sourceRanges"] = ["10.9.9.9/32"]
        before = len(self.fake.calls)
        self._ensure()
        patches = [c for c in self.fake.calls[before:]
                   if c[0] == "PATCH" and "firewalls" in c[1]]
        self.assertEqual([c[1] for c in patches],
                         ["global/firewalls/tz-c1-0e6474eb-fw-t101"])
        self.assertEqual(patches[0][2]["sourceRanges"], ["192.168.101.0/24"])


class ServiceAccountTest(GcpBase):
    def test_create_does_not_inherit_the_projects_default_service_account(self):
        creds = {"client_email": "sa@t-proj.iam.gserviceaccount.com", "project_id": "t-proj"}
        instance_ops.create(creds, "i1", image="projects/x/global/images/y",
                            machine="e2-custom-1-1024", nics=[], labels={}, meta={})
        post = next(c for c in self.fake.calls
                    if c[0] == "POST" and c[1] == "zones/us-central1-a/instances")
        self.assertEqual(post[2]["serviceAccounts"], [])

    def test_only_windows_bootstrap_gets_the_configured_guest_account(self):
        account = "windows-guest@t-proj.iam.gserviceaccount.com"
        self.config.activate({"gcp.windows_service_account": account})
        creds = {"client_email": "sa@t-proj.iam.gserviceaccount.com", "project_id": "t-proj"}
        instance_ops.create(creds, "windows", image="image", machine="e2-custom-2-2048",
                            nics=[], labels={}, meta=instance_ops.metadata(windows_startup_ps1="script"))
        post = next(c[2] for c in self.fake.calls
                    if c[:2] == ("POST", "zones/us-central1-a/instances"))
        self.assertEqual(post["serviceAccounts"][0]["email"], account)

    def test_the_guest_scope_is_least_privilege_by_default(self):
        # F-088: the old body attached the maximal cloud-platform scope unconditionally.
        account = "windows-guest@t-proj.iam.gserviceaccount.com"
        self.config.activate({"gcp.windows_service_account": account})
        creds = {"client_email": "sa@t-proj.iam.gserviceaccount.com", "project_id": "t-proj"}
        instance_ops.create(creds, "windows", image="image", machine="e2-custom-2-2048",
                            nics=[], labels={}, meta=instance_ops.metadata(windows_startup_ps1="script"))
        post = next(c[2] for c in self.fake.calls
                    if c[:2] == ("POST", "zones/us-central1-a/instances"))
        self.assertEqual(post["serviceAccounts"][0]["scopes"],
                         [instance_ops.DEFAULT_GUEST_SCOPE])
        self.assertNotIn(instance_ops.CLOUD_PLATFORM_SCOPE,
                         post["serviceAccounts"][0]["scopes"])

    def test_a_profile_can_explicitly_opt_into_the_maximal_scope(self):
        self.config.activate({
            "gcp.windows_service_account": "windows-guest@t-proj.iam.gserviceaccount.com",
            "gcp.windows_service_account_scopes": instance_ops.CLOUD_PLATFORM_SCOPE})
        creds = {"client_email": "sa@t-proj.iam.gserviceaccount.com", "project_id": "t-proj"}
        instance_ops.create(creds, "windows", image="image", machine="e2-custom-2-2048",
                            nics=[], labels={}, meta=instance_ops.metadata(windows_startup_ps1="script"))
        post = next(c[2] for c in self.fake.calls
                    if c[:2] == ("POST", "zones/us-central1-a/instances"))
        self.assertEqual(post["serviceAccounts"][0]["scopes"],
                         [instance_ops.CLOUD_PLATFORM_SCOPE])

    def test_create_refuses_the_projects_default_guest_account(self):
        default = "default@t-proj.iam.gserviceaccount.com"
        self.config.activate({"gcp.windows_service_account": default})
        creds = {"client_email": "sa@t-proj.iam.gserviceaccount.com", "project_id": "t-proj"}
        with patch.object(compute, "default_service_account", return_value=default):
            with self.assertRaises(RuntimeError):
                instance_ops.create(
                    creds, "windows", image="image", machine="e2-custom-2-2048",
                    nics=[], labels={},
                    meta=instance_ops.metadata(windows_startup_ps1="script"))

    def _windows_image_setup(self):
        self.fake.add_image("windows-2022-v20261105", "", None)
        self.fake.images["windows-2022-v20261105"]["family"] = "windows-2022"
        self.config.activate({"gcp.image_map": {
            **self.config.get("gcp.image_map"),
            "Windows-Server": {"project": "windows-cloud", "image": "windows-2022"}}})

    def test_preflight_refuses_the_default_guest_sa_and_names_the_expected_iam(self):
        import types
        account = "default@t-proj.iam.gserviceaccount.com"
        self.config.activate({"gcp.windows_service_account": account})
        self._windows_image_setup()
        ctx = types.SimpleNamespace(
            boxes=[{"name": "win01", "template": "Windows-Server"}])
        creds = {"client_email": "sa@t-proj.iam.gserviceaccount.com",
                 "project_id": "t-proj"}
        with patch.object(compute, "default_service_account", return_value=account):
            with self.assertRaises(SystemExit) as caught:
                preflight._image_map_gate(creds, ctx)
        text = str(caught.exception)
        self.assertIn("default service account", text)
        self.assertIn("roles/logging.logWriter", text)

    def test_preflight_warns_loudly_on_the_maximal_guest_scope(self):
        import contextlib
        import io
        import types
        self.config.activate({
            "gcp.windows_service_account": "windows-guest@t-proj.iam.gserviceaccount.com",
            "gcp.windows_service_account_scopes": instance_ops.CLOUD_PLATFORM_SCOPE})
        self._windows_image_setup()
        ctx = types.SimpleNamespace(
            boxes=[{"name": "win01", "template": "Windows-Server"}])
        creds = {"client_email": "sa@t-proj.iam.gserviceaccount.com",
                 "project_id": "t-proj"}
        out = io.StringIO()
        with patch.object(compute, "default_service_account", return_value="default@x"), \
                contextlib.redirect_stdout(out):
            preflight._image_map_gate(creds, ctx)
        text = out.getvalue()
        self.assertIn("WARNING", text)
        self.assertIn("cloud-platform", text)


class ResumeIdentityTest(GcpBase):
    def test_cli_checks_recorded_gcp_identity_before_resuming(self):
        import os
        from deploy_lib import cli
        from estate import state as estate_state
        comp = Path(self.tmp.name)
        estate_state.write_flat(comp, {"platform": "gcp", "run_id": "run-0e6474eb"})
        with patch.dict(os.environ, {"TEZ_PLATFORM": ""}), \
             patch("sys.argv", ["deploy", "--comp-dir", str(comp), "--from-phase", "8"]), \
             patch.object(cli, "select_named_competition", return_value=("c1", comp)), \
             patch.object(cli, "deploy"), \
             patch.object(estate_config, "require_gcp_identity") as identity:
            cli.main()
        identity.assert_called_once()

    def test_multi_node_flags_are_refused_by_name_on_gcp(self):
        # F-090: silently deploying single-zone when a topology was requested is not
        # fail-closed; the refusal names the flag(s).
        from deploy_lib.context import DeployContext
        from deploy_lib.placement import apply_engine_placement
        comp = Path(self.tmp.name)
        ctx = DeployContext(comp_dir=comp, platform="gcp", state={"last_phase": 0})
        with self.assertRaises(SystemExit) as caught:
            apply_engine_placement(ctx, comp, "101=node-b", "node-b")
        text = str(caught.exception)
        self.assertIn("--team-node", text)
        self.assertIn("--engine-node", text)
        self.assertIn("gcp", text)

    def test_a_nodes_file_alone_is_refused_too(self):
        from deploy_lib.context import DeployContext
        from deploy_lib.placement import apply_engine_placement
        comp = Path(self.tmp.name)
        ctx = DeployContext(comp_dir=comp, platform="gcp", state={"last_phase": 0})
        with self.assertRaises(SystemExit) as caught:
            apply_engine_placement(ctx, comp, None, None, "/tmp/nodes.json")
        self.assertIn("--nodes", str(caught.exception))

    def test_placement_preserves_checkpoint_until_after_preflight(self):
        from deploy_lib.context import DeployContext
        from deploy_lib.placement import apply_engine_placement
        from estate import state as estate_state
        comp = Path(self.tmp.name)
        estate_state.write_flat(comp, {"platform": "gcp", "run_id": "run-0e6474eb",
                                       "last_phase": 8})
        before = estate_state.state_path(comp).read_bytes()
        ctx = DeployContext(comp_dir=comp, platform="gcp", state={"last_phase": 0})
        with patch("deploy_lib.placement.acquire_engine_lock"):
            apply_engine_placement(ctx, comp, None, None)
        self.assertEqual(estate_state.state_path(comp).read_bytes(), before)


class UnbootedGoldenTest(GcpBase):
    def test_a_dc_golden_is_cut_straight_from_the_base(self):
        # domain_roles.json marks the box dc: the golden stays UNBOOTED (no instance,
        # no plant) — the base image cut directly, so each team's clone specializes
        # its own SID and the pre-domain stage promotes per team.
        import hashlib
        import types
        comp = Path(self.tmp.name)
        (comp / "golden-config.json").write_text(json.dumps({"machines": []}))
        digest = hashlib.sha256(b"dc").hexdigest()
        ctx = types.SimpleNamespace(
            comp_name="c1", run_id="run-0e6474eb", comp_dir=comp,
            teams={"team1": {"identifier": 101}}, engine_vmid=1000,
            boxes=[{"name": "ad01", "template": "base-ubuntu24.04-fix", "cpu": 2,
                    "memory_mb": 2048}],
            placement=None, unbooted={"ad01"},
            golden_config_path=comp / "golden-config.json",
            golden_hashes={"ad01": digest}, golden_inputs={}, tf_ctx={},
            document=lambda: _Document())
        golden_ids, _by_slot = pipeline.build_golden_sets(ctx, {}, lambda *a: None)
        image = "tz-c1-0e6474eb-golden-ad01-img"
        self.assertIn(image, self.fake.images)
        self.assertEqual(list(golden_ids), ["ad01"])
        self.assertFalse(self.fake.instances, "an unbooted dc builds no instance")
        post = next(c for c in self.fake.calls if c[0] == "POST" and c[1] == "global/images")
        self.assertTrue(post[2]["sourceImage"].startswith("projects/ubuntu-os-cloud/"))
        self.assertEqual(self.fake.images[image]["labels"][image_ops.HASH_LABEL],
                         image_ops.hash_value(digest))


class LinuxGoldenPasswordTest(GcpBase):
    """The golden's box user needs a PASSWORD before the plant.

    nakon authenticates by password, and cloud-init's `plain_text_passwd` only applies to a
    user cloud-init CREATES — the base images already carry box_username, so its shadow entry
    stayed `*` and the plant died with "Authentication failed" (live 2026-11-29, scrim-one-gcp
    web01). The proxmox golden flow sets it with chpasswd; gcp's did not.
    """

    def test_the_golden_resets_the_box_password_before_the_plant(self):
        import hashlib
        import types
        comp = Path(self.tmp.name)
        (comp / "golden-config.json").write_text(json.dumps({"machines": []}))
        digest = hashlib.sha256(b"web").hexdigest()
        ctx = types.SimpleNamespace(
            comp_name="c1", run_id="run-0e6474eb", comp_dir=comp,
            teams={"team1": {"identifier": 101}}, engine_vmid=1000,
            boxes=[{"name": "web01", "template": "base-ubuntu24.04-fix", "cpu": 1,
                    "memory_mb": 2048}],
            placement=None, unbooted=set(), box_username="medic", box_password="S3cretPW",
            golden_config_path=comp / "golden-config.json", golden_hashes={"web01": digest},
            golden_inputs={}, tf_ctx={"box_username": "medic"},
            ssh_key="k", scoring_user="sysadmin", scoring_ip="35.0.0.1", nakon_jobs=4)
        target = {"box": ctx.boxes[0], "ip": "192.168.101.242", "vmid": 1050,
                  "vm_name": "web01"}
        ssh_commands = []

        class _Ok:
            returncode = 0
            stderr = ""
            stdout = ""

        def fake_ssh(_tf, _ip, cmd, **kw):
            ssh_commands.append((cmd, kw.get("user")))
            return _Ok()

        with patch("common.ssh_ops.wait_for_boxes_ssh"), \
                patch("common.ssh_ops.wait_for_cloud_init"), \
                patch("guests.ubuntu_auth_ops.setup_ubuntu_auth"), \
                patch("guests.apt_dns_ops.fix_dns_on_boxes"), \
                patch("guests.apt_dns_ops.prep_apt_on_boxes"), \
                patch("common.ssh_ops.ssh_via_gateway", side_effect=fake_ssh):
            pipeline._build_one_golden(ctx, compute.session(), "tz-c1-0e6474eb", target,
                                       "tz-c1-0e6474eb-golden-web01", {"web01": {}},
                                       lambda *_: None)
        self.assertIn(("echo 'medic:S3cretPW' | sudo chpasswd", "medic"), ssh_commands)
        # the clean hop must name the comp's box user too, and tolerate a base without
        # cloud-init (the default 'ubuntu' does not exist on debian13-lite)
        clean = [c for c in ssh_commands if "cloud-init clean" in c[0]]
        self.assertEqual(clean[0][1], "medic")
        self.assertIn("command -v cloud-init", clean[0][0])


class MachineImageMarkTest(GcpBase):
    def test_a_replant_refreshes_the_mark_rather_than_409ing(self):
        # GCE refuses a duplicate machine image name; the second win02 re-plant died there
        # (live 2026-11-29) with the adopted instance's first tz-base mark still present.
        self.fake.machine_images["tz-c1-0e6474eb-golden-win02-tz-base"] = {
            "name": "tz-c1-0e6474eb-golden-win02-tz-base",
            "labels": naming.labels("c1", "run-0e6474eb")}
        image_ops.machine_image_mark(compute.session(),
                                     "tz-c1-0e6474eb-golden-win02-tz-base",
                                     "tz-c1-0e6474eb-golden-win02",
                                     naming.labels("c1", "run-0e6474eb"),
                                     log=lambda *_: None)
        verbs = [(m, p) for m, p, _d in self.fake.calls if "machineImages" in p]
        self.assertEqual(verbs, [
            ("GET", "global/machineImages/tz-c1-0e6474eb-golden-win02-tz-base"),
            ("DELETE", "global/machineImages/tz-c1-0e6474eb-golden-win02-tz-base"),
            ("POST", "global/machineImages"),
        ])


class TeardownOwnershipProofTest(GcpBase):
    """--teams-only must sweep the team boxes and keep only TEMPLATE roles, and the
    cleanliness verdict must come from the label listing (the PVE inventory lists PVE
    guests, so on gcp it proved nothing — live 2026-11-29, scrim-one-gcp)."""

    def _ownership(self):
        from infra.ownership import Ownership
        return Ownership("c1", "run-abc123")

    @staticmethod
    def _golden_role():
        from common.constants import GOLDEN_TAG
        return GOLDEN_TAG

    def test_teams_only_sweeps_boxes_and_keeps_templates(self):
        self.fake.add_instance("tz-c1-abc123-team1-web01", "c1", "run-abc123",
                               role="team_box", unit=1010)
        self.fake.add_image("tz-c1-abc123-golden-web01-img", "c1", "run-abc123",
                            role=self._golden_role())
        pipeline.sweep_tagged_leftovers([], self._ownership(), keep_templates=True)
        self.assertNotIn("tz-c1-abc123-team1-web01", self.fake.instances)
        self.assertIn("tz-c1-abc123-golden-web01-img", self.fake.images)

    def test_the_clean_verdict_sees_a_standing_box(self):
        self.fake.add_instance("tz-c1-abc123-team1-web01", "c1", "run-abc123",
                               role="team_box", unit=1010)
        self.fake.add_image("tz-c1-abc123-golden-web01-img", "c1", "run-abc123",
                            role=self._golden_role())
        problems = pipeline.standing_owned("c1", "run-abc123", full=False)
        self.assertTrue(any("team1-web01" in p for p in problems), problems)
        self.assertFalse(any("golden" in p for p in problems), problems)


class TeamBoxInventoryTest(GcpBase):
    """Every team box must reach the state document: ctx.document() loads afresh on each
    call, so records written to throwaway handles vanished and a `--from-phase 6` resume
    refused with "no team boxes at all are recorded" (live 2026-11-29, scrim-one-gcp)."""

    def test_created_and_adopted_boxes_are_both_recorded(self):
        import types
        from estate import state as estate_state
        comp = Path(self.tmp.name)
        existing = "tz-c1-0e6474eb-team1-web01"
        self.fake.add_instance(existing, "c1", "run-0e6474eb", role="team_box", unit=1012)
        boxes = [
            ({"name": "web01", "template": "base-ubuntu24.04-fix", "cpu": 1,
              "memory_mb": 2048, "disk_gb": 15}, "192.168.101.5", 1012),
            ({"name": "db01", "template": "base-ubuntu24.04-fix", "cpu": 1,
              "memory_mb": 2048, "disk_gb": 15}, "192.168.101.7", 1014),
        ]
        ctx = types.SimpleNamespace(
            comp_name="c1", run_id="run-0e6474eb", comp_dir=comp,
            box_username="medic", box_password="pw",
            all_targets=[{"box": b, "identifier": "101", "ip": ip, "vmid": vmid,
                          "vm_name": f"team1-{b['name']}"}
                         for b, ip, vmid in boxes])
        ctx.document = lambda: estate_state.EstateState.load(comp)
        pipeline.apply_team_boxes(ctx, {})
        rows = estate_state.EstateState.load(comp).resources("team_box")
        self.assertEqual(sorted(r["name"] for r in rows),
                         ["tz-c1-0e6474eb-team1-db01", existing])


class Red01DepsTest(GcpBase):
    def test_gcp_red01_installs_the_c2_dependencies_over_ssh(self):
        # The proxmox path uses the guest agent; gcp has none, so red01 shipped without
        # python3-protobuf/grpcio and c2-prep died on "No module named 'google'" (live
        # 2026-11-29, scrim-one-gcp).
        calls = []

        class _P:
            returncode = 0
            stderr = ""

        def fake_ssh(key, ip, cmd, **kw):
            calls.append((ip, cmd))
            return _P()

        with patch("red.tlaloc_ops._ssh_run", side_effect=fake_ssh):
            pipeline._install_red01_deps("k", "104.197.76.67")
        self.assertEqual(calls[0][0], "104.197.76.67")
        self.assertIn("python3-protobuf", calls[0][1])
        self.assertIn("python3-grpcio", calls[0][1])


class RestorePointRollbackTest(RestorePointsTest):
    def test_restore_is_retryable_after_instance_creation_fails(self):
        name = "tz-c1-0e6474eb-team1-web01"
        target = {"vm_name": "team1-web01", "vmid": 1010}
        inst = self.fake.add_instance(name, "c1", "run-0e6474eb", role="team_box", unit=1010)
        inst["networkInterfaces"][0]["subnetwork"] = "regions/us-central1/subnetworks/team"
        pipeline.restore_point_create(self._ctx(), target, "tz-ready")
        with patch.object(instance_ops, "create", side_effect=RuntimeError("transient error")):
            with self.assertRaisesRegex(RuntimeError, "transient error"):
                pipeline.restore_point_rollback(self._ctx(), target, "tz-ready")
        self.assertNotIn(name, self.fake.instances)
        pipeline.restore_point_rollback(self._ctx(), target, "tz-ready")
        self.assertIn(name, self.fake.instances)

    def test_a_point_restores_by_recreating_the_instance(self):
        # A machine image cannot be restored in place: the spec is read off the live
        # instance, the instance is replaced from the image, and GCE re-assigns the
        # ephemeral address.
        inst = self.fake.add_instance("tz-c1-0e6474eb-team1-web01", "c1", "run-0e6474eb",
                                      role="team_box", unit=1010)
        inst["machineType"] = ("https://compute.googleapis.com/compute/v1/projects/t-proj/"
                              "zones/us-central1-a/machineTypes/e2-custom-1-2048")
        inst["networkInterfaces"] = [{
            "network": "projects/t-proj/global/networks/tz-c1-0e6474eb",
            "subnetwork": "projects/t-proj/regions/us-central1/subnetworks/n-t101",
            "networkIP": "192.168.101.5",
            "accessConfigs": [{"name": "External NAT", "type": "ONE_TO_ONE_NAT",
                               "natIP": "1.2.3.4"}]}]
        inst["tags"] = {"items": ["tz-team-101"]}
        with self.assertRaises(SystemExit) as caught:
            pipeline.restore_point_rollback(self._ctx(),
                                            {"vm_name": "team1-web01", "vmid": 1010},
                                            "tz-ready")
        self.assertIn("no machine image", str(caught.exception))

        pipeline.restore_point_create(self._ctx(),
                                      {"vm_name": "team1-web01", "vmid": 1010}, "tz-ready")
        created = pipeline.restore_point_rollback(
            self._ctx(), {"vm_name": "team1-web01", "vmid": 1010}, "tz-ready")
        self.assertIsNotNone(created)
        post = [c for c in self.fake.calls if c[0] == "POST"
                and c[1].endswith("zones/us-central1-a/instances")][-1][2]
        # An instance-level source: inside disks[].initializeParams the API drops the field
        # and then refuses the boot disk ("Boot disk must have a source specified").
        self.assertTrue(post["sourceMachineImage"]
                        .endswith("global/machineImages/tz-c1-0e6474eb-team1-web01-tz-ready"))
        self.assertNotIn("disks", post)
        self.assertEqual(post["machineType"].rsplit("/", 1)[-1], "e2-custom-1-2048")
        self.assertEqual(post["networkInterfaces"][0]["networkIP"], "192.168.101.5")
        self.assertEqual(post["networkInterfaces"][0]["subnetwork"],
                         "projects/t-proj/regions/us-central1/subnetworks/n-t101")
        self.assertEqual(post["labels"]["tz-run"], "0e6474eb")


class RollbackAddressRecordingTest(GcpBase):
    def _ctx(self, comp_dir):
        import types
        return types.SimpleNamespace(comp_name="c1", run_id="run-0e6474eb",
                                     comp_dir=comp_dir)

    def _range(self):
        from estate import state as estate_state
        comp = Path(self.tmp.name) / "c1"
        comp.mkdir()
        estate_state.write_flat(comp, {
            "comp_name": "c1", "run_id": "run-0e6474eb", "scoring_vm_id": 1000,
            "engine_mgmt_ip": "9.9.9.9",
            "red": {"vmid": 1660, "ip": "8.8.8.8", "red_ip": "8.8.8.8",
                    "c2": {"box": "8.8.8.8"}}})
        return comp

    def _public_instance(self, name, role, unit):
        inst = self.fake.add_instance(name, "c1", "run-0e6474eb", role=role, unit=unit)
        inst["networkInterfaces"] = [{
            "network": "projects/t-proj/global/networks/tz-c1-0e6474eb",
            "subnetwork": "projects/t-proj/regions/us-central1/subnetworks/n-mgmt",
            "networkIP": "10.224.0.20",
            "accessConfigs": [{"name": "External NAT", "type": "ONE_TO_ONE_NAT",
                               "natIP": "8.8.8.8"}]}]
        return inst

    def test_red01s_recreate_records_red01_and_never_the_engine(self):
        # Both red01 and the engine carry a public address; recording red01's in the engine
        # field sent the rest of a reset to red01 instead of the engine.
        from estate import state as estate_state
        comp = self._range()
        self._public_instance("tz-c1-0e6474eb-tlaloc-red01", "red01", 1660)
        target = {"vm_name": "tlaloc-red01", "vmid": 1660}
        pipeline.restore_point_create(self._ctx(comp), target, "tz-ready")
        pipeline.restore_point_rollback(self._ctx(comp), target, "tz-ready")
        doc = estate_state.read_flat(comp)
        self.assertEqual(doc["engine_mgmt_ip"], "9.9.9.9")
        self.assertNotEqual(doc["red"]["red_ip"], "8.8.8.8")
        self.assertEqual(doc["red"]["ip"], doc["red"]["red_ip"])
        self.assertEqual(doc["red"]["c2"]["box"], doc["red"]["red_ip"])

    def test_the_engines_recreate_records_the_new_engine_address(self):
        from estate import state as estate_state
        comp = self._range()
        self._public_instance("tz-c1-0e6474eb-quotient-engine", "engine", 1000)
        target = {"vm_name": "quotient-engine", "vmid": 1000}
        pipeline.restore_point_create(self._ctx(comp), target, "tz-ready")
        pipeline.restore_point_rollback(self._ctx(comp), target, "tz-ready")
        doc = estate_state.read_flat(comp)
        self.assertNotEqual(doc["engine_mgmt_ip"], "9.9.9.9")
        self.assertEqual(doc["red"]["red_ip"], "8.8.8.8")


class RecreateBoxTest(GcpBase):
    def test_a_rebuilt_box_is_replaced_from_its_golden_image(self):
        # mode rebuild's gcp rung: the deploy's own creator replaces the instance, so the
        # rebuilt box is the box a deploy would have produced (never a PVE clone).
        from estate import state as estate_state
        comp = Path(self.tmp.name) / "c1"
        comp.mkdir()
        estate_state.write_flat(comp, {"comp_name": "c1", "run_id": "run-0e6474eb"})
        from common.constants import GOLDEN_TAG
        self.fake.add_image("tz-c1-0e6474eb-golden-web01-img", "c1", "run-0e6474eb",
                            role=GOLDEN_TAG)
        self.fake.add_instance("tz-c1-0e6474eb-team1-web01", "c1", "run-0e6474eb",
                               role="team_box", unit=1010)
        target = {"box": {"name": "web01", "template": "base-ubuntu24.04-fix",
                          "cpu": 1, "memory_mb": 2048},
                  "identifier": "101", "ip": "192.168.101.3", "vmid": 1010,
                  "vm_name": "team1-web01"}
        import types
        ctx = types.SimpleNamespace(
            comp_name="c1", run_id="run-0e6474eb", comp_dir=comp, all_targets=[target],
            box_username="medic", box_password="pw",
            document=lambda: estate_state.EstateState.load(comp))
        pipeline.recreate_box(ctx, target)
        post = [c for c in self.fake.calls if c[0] == "POST"
                and c[1].endswith("zones/us-central1-a/instances")][-1][2]
        self.assertTrue(post["disks"][0]["initializeParams"]["sourceImage"]
                        .endswith("global/images/tz-c1-0e6474eb-golden-web01-img"))
        self.assertEqual(self.fake.instances["tz-c1-0e6474eb-team1-web01"]["labels"]
                         [LABEL_ROLE], "team_box")
