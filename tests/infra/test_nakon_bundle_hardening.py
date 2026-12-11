"""F-054/F-057: nakon bundles are verified before the plant and staged root-only.

Bundle manifests carry box/admin passwords (F-054), and F-057 found `tarball_sha256` recorded
but never consumed, `bundle_id` never recomputed, and the build lock only an in-process
threading.Lock — so a poisoned cached bundle or a cross-process build race deployed unchanged.
`_preserve_failed_run` also chmod'd the whole failed-run tree world-readable.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from nakonops import nakon_run_ops as nro  # noqa: E402

_NAKON = _REPO / "vendor" / "nakon"

MACHINES = json.dumps({"machines": [
    {"name": "web01", "ip": "192.168.1.2", "error": None, "exit_status": 0,
     "steps": [{"index": "000", "name": "nginx", "rc": 0}], "failures": []}]})


class _Lines:
    def __init__(self, lines):
        self._lines = iter(lines)

    def __iter__(self):
        return self._lines


class _Popen:
    def __init__(self, line):
        self.stdout = _Lines([line + "\n"])
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode


class _FakeSubprocess:
    def __init__(self):
        self.commands = []

    def run(self, argv, **kwargs):
        self.commands.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def popen(self, argv, **kwargs):
        self.commands.append(argv)
        return _Popen(MACHINES)


def _run(bundle):
    fake = _FakeSubprocess()
    with mock.patch.object(nro.subprocess, "run", fake.run), \
            mock.patch.object(nro.subprocess, "Popen", fake.popen), \
            mock.patch.object(nro.time, "sleep"):
        nro.run_nakon(key="/k", scoring_user="ubuntu", scoring_ip="192.0.2.10",
                      bundle=Path(bundle), config_path=Path("/tmp/c.json"), run_tag="t")
    return [" ".join(str(part) for part in argv) for argv in fake.commands]


class StagedModes(unittest.TestCase):
    def test_staging_and_target_dirs_are_root_only(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bundle = Path(tmp.name) / "bundle"
        bundle.mkdir()
        with mock.patch.object(nro, "_verify_bundle"):
            commands = _run(bundle)
        self.assertTrue(any("mkdir -p -m 700 /tmp/nakon-t" in c for c in commands))
        self.assertTrue(any("chmod -R go-rwx /tmp/nakon-t" in c for c in commands))
        self.assertTrue(any("find /tmp/nakon-t -type f -exec chmod 600" in c
                            for c in commands))
        self.assertTrue(any("find /opt/nakon/t -type d -exec chmod 700" in c
                            for c in commands))
        self.assertTrue(any("find /opt/nakon/t -type f -exec chmod 600" in c
                            for c in commands))
        self.assertFalse(any("/tmp/nakon-t" in c and " 755 " in c for c in commands))


class VerifyBeforeDeploy(unittest.TestCase):
    def test_an_existing_bundle_is_verified_before_anything_is_staged(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            bundle.mkdir()
            with mock.patch.object(nro, "_verify_bundle") as verify:
                _run(bundle)
        verify.assert_called_once_with(bundle)

    def test_a_missing_path_is_not_a_bundle_to_verify(self):
        # tests/scaffolding pass a path that does not exist; a real deploy always has the dir.
        with mock.patch.object(nro, "_verify_bundle") as verify:
            _run("/tmp/does-not-exist-bundle")
        verify.assert_not_called()


class PreserveFailedRun(unittest.TestCase):
    def test_the_preserved_tree_is_not_made_world_readable(self):
        commands = []

        def runner(argv, timeout=90):
            commands.append(argv[-1])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        keep = nro._preserve_failed_run(["ssh", "host"], "/opt/nakon/t",
                                        ["[box1] step 1 FAILED"], runner=runner)
        self.assertTrue(keep.startswith("/opt/nakon/failed-t-"))
        joined = " ".join(commands)
        self.assertNotIn("a+rX", joined)
        self.assertIn("sudo chmod -R go-rwx", joined)
        # The logs are root-only now, so the tail runs through sudo instead of relaxing modes.
        self.assertIn("sudo bash -c", commands[-1])
        self.assertIn("tail -n 50", commands[-1])


def _nakon_hashing():
    sys.path.insert(0, str(_NAKON))
    from nakon.hashing import bundle_id, plan_id, sha256_file, short
    return SimpleNamespace(bundle_id=bundle_id, plan_id=plan_id,
                           sha256_file=sha256_file, short=short)


def make_bundle(root):
    h = _nakon_hashing()
    doc = {"schema": 2, "platform": "linux",
           "steps": [{"kind": "package", "package": "nginx"}]}
    plan = h.plan_id(doc)
    request = "request-key"
    bid = h.bundle_id({plan: doc}, {request: plan})
    path = Path(root) / "bundles" / h.short(bid, 16)
    plan_dir = path / "plans" / "x"
    plan_dir.mkdir(parents=True)
    (plan_dir / "plan.json").write_text(json.dumps(doc))
    tarball = path / "plans" / "x.tar.gz"
    tarball.write_bytes(b"recorded plan bytes")
    manifest = {"schema": 2,
                "bundle_id": bid,
                "requests": {request: {"plan_id": plan}},
                "plans": {plan: {"dir": "plans/x", "tarball": "plans/x.tar.gz",
                                 "tarball_sha256": h.sha256_file(tarball)}}}
    (path / "manifest.json").write_text(json.dumps(manifest))
    return path


@unittest.skipUnless((_NAKON / "nakon" / "hashing.py").is_file(),
                     "vendor/nakon is not installed in this checkout")
class VerifyBundleContent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bundle = make_bundle(self.tmp.name)

    def test_a_self_consistent_bundle_passes(self):
        nro._verify_bundle(self.bundle)

    def test_a_modified_tarball_is_refused(self):
        (self.bundle / "plans" / "x.tar.gz").write_bytes(b"poisoned payload")
        with self.assertRaises(RuntimeError) as raised:
            nro._verify_bundle(self.bundle)
        self.assertIn("sha256", str(raised.exception))

    def test_a_modified_plan_is_refused(self):
        plan_json = self.bundle / "plans" / "x" / "plan.json"
        doc = json.loads(plan_json.read_text())
        doc["steps"].append({"kind": "package", "package": "curl"})
        plan_json.write_text(json.dumps(doc))
        with self.assertRaises(RuntimeError) as raised:
            nro._verify_bundle(self.bundle)
        self.assertIn("bundle_id", str(raised.exception))

    def test_a_bundle_outside_its_content_address_is_refused(self):
        moved = self.bundle.parent / ("0" * 16)
        self.bundle.rename(moved)
        with self.assertRaises(RuntimeError) as raised:
            nro._verify_bundle(moved)
        self.assertIn("content address", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
