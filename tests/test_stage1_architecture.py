"""Focused unit tests for Stage 1 Architecture items (A1, A2, A3, A5, A6)."""

import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

import providers
from estate import config as estate_config
from estate import state as estate_state
from providers.gcp import naming, preflight
from providers.gcp.pipeline import destroy_estate


class TestA1GcpOwnershipFailClosed(unittest.TestCase):
    def test_owned_fails_closed_when_run_id_empty(self):
        info = {"labels": naming.labels("c1", "run-abcd1234", "engine")}
        self.assertFalse(naming.owned(info, "c1", ""))
        self.assertFalse(naming.owned(info, "c1", None))
        self.assertTrue(naming.owned(info, "c1", None, allow_any_run=True))

    def test_destroy_estate_refuses_keep_red_on_gcp(self):
        doc = types.SimpleNamespace(
            data={"identity": {"comp_name": "c1", "run_id": "run-abcd1234"}})
        with mock.patch("providers.gcp.compute.session", return_value={"project_id": "p"}):
            res = destroy_estate(doc, full=True, keep_red=True)
        self.assertEqual(len(res["refused"]), 1)
        self.assertIn("--keep-red", res["refused"][0]["reason"])


class TestA2SerializedStateUpdate(unittest.TestCase):
    def test_concurrent_updates_do_not_lose_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp)
            errors = []

            def worker(idx):
                try:
                    estate_state.update(
                        comp, lambda doc: doc.section("run").__setitem__(f"k{idx}", idx))
                except Exception as e:
                    errors.append(e)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            doc = estate_state.EstateState.load(comp)
            for i in range(12):
                self.assertEqual(doc.section("run")[f"k{i}"], i)


class TestA3ProviderProtocol(unittest.TestCase):
    def test_both_providers_satisfy_protocol(self):
        for name in providers.KNOWN:
            impl = providers.resolve(name)
            self.assertIsInstance(impl, providers.Provider)


class TestA5FailClosedConfig(unittest.TestCase):
    def test_unknown_key_in_toml_raises_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tezcatlipoca.toml"
            path.write_text('[proxmox]\nendpoint = "https://x"\ntypo_key = "bad"\n')
            with self.assertRaises(estate_config.ConfigError):
                estate_config.Config(path)

    def test_bad_type_in_toml_fails_eagerly_at_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tezcatlipoca.toml"
            path.write_text('[proxmox]\ntemplate_vm_id = "not-a-number"\n')
            with self.assertRaises(estate_config.ConfigError):
                estate_config.Config(path)


class TestA6GcpPortalMatrixGate(unittest.TestCase):
    def test_matrix_gate_refuses_portal_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp)
            (comp / "Compfile").write_text("name c1\nportal 1\n")
            ctx = types.SimpleNamespace(comp_dir=comp, boxes=[])
            with self.assertRaises(SystemExit) as caught:
                preflight._matrix_gate(ctx)
            self.assertIn("portal is enabled", str(caught.exception))
