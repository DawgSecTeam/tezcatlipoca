import json
import os
import shutil
from pathlib import Path

from common.comp_paths import resolve_comp_dir
from common.utils import competition_name, load_compfile

from scrim import core
from scrim import red_link
from scrim import test_folder
from scrim.core import log


def _manifest_red_vmid(args):
    test_dir = getattr(args, "test_dir", None)
    if not test_dir:
        return None
    try:
        from artifacts_lib import artifacts_ops
        red = ((artifacts_ops.load_manifest(test_dir).get("agents") or {})
               .get("red") or {})
        return red.get("vmid") or None
    except Exception:                                        # noqa: BLE001 - best effort
        return None


# None (could not ask) counts as not-proven-gone, never as success.
def _red_vm_still_exists(vmid):
    if not vmid:
        return None
    try:
        from infra.client import live_vmids
        return int(vmid) in live_vmids()
    except Exception as e:                                  # noqa: BLE001 - reported
        log(f"WARNING: could not verify red01 vmid {vmid} is gone: {e}")
        return None


def teardown_red(args, env):
    log("teardown: red01 + the red segment rules")
    try:
        red_link.pull_red_state(args, only_missing=True)
    except Exception as e:                                   # noqa: BLE001 - never blocks
        log(f"WARNING: red state pull failed before teardown: {type(e).__name__}: {e}")
    comp_path = str(resolve_comp_dir(args.competition,
                                     getattr(args, "comp_dir", None)).resolve())
    from estate import config as estate_config
    from infra.ownership import Ownership
    from red import red01_ops, tlaloc_ops
    identity = red01_ops.recorded_identity(comp_path)
    flat = {}
    try:
        flat = core.read_state(comp_path) or {}
    except Exception:                                        # noqa: BLE001 - optional
        pass
    vmid = (args.red_vmid or identity.get("vmid") or _manifest_red_vmid(args)
            or (flat.get("red") or {}).get("vmid"))
    if not vmid:
        log("teardown: red01 — this run recorded no red01; nothing to destroy")
        return None
    tlaloc_ops.destroy_tlaloc_red(
        comp_path,
        ownership=Ownership(competition_name(comp_path), flat.get("run_id") or ""),
        engine_ip=flat.get("engine_mgmt_ip") or "",
        engine_user=estate_config.active().engine.username,
        ssh_key=core.ssh_key_path(), env=env, red_ip=identity.get("ip"), vmid=vmid)
    still = _red_vm_still_exists(vmid)
    if still:
        raise RuntimeError(f"red01 vmid {vmid} is STILL PRESENT after destroy — the "
                           f"range is not torn down")
    if still is None:
        log(f"teardown: red01 vmid {vmid} could not be verified gone — check by hand")
    else:
        log(f"teardown: red01 vmid {vmid} confirmed gone")
    return vmid


def run_range_teardown(args, *, evidence_done=False, red_vmid=None):
    from teardown import Refusal
    from teardown.runner import record_evidence_done, run_terminal_teardown

    comp_dir = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None)).resolve()
    teams = json.loads((comp_dir / "teams.json").read_text())
    boxes = json.loads((comp_dir / "boxes.json").read_text())
    name, _, _ = load_compfile(comp_dir / "Compfile")
    record_evidence_done(comp_dir,
                         test_dir=getattr(args, "test_dir", None) if evidence_done else None,
                         red_vmid=red_vmid)
    try:
        report = run_terminal_teardown(
            comp_dir, teams, boxes, name, env={**os.environ}, log=log,
            full=not getattr(args, "keep_templates", False))
    except Refusal as r:
        raise RuntimeError(f"range teardown refused: {r}") from r
    if not report.clean:
        raise RuntimeError("range teardown did not come back clean:\n"
                           + report.render())


def flush_evidence(args):
    ev_dir = os.environ.get("TEZ_EVIDENCE_DIR")
    test_dir = getattr(args, "test_dir", None)
    if not ev_dir or not test_dir:
        return None
    src = Path(test_dir)
    if not src.is_dir():
        return None
    dest = Path(ev_dir) / src.name
    try:
        src_r, dest_r = src.resolve(), dest.resolve()
        if src_r == dest_r or dest_r.is_relative_to(src_r):
            return None
        shutil.copytree(str(src), str(dest), dirs_exist_ok=True)
    except Exception as e:                                    # noqa: BLE001
        log(f"WARNING: evidence flush failed ({type(e).__name__}: {e}) — destroy proceeds")
        return None
    n = sum(1 for p in dest.rglob("*") if p.is_file())
    log(f"evidence flush: {n} file(s) -> {dest} (survives the comp-workspace destroy)")
    return dest


def stage_teardown(args, creds=None):
    tunnel = getattr(args, "red_tunnel", None)
    if hasattr(tunnel, "shutdown"):
        tunnel.shutdown()
        log("teardown: red LLM tunnel stopped")
    collected = None
    if creds:
        try:
            red_link.pull_red_state(args)
        except Exception as e:
            log(f"WARNING: red state pull failed before the report: {type(e).__name__}: {e}")
        collected = test_folder.collect_run_artifacts(args)
        test_folder.write_interaction_report(args)
        red_link.clear_red_staging(args)
    # Flush evidence BEFORE destroy: the comp workspace holding the test folder is what destroy deletes.
    flush_evidence(args)
    log("teardown: red01 + NAT")
    if args.keep_range:
        log("--keep-range: leaving the competition range up (red01 and its segment kept)")
        return
    red_vmid = teardown_red(args, dict(os.environ))
    if getattr(args, "keep_templates", False):
        log("--keep-templates: templates kept for this competition's next run "
            "(team boxes, engine and bridges still torn down)")
    log("teardown: competition range")
    run_range_teardown(args, evidence_done=bool(collected), red_vmid=red_vmid)
