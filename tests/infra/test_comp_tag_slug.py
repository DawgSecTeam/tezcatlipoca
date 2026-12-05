"""The collision preflight compares the comp tag against tags written by
ownership_tags (slugged); a raw f-string refused this competition's own kept
templates (live: cde-2026 fresh deploy over its kept goldens)."""

import pytest

from common.constants import comp_tag, ownership_tags


@pytest.mark.parametrize(("name", "expected"), [
    ("CDE-2026", "comp-cde-2026"),
    ("CDE 2026", "comp-cde-2026"),
    ("scrim-one", "comp-scrim-one"),
])
def test_collision_and_ownership_tags_agree(name, expected):
    assert comp_tag(name) == expected
    assert expected in ownership_tags(name, "run-x")
