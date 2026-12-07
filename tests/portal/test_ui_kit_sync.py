import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "sync-ui-kit.py"


def _load_sync_module():
    spec = importlib.util.spec_from_file_location("sync_ui_kit", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_portal_ui_kit_matches_manifest_and_dashboard():
    mod = _load_sync_module()
    # Always verify vendored files match their manifest (catches direct edits to portal copy).
    errors = mod.check(source=None)
    assert not errors, "\n".join(errors)

    # When the sibling dashboard repo has web/src/ui-kit, also verify zero drift across repos.
    sibling_kit = REPO_ROOT.parent / "tezcatlipoca-dashboard" / "web" / "src" / "ui-kit"
    if sibling_kit.is_dir():
        drift = mod.check(source=sibling_kit)
        assert not drift, "\n".join(drift)
