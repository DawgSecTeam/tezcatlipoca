"""F-074 — engine-recovery must clear the resume flags BEFORE it wipes the scoring DB.

A tail failure after the template clone used to leave `seeded/engine_unpaused/injects_created`
in the state document, so the documented `--from-phase 8` re-seed skipped every step and the
range stayed "live" over an empty DB. The flags now reset in the destructive step's own
pre-write; a crash can no longer leave "empty DB + seeded".
"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from estate import state as estate_state  # noqa: E402
from redeploy import redeploy_engine_ops  # noqa: E402

STALE_FLAGS = {"seeded": True, "engine_unpaused": True, "injects_created": True,
               "injects_fingerprint": "old", "portal_up": True}


def _comp(tmp):
    comp = Path(tmp) / "competitions" / "rec"
    comp.mkdir(parents=True)
    document = estate_state.EstateState.load(comp)
    document.absorb({"run_id": "run-abc12345", "scoring_vm_id": 1234,
                     "engine_template_vmid": 1334, "postgres_password": "pg",
                     "redis_password": "redis", "admin_password": "adm", **STALE_FLAGS})
    document.save()
    return comp


def _run(comp, push=None):
    with mock.patch.object(redeploy_engine_ops, "acquire_engine_lock"), \
            mock.patch.object(redeploy_engine_ops, "args_yes_engine_recovery",
                              return_value=True), \
            mock.patch.object(redeploy_engine_ops, "stored_template_hash",
                              return_value=""), \
            mock.patch.object(redeploy_engine_ops, "_replace_engine"), \
            mock.patch.object(redeploy_engine_ops, "_address_engine"), \
            mock.patch.object(redeploy_engine_ops, "forget_engine_host_key"), \
            mock.patch.object(redeploy_engine_ops, "wait_for_ssh", return_value=True), \
            mock.patch.object(redeploy_engine_ops, "stages_red", return_value=False), \
            mock.patch.object(redeploy_engine_ops, "prepare_engine_from_template"), \
            mock.patch.object(redeploy_engine_ops, "push_event_conf", push), \
            mock.patch.object(redeploy_engine_ops, "ensure_nat_forwarding"), \
            mock.patch.object(redeploy_engine_ops.pipeline_api, "engine_ctx",
                              return_value={"scoring_engine_ip": "10.0.0.9",
                                            "ssh_key_path": "/k", "vm_username": "ops"}), \
            mock.patch.object(redeploy_engine_ops.config, "active",
                              return_value=SimpleNamespace(
                                  proxmox=SimpleNamespace(node="n1"))):
        return redeploy_engine_ops.engine_recovery(
            "rec", comp, {}, [], estate_state.load_flat(comp))


class RecoveryResetsBeforeWipe(unittest.TestCase):

    def test_a_tail_failure_leaves_the_flags_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp)
            with self.assertRaises(RuntimeError):
                _run(comp, push=mock.Mock(side_effect=RuntimeError("event.conf push failed")))
            stored = estate_state.load_flat(comp)
        for flag in STALE_FLAGS:
            self.assertNotIn(flag, stored)

    def test_a_successful_recovery_clears_the_marker_and_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp)
            self.assertTrue(_run(comp, push=mock.Mock()))
            stored = estate_state.load_flat(comp)
        for flag in STALE_FLAGS:
            self.assertNotIn(flag, stored)
        self.assertNotIn("engine_recovery_in_progress", stored)

    def test_the_reset_is_persisted_before_the_destructive_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = _comp(tmp)
            seen = {}

            def _replace(comp_dir, state, teams, boxes):
                # the DB wipe is about to happen; the document must already say "not seeded"
                seen.update(estate_state.load_flat(comp_dir))

            with mock.patch.object(redeploy_engine_ops, "_replace_engine",
                                   side_effect=_replace):
                with mock.patch.object(redeploy_engine_ops, "acquire_engine_lock"), \
                        mock.patch.object(redeploy_engine_ops, "args_yes_engine_recovery",
                                          return_value=True), \
                        mock.patch.object(redeploy_engine_ops, "stored_template_hash",
                                          return_value=""), \
                        mock.patch.object(redeploy_engine_ops, "_address_engine"), \
                        mock.patch.object(redeploy_engine_ops, "forget_engine_host_key"), \
                        mock.patch.object(redeploy_engine_ops, "wait_for_ssh",
                                          return_value=True), \
                        mock.patch.object(redeploy_engine_ops, "stages_red",
                                          return_value=False), \
                        mock.patch.object(redeploy_engine_ops, "prepare_engine_from_template"), \
                        mock.patch.object(redeploy_engine_ops, "push_event_conf"), \
                        mock.patch.object(redeploy_engine_ops, "ensure_nat_forwarding"), \
                        mock.patch.object(redeploy_engine_ops.pipeline_api, "engine_ctx",
                                          return_value={"scoring_engine_ip": "10.0.0.9",
                                                        "ssh_key_path": "/k",
                                                        "vm_username": "ops"}), \
                        mock.patch.object(redeploy_engine_ops.config, "active",
                                          return_value=SimpleNamespace(
                                              proxmox=SimpleNamespace(node="n1"))):
                    redeploy_engine_ops.engine_recovery(
                        "rec", comp, {}, [], estate_state.load_flat(comp))
        self.assertNotIn("seeded", seen)
        self.assertTrue(seen.get("engine_recovery_in_progress"))


if __name__ == "__main__":
    unittest.main()
