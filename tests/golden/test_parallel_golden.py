import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from engine.template_freeze import load_template_hashes, save_template_hashes  # noqa: E402
from estate import state as estate_state  # noqa: E402
from golden import golden_ops  # noqa: E402
from golden import golden_target_ops
from common.constants import SNAP_BASE  # noqa: E402
from nakonops.nakon_run_ops import NakonResult  # noqa: E402


def _proc(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class _Events:
    def __init__(self):
        self.lock = threading.Lock()
        self.log = []
        self.active = {}
        self.peak = {}

    def record(self, kind, key, sleep=0.0):
        with self.lock:
            self.log.append((kind, key))
            self.active[kind] = self.active.get(kind, 0) + 1
            self.peak[kind] = max(self.peak.get(kind, 0), self.active[kind])
        if sleep:
            time.sleep(sleep)
        with self.lock:
            self.active[kind] -= 1

    def kinds(self):
        return [k for k, _ in self.log]

    def index_of(self, kind):
        return [i for i, (k, _) in enumerate(self.log) if k == kind]

    def keys(self, kind):
        return [key for k, key in self.log if k == kind]


class GoldenBuildHarness:
    def __init__(self, n=8, snapshot_sleep=0.0, template_sleep=0.0, clone_sleep=0.0,
                 missing=False, unbooted=(), template_raises=(),
                 password_fail=(), snapshot_false=(), golden_hashes=None, snapshots_empty=(), all_templates=False,
                 slot=0, anchor=None):
        self.n = n
        self.snapshot_sleep = snapshot_sleep
        self.template_sleep = template_sleep
        self.clone_sleep = clone_sleep
        self.missing = missing
        self.unbooted = set(unbooted)
        self.template_raises = set(template_raises)
        self.password_fail = set(password_fail)
        self.snapshot_false = set(snapshot_false)
        self.golden_hashes = golden_hashes
        self.snapshots_empty = {str(v) for v in snapshots_empty}
        self.all_templates = all_templates
        self.slot = slot
        self.anchor = anchor
        self.events = _Events()
        self.coverage_calls = []
        self.tmp = tempfile.TemporaryDirectory()
        self.comp_dir = Path(self.tmp.name)
        self.boxes = [{"name": f"box{i}", "template": "base-linux"} for i in range(n)]
        self.vmids = [golden_target_ops.golden_vmid_for(1000, i) for i in range(n)]
        self.ips = [golden_target_ops.golden_ip_for("104", i) for i in range(n)]
        self.golden_config = self.comp_dir / "golden-config.json"
        self.golden_config.write_text(json.dumps(
            {"machines": [{"name": f"box{i}-golden", "configurations": []}
                          for i in range(n)]}))

    def _ssh(self, ctx, ip, cmd, timeout=60, user=None):
        if ip in self.password_fail and "chpasswd" in cmd:
            return _proc(1, "", "chpasswd: Authentication token manipulation error")
        return _proc(0, "JOINED=1\n")

    def _proxmox(self, method, path, **kwargs):
        parts = path.strip("/").split("/")
        vmid = parts[3] if len(parts) > 3 else "?"
        if method == "POST" and path.endswith("/template"):
            if vmid in self.template_raises:
                self.events.record("template", vmid)
                raise RuntimeError(f"Proxmox API POST {path} failed: 500 converting")
            self.events.record("template", vmid, sleep=self.template_sleep)
            return {"data": "UPID:test"}
        if method == "POST" and path.endswith("/clone"):
            newid = str(kwargs.get("data", {}).get("newid", "?"))
            self.events.record("clone", newid, sleep=self.clone_sleep)
            return {"data": "UPID:test"}
        if method == "GET" and path.endswith("/qemu"):
            return {"data": []}
        if method == "GET" and path.endswith("/config"):
            idx = self.vmids.index(int(vmid)) if vmid.isdigit() and int(vmid) in self.vmids else 0
            return {"data": {"description": "tezcatlipoca-clone comp from-template=900",
                             "net0": "virtio=AA:BB,bridge=vmbr104",
                             "ipconfig0": f"ip={self.ips[idx]}/24,gw=192.168.104.1"}}
        return {"data": {}}

    def _snapshot(self, node, vmid, name, description="", timeout=900):
        if str(vmid) in self.snapshot_false:
            return False
        self.events.record("snapshot", str(vmid), sleep=self.snapshot_sleep)
        return True

    @contextlib.contextmanager
    def _patched(self):
        with contextlib.ExitStack() as stack:
            def P(name, **kw):
                stack.enter_context(patch.object(golden_ops, name, **kw))
            P("_template_vmid_map", return_value={"base-linux": 900})
            P("_vm_exists", return_value=not self.missing)
            P("_is_template", return_value=self.all_templates)
            P("list_snapshots",
              side_effect=lambda _node, vmid: set() if str(vmid) in self.snapshots_empty
              else {SNAP_BASE})
            P("rollback_snapshot",
              side_effect=lambda _n, vmid, _s: self.events.record("rollback", str(vmid)))
            P("retag_ownership")
            # build_nakon_bundle shells `python -m nakon build` against the live vulndb; every golden-path test must stub it.
            P("build_nakon_bundle", return_value="bundles/test.zip")
            P("destroy_vm_if_exists")
            P("gc_orphan_volumes")
            P("wait_for_proxmox_task")
            P("ensure_golden_disk_size")
            P("write_template_hash")
            P("start_vm")
            P("stop_vm")
            P("wait_for_boxes_ssh")
            P("wait_for_cloud_init")
            P("setup_ubuntu_auth")
            P("expand_guest_root_disks")
            P("fix_dns_on_boxes")
            P("prep_apt_on_boxes")
            P("ssh_via_gateway", side_effect=self._ssh)
            P("proxmox_api", side_effect=self._proxmox)
            P("take_snapshot", side_effect=self._snapshot)
            P("delete_snapshot",
              side_effect=lambda node, vmid, name, **kw: self.events.record("delete", str(vmid)))
            stack.enter_context(patch.dict(os.environ, {
                "TEZ_SSH_PUBLIC_KEY": "ssh-rsa AAAA test", "TEZ_PROXMOX_NODE": "pve"}))
            yield

    def run(self):
        coverage = (lambda machines, result:
                    self.coverage_calls.append((machines, result)))
        with self._patched(), contextlib.redirect_stdout(io.StringIO()):
            try:
                result = golden_ops.build_golden_set(
                    "pve", {"team1": {"identifier": 104}}, self.boxes, {"box_username": "ubuntu"},
                    self.comp_dir, 1000, "Box-Pass-1", self.golden_config,
                    "test-key", "scoring", "10.0.0.1", unbooted=self.unbooted,
                    golden_hashes=self.golden_hashes, slot=self.slot,
                    anchor_identifier=self.anchor, coverage=coverage)
                return result, self.events, None
            except Exception as exc:  # noqa: BLE001 - tests assert on what escapes
                return None, self.events, exc


class GoldenParallelism(unittest.TestCase):
    def test_pool_is_bounded_at_four(self):
        harness = GoldenBuildHarness(n=8, snapshot_sleep=0.02, template_sleep=0.02)
        _, events, exc = harness.run()
        self.assertIsNone(exc)
        self.assertLessEqual(events.peak.get("snapshot"), 4, "snapshot pool exceeded its bound")
        self.assertLessEqual(events.peak.get("template"), 4, "conversion pool exceeded its bound")

    def test_all_snapshots_exist_before_conversion_starts(self):
        harness = GoldenBuildHarness(n=8, snapshot_sleep=0.1)
        _, events, exc = harness.run()
        self.assertIsNone(exc)
        snapped = events.index_of("snapshot")
        converted = events.index_of("template")
        self.assertEqual(len(snapped), 8)
        self.assertLess(max(snapped), min(converted),
                        "a conversion started before every snapshot existed")

    def test_snapshot_is_deleted_before_its_template_post(self):
        harness = GoldenBuildHarness(n=8)
        _, events, exc = harness.run()
        self.assertIsNone(exc)
        deletes = {vmid: i for i, (k, vmid) in enumerate(events.log) if k == "delete"}
        templates = {vmid: i for i, (k, vmid) in enumerate(events.log) if k == "template"}
        self.assertEqual(set(deletes), set(templates))
        for vmid, idx in templates.items():
            self.assertLess(deletes[vmid], idx,
                            f"vmid {vmid} was converted before its SNAP_BASE was deleted")

    def test_full_clone_loop_stays_serial(self):
        harness = GoldenBuildHarness(n=8, missing=True, clone_sleep=0.05)
        _, events, exc = harness.run()
        self.assertIsNone(exc)
        self.assertEqual(len(events.keys("clone")), 8)
        self.assertEqual(events.peak.get("clone"), 1, "full clones were made concurrent")

    def test_conversion_failure_aborts_the_build(self):
        harness = GoldenBuildHarness(n=8, template_raises={str(golden_target_ops.golden_vmid_for(1000, 4))})
        _, events, exc = harness.run()
        self.assertIsInstance(exc, RuntimeError)
        self.assertIn("500 converting", str(exc))


class GoldenCheckpoint(unittest.TestCase):
    def _seed(self, harness, mapping):
        save_template_hashes(
            harness.comp_dir,
            golden_planted={box: {"hash": h, "run": ""} for box, h in mapping.items()})

    def test_a_checkpointed_golden_is_not_rolled_back(self):
        harness = GoldenBuildHarness(n=2, golden_hashes={"box0": "h0", "box1": "h1"})
        self._seed(harness, {"box0": "h0"})
        _result, events, exc = harness.run()
        self.assertIsNone(exc)
        self.assertNotIn(str(harness.vmids[0]), events.keys("rollback"))
        self.assertEqual(events.keys("rollback"), [str(harness.vmids[1])])


    def test_a_changed_hash_invalidates_the_checkpoint(self):
        harness = GoldenBuildHarness(n=2, golden_hashes={"box0": "h0-NEW", "box1": "h1"})
        self._seed(harness, {"box0": "h0-OLD"})
        _result, events, exc = harness.run()
        self.assertIsNone(exc)
        self.assertIn(str(harness.vmids[0]), events.keys("rollback"))

    def test_a_checkpoint_from_another_run_is_ignored(self):
        harness = GoldenBuildHarness(n=2, golden_hashes={"box0": "h0", "box1": "h1"})
        save_template_hashes(harness.comp_dir, golden_planted={
            "box0": {"hash": "h0", "run": "run-other"}})
        _result, events, exc = harness.run()
        self.assertIsNone(exc)
        self.assertIn(str(harness.vmids[0]), events.keys("rollback"),
                      "another run's checkpoint must not skip this run's plant")

    def test_a_golden_with_no_tz_base_is_not_treated_as_checkpointed(self):
        harness = GoldenBuildHarness(n=2, golden_hashes={"box0": "h0", "box1": "h1"},
                                     snapshots_empty=[golden_target_ops.golden_vmid_for(1000, 0)])
        self._seed(harness, {"box0": "h0"})
        _result, events, exc = harness.run()
        self.assertIsNone(exc)
        self.assertIn(str(harness.vmids[0]), events.keys("snapshot"))

    def test_a_plant_is_recorded_before_the_conversion_barrier(self):
        harness = GoldenBuildHarness(
            n=2, golden_hashes={"box0": "h0", "box1": "h1"},
            template_raises={str(golden_target_ops.golden_vmid_for(1000, 1))})
        _result, _events, exc = harness.run()
        self.assertIsNotNone(exc, "the conversion failure must still raise")
        recorded = load_template_hashes(harness.comp_dir)
        self.assertEqual(recorded.get("golden_planted"),
                         {"box0": {"hash": "h0", "run": ""},
                          "box1": {"hash": "h1", "run": ""}})


# The coverage verdict fires on EVERY completion path; tolerated failures must reach the record, not vanish as a warning.
class GoldenCoverageRecords(unittest.TestCase):
    STAGE = [{"name": "box0-golden", "configurations": ["apache", "roundcube"]},
             {"name": "box1-golden", "configurations": ["Enable WinRM"]}]

    def _harness(self, **kw):
        harness = GoldenBuildHarness(n=2, **kw)
        harness.golden_config.write_text(json.dumps({"machines": self.STAGE}))
        return harness

    def _run_plant(self, harness, result, alpine=False):
        (harness.comp_dir / "Compfile").write_text(
            "alpine_services 1\n" if alpine else "")
        with patch.object(golden_ops, "run_nakon", return_value=result) as p_nakon, \
                patch.object(golden_ops, "build_nakon_bundle", return_value="bundle"), \
                patch.object(golden_ops, "ensure_alpine_services") as p_shim:
            _r, _e, exc = harness.run()
        return p_nakon, p_shim, exc


    def test_an_alpine_tolerated_failure_still_reaches_the_record(self):
        harness = self._harness()
        partial = NakonResult(
            ["box0-golden: apache rc=1 (FAILED)"],
            [{"name": "box0-golden", "steps": [{"name": "apache", "rc": 1},
                                               {"name": "roundcube", "rc": 0}]},
             {"name": "box1-golden", "steps": [{"name": "Enable WinRM", "rc": 0}]}])
        p_nakon, p_shim, exc = self._run_plant(harness, partial, alpine=True)
        self.assertIsNone(exc)
        self.assertEqual(len(harness.coverage_calls), 1)
        machines, seen = harness.coverage_calls[0]
        self.assertIs(seen, partial)
        self.assertTrue(seen.failed)
        self.assertEqual([m["name"] for m in machines],
                         ["box0-golden", "box1-golden"])
        p_shim.assert_called_once()
        self.assertEqual(p_nakon.call_args.kwargs["strict"], False)


    def test_a_half_converted_golden_fails_the_conversion_loudly(self):
        harness = self._harness(golden_hashes={"box0": "h0", "box1": "h1"})
        doc = estate_state.EstateState.load(harness.comp_dir)
        doc.section("templates").update({"golden_planted": {
            "box0": {"hash": "h0", "run": ""},
            "box1": {"hash": "h1", "run": ""}}})
        doc.save()
        real = harness._proxmox

        def half_converted(method, path, **kw):
            if method == "GET" and path.endswith("/config"):
                return {"data": {"scsi0": "hdd:vm-1412-disk-0,size=15G",
                                 "ide2": "local-lvm:vm-1412-cloudinit,media=cloudinit"}}
            return real(method, path, **kw)

        # run_nakon must be stubbed: the plant stage's raw ssh probe is real subprocess I/O no harness stub covers.
        with patch.object(harness, "_proxmox", side_effect=half_converted), \
                patch("time.sleep", lambda *_: None), \
                patch.object(golden_ops, "run_nakon",
                             return_value=NakonResult([], [])):
            _r, _e, exc = harness.run()
        self.assertIsNotNone(exc)
        self.assertIn("never became base- volumes", str(exc))

    def test_a_fully_converted_resume_records_a_skip_verdict(self):
        harness = self._harness(all_templates=True)
        _r, _e, exc = harness.run()
        self.assertIsNone(exc)
        self.assertEqual(len(harness.coverage_calls), 1)
        machines, seen = harness.coverage_calls[0]
        self.assertIsNone(seen)
        self.assertEqual([m["name"] for m in machines],
                         ["box0-golden", "box1-golden"])

    def test_satellite_slot_keys_are_slot_qualified(self):
        harness = self._harness(slot=2, anchor="105")
        clean = NakonResult(
            [], [{"name": "box0-golden", "steps": [{"name": "apache", "rc": 0}]}])
        _p, _s, exc = self._run_plant(harness, clean)
        self.assertIsNone(exc)
        machines, _seen = harness.coverage_calls[0]
        self.assertEqual([m["name"] for m in machines],
                         ["box0-golden-slot2", "box1-golden-slot2"])

    def test_a_strict_failure_raises_before_any_verdict_is_recorded(self):
        harness = self._harness()
        failed = NakonResult(
            ["box0-golden: apache rc=1 (FAILED)"],
            [{"name": "box0-golden", "steps": [{"name": "apache", "rc": 1}]}])
        _p, _s, exc = self._run_plant(harness, failed)
        self.assertIsInstance(exc, RuntimeError)
        self.assertIn("strict mode requires green", str(exc))
        self.assertEqual(harness.coverage_calls, [])


if __name__ == "__main__":
    unittest.main()
