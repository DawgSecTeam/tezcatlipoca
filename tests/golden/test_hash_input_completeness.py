"""Template stamps must cover the material build inputs transitively.

The engine/golden stamp decides whether a kept template is reused. Hashing only the entry
function's own body meant an edit to a helper (firewall units, sudoers shim, nakon prep) left the
stamp identical and the stale template silently reused.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
from engine import template_freeze
from deploy_lib import golden_plan


def _engine_hash():
    from engine.engine_bootstrap_ops import bootstrap_scoring_engine
    from engine.engine_identity_ops import clean_engine_for_template
    return template_freeze.code_hash(bootstrap_scoring_engine, clean_engine_for_template)


def _golden_hash():
    return template_freeze.code_hash(
        golden_plan.build_golden_set, golden_plan._APT_PREP_BODY,
        golden_plan._apt_prep_script)


def _edited_source(target_name):
    original = template_freeze._source

    def patched(function):
        source = original(function)
        name = getattr(function, "__name__", "")
        return source + "\n# material edit" if name == target_name else source

    return mock.patch.object(template_freeze, "_source", side_effect=patched)


class HashCompletenessTest(unittest.TestCase):
    def test_stamps_are_deterministic(self):
        self.assertEqual(_engine_hash(), _engine_hash())
        self.assertEqual(_golden_hash(), _golden_hash())

    def test_editing_engine_firewall_callee_moves_the_engine_stamp(self):
        baseline = _engine_hash()
        with _edited_source("_install_firewall_and_healthcheck"):
            self.assertNotEqual(baseline, _engine_hash())

    def test_editing_the_quotient_inject_patch_moves_the_engine_stamp(self):
        baseline = _engine_hash()
        with _edited_source("_patch_quotient_injects_cmd"):
            self.assertNotEqual(baseline, _engine_hash())

    def test_editing_a_golden_callee_moves_the_golden_stamp(self):
        baseline = _golden_hash()
        with _edited_source("setup_ubuntu_auth"):
            self.assertNotEqual(baseline, _golden_hash())

    def test_an_unrelated_edit_does_not_move_either_stamp(self):
        engine_baseline, golden_baseline = _engine_hash(), _golden_hash()
        with _edited_source("_tcp_probe_cmd"):  # verifier code, not in a template path
            self.assertEqual(engine_baseline, _engine_hash())
            self.assertEqual(golden_baseline, _golden_hash())

    def test_script_text_constants_are_material_input(self):
        from engine import engine_bootstrap_ops as bootstrap
        baseline = _engine_hash()
        original = bootstrap._QUOTIENT_INJECTS_PY
        try:
            bootstrap._QUOTIENT_INJECTS_PY = original + "\n# edited script"
            self.assertNotEqual(baseline, _engine_hash())
        finally:
            bootstrap._QUOTIENT_INJECTS_PY = original


if __name__ == "__main__":
    unittest.main()
