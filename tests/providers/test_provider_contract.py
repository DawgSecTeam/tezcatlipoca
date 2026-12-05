"""Team-box creation forwards its source templates to the selected provider."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

import providers
from deploy_lib.phases import _estate


@pytest.mark.parametrize("platform", providers.KNOWN)
def test_team_box_phase_dispatches_to_selected_provider(platform):
    ctx = SimpleNamespace(platform=platform)
    sources = {"web": 1234}
    with patch.object(providers.resolve(platform), "apply_team_boxes", autospec=True) as apply:
        _estate.create_team_boxes(ctx, sources)
    apply.assert_called_once_with(ctx, sources)
