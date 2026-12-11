"""estate.config: the native config surface (tezcatlipoca.toml plus TEZ_* env overrides)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from estate import config


def _isolated_env():
    """Strip every key's TEZ_* env: another test's leaked value must not reach a default
    assertion (an empty string is now a real value and an empty int/bool is refused)."""
    keep = {k: v for k, v in os.environ.items()
            if not k.startswith("TEZ_") or k == "TEZ_TEST_OFFLINE"}
    return mock.patch.dict(os.environ, keep, clear=True)




class Resolution(unittest.TestCase):
    def setUp(self):
        patch = _isolated_env()
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "tezcatlipoca.toml"
        self.path.write_text(
            "[proxmox]\n"
            'endpoint = "https://file.example:8006"\n'
            'node = "file-node"\n'
            'datastore = "file-store"\n'
            "template_vm_id = 920\n"
            "\n[knobs]\n"
            "thin_headroom = 0.25\n"
            "cycle_timeout = 900\n"
            "\n[portal]\n"
            "open = true\n"
        )



    def test_env_beats_file(self):
        with mock.patch.dict(os.environ, {"TEZ_PROXMOX_ENDPOINT": "https://env.example:8006"}):
            cfg = config.Config(self.path)
            self.assertEqual(cfg.proxmox.endpoint, "https://env.example:8006")

    def test_canonical_env_name_drops_the_knobs_prefix(self):
        with mock.patch.dict(os.environ, {"TEZ_THIN_HEADROOM": "0.5"}):
            cfg = config.Config(self.path)
            self.assertEqual(cfg.knobs.thin_headroom, 0.5)


    def test_a_missing_key_is_catchable_by_except_exception(self):
        # The old read was os.environ[...] (a KeyError), so tolerant callers wrap it in
        # `except Exception`; a bare SystemExit escapes those and kills the run instead.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.Config(Path(tmp) / "absent.toml")
            with self.assertRaises(Exception) as raised:
                cfg.require("proxmox.endpoint")
            self.assertIsInstance(raised.exception, SystemExit)



    def test_is_set_distinguishes_unset_from_deliberately_empty(self):
        # `get` cannot: both read as the default. One caller needs the difference — an empty
        # engine mgmt IP means "DHCP" and must not be re-defaulted to a static address.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEZ_ENGINE_MGMT_IP", None)
            self.assertFalse(config.Config(self.path).is_set("engine.mgmt_ip"))
            with mock.patch.dict(os.environ, {"TEZ_ENGINE_MGMT_IP": ""}):
                self.assertTrue(config.Config(self.path).is_set("engine.mgmt_ip"))


    def test_require_is_also_a_module_level_function(self):
        with mock.patch.dict(os.environ, {"TEZ_PROXMOX_API_TOKEN": "root@pam!x=secret"}):
            config.reset()
            self.addCleanup(config.reset)
            self.assertEqual(config.require("proxmox.api_token"), "root@pam!x=secret")


class StrictCoercion(unittest.TestCase):
    """The profile carries exact TOML types; a quoted/rounded/wrong-typed value is refused
    by key instead of being silently coerced into a plausible-looking one."""

    def setUp(self):
        patch = _isolated_env()
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _load(self, body):
        path = Path(self.tmp.name) / "tezcatlipoca.toml"
        path.write_text(body)
        return config.Config(path)

    def test_a_float_for_an_int_key_is_refused_not_truncated(self):
        # knobs.scoring_vmid = 101.9 once became vmid 101 (wrong engine slot, no warning).
        with self.assertRaises(config.ConfigError) as raised:
            self._load("[knobs]\nscoring_vmid = 101.9\n")
        self.assertIn("knobs.scoring_vmid", str(raised.exception))
        self.assertIn("must be a number", str(raised.exception))

    def test_a_quoted_number_for_an_int_key_is_refused_in_the_profile(self):
        with self.assertRaises(config.ConfigError) as raised:
            self._load('[proxmox]\ntemplate_vm_id = "600"\n')
        self.assertIn("proxmox.template_vm_id", str(raised.exception))

    def test_a_non_boolean_string_for_a_bool_key_is_refused(self):
        with self.assertRaises(config.ConfigError) as raised:
            self._load('[knobs]\nallow_custom_firewall_seed = "banana"\n')
        self.assertIn("knobs.allow_custom_firewall_seed", str(raised.exception))

    def test_a_non_string_for_a_string_key_is_refused(self):
        with self.assertRaises(config.ConfigError) as raised:
            self._load("[proxmox]\nnode = 5\n")
        self.assertIn("proxmox.node", str(raised.exception))

    def test_a_scalar_where_a_table_is_declared_is_refused(self):
        # The image map is one opaque table: a string was swallowed into {} (GCP images gone).
        with self.assertRaises(config.ConfigError) as raised:
            self._load('[gcp]\nimage_map = "oops"\n')
        self.assertIn("gcp.image_map", str(raised.exception))

    def test_env_booleans_accept_only_tez_true_false_spellings(self):
        with mock.patch.dict(os.environ, {"TEZ_PORTAL_OPEN": "on"}):
            self.assertTrue(self._load("").portal.open)
        with mock.patch.dict(os.environ, {"TEZ_PORTAL_OPEN": "off"}):
            self.assertFalse(self._load("").portal.open)
        with mock.patch.dict(os.environ, {"TEZ_PORTAL_OPEN": "banana"}):
            with self.assertRaises(config.ConfigError) as raised:
                self._load("")
        self.assertIn("portal.open", str(raised.exception))

    def test_env_ints_accept_digit_strings_only(self):
        with mock.patch.dict(os.environ, {"TEZ_PROXMOX_TEMPLATE_VM_ID": "600"}):
            self.assertEqual(self._load("").proxmox.template_vm_id, 600)
        with mock.patch.dict(os.environ, {"TEZ_PROXMOX_TEMPLATE_VM_ID": "101.9"}):
            with self.assertRaises(config.ConfigError):
                self._load("")

    def test_env_cannot_carry_a_table(self):
        with mock.patch.dict(os.environ, {"TEZ_GCP_IMAGE_MAP": "ubuntu=base"}):
            with self.assertRaises(config.ConfigError) as raised:
                self._load("")
        self.assertIn("gcp.image_map", str(raised.exception))

    def test_env_is_snapshotted_once_and_a_new_config_reads_it_again(self):
        with mock.patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "first"}):
            cfg = self._load("")
            with mock.patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "second"}):
                self.assertEqual(cfg.proxmox.node, "first")
                self.assertEqual(self._load("").proxmox.node, "second")


class Activation(unittest.TestCase):
    def setUp(self):
        patch = _isolated_env()
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = config.Config(Path("/nonexistent/tezcatlipoca.toml"))

    def test_activation_beats_env(self):
        with mock.patch.dict(os.environ, {"TEZ_PROXMOX_NODE": "env-node"}):
            cfg = config.Config(Path("/nonexistent/tezcatlipoca.toml"))
            token = cfg.activate({"proxmox.node": "sat-node"})
            self.assertEqual(cfg.proxmox.node, "sat-node")
            cfg.deactivate(token)
            self.assertEqual(cfg.proxmox.node, "env-node")

    def test_unknown_key_is_refused(self):
        with self.assertRaises(config.ConfigError) as raised:
            self.cfg.activate({"proxmox.typo_key": "x"})
        self.assertIn("proxmox.typo_key", str(raised.exception))

    def test_a_wrongly_typed_override_is_refused(self):
        with self.assertRaises(config.ConfigError) as raised:
            self.cfg.activate({"knobs.scoring_vmid": "not-a-vmid"})
        self.assertIn("knobs.scoring_vmid", str(raised.exception))
        with self.assertRaises(config.ConfigError):
            self.cfg.activate({"proxmox.api_token": None})





class SshKeyPath(unittest.TestCase):
    """A relative profile path resolves against the checkout root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "proxmox").write_text("key")
        patch = mock.patch.object(config, "REPO_ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        config.reset()
        self.addCleanup(config.reset)

    def _resolve(self, value):
        with mock.patch.dict(os.environ, {"TEZ_SSH_PRIVATE_KEY_PATH": value}):
            return config.ssh_key_path()


    def test_a_repo_relative_path_resolves_against_the_checkout(self):
        self.assertEqual(self._resolve("proxmox"), self.root / "proxmox")


if __name__ == "__main__":
    unittest.main()
