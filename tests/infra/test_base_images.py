"""Base images: import a stock cloud image into a node's base-template slot.

The two things that must not regress: an import never boots the image (so cloud-init state
stays the vendor's pristine one), and a slot holding anything else is a refusal rather than a
rebuild (a template other ranges clone from cannot be safely replaced here).
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from estate import config  # noqa: E402
from infra import base_images  # noqa: E402

UBUNTU = {
    "url": "https://cloud-images.example/noble-server-cloudimg-amd64.img",
    "checksum": "a" * 64,
    "vmid": 9600,
}


class Base(unittest.TestCase):
    def setUp(self):
        self.cfg = config.active()
        self._previous = []
        self.activate({"proxmox.datastore": "hdd", "proxmox.node": "pve",
                       "proxmox.template_vm_id": 0, "proxmox.image_map": {}})
        self.calls = []

    def tearDown(self):
        for previous in reversed(self._previous):
            self.cfg.deactivate(previous)

    def activate(self, values):
        self._previous.append(self.cfg.activate(values))

    def activate_map(self, mapping):
        self.activate({"proxmox.image_map": mapping})

    def api(self, responses):
        """responses: (method, path-prefix, data). Anything else answers like a missing VM."""
        def call(method, path, **kw):
            self.calls.append((method, path, kw.get("data"), kw.get("params")))
            matches = [r for r in responses if r[0] == method and path.startswith(r[1])]
            if matches:
                return {"data": max(matches, key=lambda r: len(r[1]))[2]}
            response = type("R", (), {"status_code": 500, "text": "does not exist"})()
            raise requests.exceptions.HTTPError(response=response)
        return call


class SlotState(Base):
    def test_absent_when_the_slot_is_empty(self):
        self.activate_map({"base-ubuntu24.04": UBUNTU})
        with patch.object(base_images, "proxmox_api", self.api([])):
            state, vmid = base_images.slot_state("pve", "base-ubuntu24.04", UBUNTU)
        self.assertEqual((state, vmid), ("absent", 9600))

    def test_ready_only_on_a_template_stamped_with_these_exact_inputs(self):
        cfg = {"template": 1, "tags": "tezcatlipoca-base",
               "description": base_images.stamp("base-ubuntu24.04", UBUNTU)}
        with patch.object(base_images, "proxmox_api", self.api([("GET", "/nodes/pve/qemu/9600/config", cfg)])):
            self.assertEqual(base_images.slot_state("pve", "base-ubuntu24.04", UBUNTU)[0], "ready")

    def test_a_changed_checksum_is_stale_not_a_rebuild(self):
        cfg = {"template": 1, "tags": "tezcatlipoca-base",
               "description": base_images.stamp("base-ubuntu24.04", dict(UBUNTU, checksum="b" * 64))}
        with patch.object(base_images, "proxmox_api", self.api([("GET", "/nodes/pve/qemu/9600/config", cfg)])):
            self.assertEqual(base_images.slot_state("pve", "base-ubuntu24.04", UBUNTU)[0], "stale")

    def test_a_hand_built_template_in_the_slot_is_drift(self):
        cfg = {"template": 1, "tags": "template", "description": "built by hand"}
        with patch.object(base_images, "proxmox_api", self.api([("GET", "/nodes/pve/qemu/9600/config", cfg)])):
            self.assertEqual(base_images.slot_state("pve", "base-ubuntu24.04", UBUNTU)[0], "drift")


class Ensure(Base):
    def test_drift_refuses_naming_the_slot(self):
        self.activate_map({"base-ubuntu24.04": UBUNTU})
        cfg = {"template": 1, "tags": "template", "description": "hand-built"}
        with patch.object(base_images, "proxmox_api", self.api([("GET", "/nodes/pve/qemu/9600/config", cfg)])), \
                patch.object(base_images, "tagged_vmid", return_value=None):
            with self.assertRaises(SystemExit) as caught:
                base_images.ensure_base_images(_ctx(boxes=[{"template": "base-ubuntu24.04"}]))
        self.assertIn("9600", str(caught.exception))
        self.assertIn("base-ubuntu24.04", str(caught.exception))

    def test_a_mapped_box_template_is_imported_and_an_unmapped_one_skipped(self):
        self.activate_map({"base-ubuntu24.04": UBUNTU})
        ctx = _ctx(boxes=[{"name": "web01", "template": "base-ubuntu24.04"},
                          {"name": "dc01", "template": "base-windows-server"}])
        self.assertEqual(base_images.needed(ctx), {("pve", "base-ubuntu24.04")})

    def test_an_existing_tagged_template_wins_over_the_mapped_image(self):
        self.activate_map({"base-ubuntu24.04": UBUNTU})
        ctx = _ctx(boxes=[{"template": "base-ubuntu24.04"}])
        with patch.object(base_images, "slot_state", return_value=("absent", 9600)), \
                patch.object(base_images, "tagged_vmid", return_value=955), \
                patch.object(base_images, "import_base",
                             side_effect=AssertionError("must not import")):
            base_images.ensure_base_images(ctx)

    def test_engine_base_is_provisioned_on_the_engine_node(self):
        self.activate({"proxmox.template_vm_id": 9600})
        self.activate_map({"base-ubuntu24.04": UBUNTU})
        self.assertEqual(base_images.needed(_ctx()), {("pve", "base-ubuntu24.04")})


class Import(Base):
    def _run(self, entry=UBUNTU, extra=()):
        self.activate_map({"base-ubuntu24.04": entry})
        responses = [
            ("GET", "/nodes/pve/storage", [{"storage": "local", "content": "iso,import"},
                                           {"storage": "hdd", "content": "images,rootdir"}]),
            ("POST", "/nodes/pve/storage/local/download-url", "UPID:download"),
            ("GET", "/nodes/pve/storage/local/content",
             [{"volid": "local:import/noble-server-cloudimg-amd64.qcow2"}]),
            ("POST", "/nodes/pve/qemu", "UPID:create"),
            ("POST", "/nodes/pve/qemu/9600/template", "UPID:template"),
            *extra,
        ]
        with patch.object(base_images, "proxmox_api", self.api(responses)), \
                patch.object(base_images, "wait_for_proxmox_task", lambda *a, **k: None):
            base_images.import_base("pve", "base-ubuntu24.04", entry)
        return self.calls

    def test_import_creates_the_vm_from_the_downloaded_volume_and_converts_it(self):
        calls = self._run()
        create = next(data for (m, path, data, _) in calls if (m, path) == ("POST", "/nodes/pve/qemu"))
        self.assertEqual(create["vmid"], 9600)
        # the boxes.json name verbatim: every resolver in the pipeline is keyed on it
        self.assertEqual(create["name"], "base-ubuntu24.04")
        self.assertEqual(create["scsi0"], "hdd:0,import-from=local:import/noble-server-cloudimg-amd64.qcow2")
        self.assertEqual(create["ide2"], "hdd:cloudinit")
        # `template` makes it resolvable by every clone path; without it the import is invisible
        self.assertEqual(create["tags"], "tezcatlipoca-base,template")
        self.assertIn("sha256=" + "a" * 64, create["description"])
        self.assertIn(("POST", "/nodes/pve/qemu/9600/template"),
                      [(m, path) for (m, path, _, _) in calls])

    def test_import_never_boots_the_image(self):
        calls = self._run()
        self.assertFalse([c for c in calls if "status/start" in c[1]],
                         "an unbooted import keeps cloud-init state pristine")
        self.assertFalse([c for c in calls if c[0] == "PUT"],
                         "no identity config is written on a pristine import")

    def test_an_unpinned_image_downloads_without_a_checksum(self):
        unpinned = {"url": UBUNTU["url"], "vmid": 9600}
        self._run(entry=unpinned)
        download = next(data for (m, path, data, _) in self.calls
                        if path.endswith("/download-url"))
        self.assertNotIn("checksum", download)
        self.assertEqual(download["content"], "import")

    def test_a_pinned_image_sends_its_sha256(self):
        self._run()
        download = next(data for (m, path, data, _) in self.calls
                        if path.endswith("/download-url"))
        self.assertEqual(download["checksum"], "a" * 64)
        self.assertEqual(download["checksum-algorithm"], "sha256")

    def test_a_windows_disk_interface_is_honoured(self):
        calls = self._run(entry=dict(UBUNTU, disk_iface="sata0", ostype="win11"))
        create = next(data for (m, path, data, _) in calls if (m, path) == ("POST", "/nodes/pve/qemu"))
        self.assertEqual(create["sata0"], "hdd:0,import-from=local:import/noble-server-cloudimg-amd64.qcow2")
        self.assertEqual(create["ostype"], "win11")


class Seal(Base):
    """The seal boot is the one path that runs commands inside the image."""

    def _run(self, entry):
        self.activate_map({"base-ubuntu24.04": entry})
        seen = []
        responses = [
            ("GET", "/nodes/pve/storage", [{"storage": "local", "content": "import"}]),
            ("POST", "/nodes/pve/storage/local/download-url", "UPID:a"),
            ("GET", "/nodes/pve/storage/local/content",
             [{"volid": "local:import/noble-server-cloudimg-amd64.qcow2"}]),
            ("POST", "/nodes/pve/qemu", "UPID:b"),
            ("PUT", "/nodes/pve/qemu/9600/config", None),
            ("POST", "/nodes/pve/qemu/9600/template", "UPID:c"),
        ]
        with patch.object(base_images, "proxmox_api", self.api(responses)), \
                patch.object(base_images, "wait_for_proxmox_task", lambda *a, **k: None), \
                patch.object(base_images, "start_vm", lambda *a: None), \
                patch.object(base_images, "stop_vm", lambda *a: None), \
                patch.object(base_images, "_ssh", lambda ip, user, cmd, timeout=None: seen.append(cmd)), \
                patch("common.ssh_ops.wait_for_ssh", return_value=True), \
                patch("common.ssh_ops.forget_engine_host_key",
                      side_effect=lambda ip: seen.append(f"forget {ip}")):
            base_images.import_base("pve", "base-ubuntu24.04", entry)
        return seen, self.calls

    def test_the_settle_gate_runs_before_any_seal_command(self):
        seen, _ = self._run(dict(UBUNTU, seal={"ip": "10.0.0.9", "commands": ["apt-get x"]}))
        self.assertEqual(seen[0], "forget 10.0.0.9",
                         "a reused seal IP must not inherit the last boot's host key")
        self.assertEqual(seen[1], base_images.SETTLE_GATE)
        self.assertEqual(seen[2], "apt-get x")
        self.assertEqual(seen[-1], "sudo cloud-init clean --logs --seed",
                         "a sealed image must drop its cloud-init state or clones look like a reboot")

    def test_the_seal_boot_identity_is_scrubbed_from_the_template(self):
        _, calls = self._run(dict(UBUNTU, seal={"ip": "10.0.0.9", "commands": []}))
        scrub = [data for (m, path, data, _) in calls
                 if (m, path) == ("PUT", "/nodes/pve/qemu/9600/config")][-1]
        self.assertEqual(scrub["delete"], "ciuser,sshkeys,ipconfig0,net0")

    def test_a_seal_block_without_an_ip_is_a_refusal(self):
        self.activate_map({"base-ubuntu24.04": dict(UBUNTU, seal={"commands": []})})
        with self.assertRaises(SystemExit) as caught:
            base_images.seal_image("pve", 9600, {"commands": []})
        self.assertIn("ip", str(caught.exception))


class ImportStore(Base):
    def test_picks_the_store_that_accepts_import(self):
        api = self.api([("GET", "/nodes/pve/storage",
                         [{"storage": "hdd", "content": "images"}, {"storage": "local", "content": "iso,import"}])])
        with patch.object(base_images, "proxmox_api", api):
            self.assertEqual(base_images.import_store("pve"), "local")

    def test_no_import_store_is_a_refusal(self):
        api = self.api([("GET", "/nodes/pve/storage", [{"storage": "hdd", "content": "images"}])])
        with patch.object(base_images, "proxmox_api", api):
            with self.assertRaises(SystemExit) as caught:
                base_images.import_store("pve")
        self.assertIn("import", str(caught.exception))


class Missing(Base):
    def test_mapped_names_are_scheduled_and_unmapped_names_still_refuse(self):
        self.activate_map({"base-ubuntu24.04": UBUNTU})
        boxes = [{"template": "base-ubuntu24.04"}, {"template": "base-windows-server"},
                 {"template": "base-debian13-lite"}]
        import_now, missing = base_images.split_missing(boxes, {"base-debian13-lite"})
        self.assertEqual(import_now, ["base-ubuntu24.04"])
        self.assertEqual(missing, ["base-windows-server"])


class _ctx:
    def __init__(self, boxes=(), placement=None, node="pve"):
        self.placement = placement
        self.all_targets = [{"node": node, "box": box} for box in boxes]


if __name__ == "__main__":
    unittest.main()
