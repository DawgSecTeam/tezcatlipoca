import json
import os
from pathlib import Path

from config.config_ops import write_text_atomic
from common.comp_paths import resolve_comp_dir
from multinode.placement_record import activate_placement, read_placement
from common.utils import competition_name, load_compfile

from scrim import core
from scrim import endpoints
from scrim import procs
from scrim import red_link
from scrim import test_folder
from scrim.core import log
from red import badauto_config_ops


def _config_red_vmid(comp_dir):
    """badauto destroy acts on its config's red_vmid, not CLI args — reconcile against this."""
    return ((badauto_config_ops.load_config(comp_dir).get("deploy") or {})
            .get("red_vmid"))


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


def _red_vm_still_exists(vmid):
    """None (could not ask) counts as not-proven-gone, never as success."""
    if not vmid:
        return None
    try:
        from infra.client import live_vmids
        return int(vmid) in live_vmids()
    except Exception as e:                                  # noqa: BLE001 - reported
        log(f"WARNING: could not verify red01 vmid {vmid} is gone: {e}")
        return None


def _reclaim_unstamped_red(vmid, comp_path):
    from infra import red01
    name = competition_name(comp_path)
    placement = read_placement(comp_path)
    if placement:
        activate_placement(placement)
    return red01.reclaim_unstamped_red(vmid, comp_name=name or None, log=log)


def teardown_red(args, env):
    """Destroy red01 + its NAT, then prove THIS run's vmid is gone — a destroy that removed nothing must not read as success."""
    log("teardown: red01 + NAT")
    # Pull what red actually planted BEFORE destroy erases the VM: the artifact collector
    # skips every remaining red01 file once its first scp fails, so persistence evidence is fetched here.
    try:
        red_link.pull_red_state(args)
    except Exception as e:  # evidence capture must never block teardown
        log(f"WARNING: red state pull failed before teardown: {type(e).__name__}: {e}")
    comp_path = str(resolve_comp_dir(args.competition, getattr(args, "comp_dir", None)).resolve())
    configured = _config_red_vmid(comp_path)
    if args.red_vmid and configured and int(configured) != int(args.red_vmid):
        # non-fatal: badauto's identity guards are the authority on what is safe to delete
        log(f"WARNING: the comp config's deploy.red_vmid is {configured} but this run "
            f"deployed {args.red_vmid}; badauto destroy follows its config")
    # One retry: rc=1 can be a transient Proxmox task/API hiccup, and the fail-loud raise below
    # aborts the whole teardown mid-sequence. badauto's identity guards cap what a retry may delete.
    proc = None
    # --competition must equal the config's competition_dir — bad-auto cross-checks the two and
    # refuses a mismatch. --config only when it exists: missing, it silently uses built-in defaults (vmid 999).
    cmd = [core.local_python(), "-m", "badauto"]
    comp_cfg = badauto_config_ops.config_path(comp_path)
    # Without the comp's config, `badauto destroy` acts on the HOST's default config — another
    # session's box on a shared ops host. Skip outright; the vmid proof below still catches survivors.
    if comp_cfg.exists():
        cmd += ["--config", str(comp_cfg)]
        env = {k: v for k, v in env.items() if k != "BAuto_CONFIG"}
    elif not _manifest_red_vmid(args):
        log("teardown: red01 — this run staged no red agent (no per-comp bad-auto config, no "
            "recorded red vmid); skipping `badauto destroy` rather than falling back to the "
            "host's default bad-auto config")
        cmd = None
    if cmd:
        cmd += ["destroy", "--competition", comp_path, "--yes"]
    for attempt in ((1, 2) if cmd else ()):
        proc = procs.run(cmd, cwd=core.BAD_AUTO, env=env, timeout=900, check=False)
        if proc.returncode == 0:
            break
        if attempt == 1:
            log(f"WARNING: badauto destroy rc={proc.returncode} on attempt 1 — "
                f"retrying once before failing the teardown"
                + (f"; stderr: {(proc.stderr or '')[-300:]}" if proc.stderr else ""))
        else:
            # the test folder survives the harness crash and the archive carries it out of the worktree
            test_dir = getattr(args, "test_dir", None)
            if test_dir:
                try:
                    write_text_atomic(
                        Path(test_dir) / "bad-auto-destroy.log",
                        (proc.stdout or "") + "\n=== STDERR ===\n" + (proc.stderr or ""),
                        mode=0o600)
                except OSError as e:
                    log(f"WARNING: could not write bad-auto-destroy.log: {e}")
            raise RuntimeError(
                f"badauto destroy failed (rc={proc.returncode}) — red01 and its engine NAT "
                f"rules may still be up. stderr tail: {(proc.stderr or '(captured nothing)')[-500:]}. "
                f"Do not treat this run as torn down; fix and re-run "
                f"`python3 -m badauto destroy --competition {args.competition} --yes` in "
                f"{core.BAD_AUTO}, or destroy vmid {args.red_vmid} by hand and re-run "
                f"destroy-competition.py.")

    # Fallback order: one of these is the vmid `badauto destroy` acted on; an unknown vmid makes
    # the proof unverifiable. Never fall through to bad-auto's shared built-in vmid 999.
    state_vmid = None
    try:
        state_vmid = core.read_state(comp_path).get("scoring_vm_id")
    except Exception:                                        # noqa: BLE001 - best effort
        pass
    vmid = (args.red_vmid or _manifest_red_vmid(args) or configured
            or badauto_config_ops.red01_vmid_for(comp_path, state_vmid))
    still = _red_vm_still_exists(vmid)
    verdict = None
    if still:
        from infra import red01
        verdict = red01.occupant_verdict(vmid, competition_name(comp_path))
        if verdict == "foreign":
            log(f"  red01 vmid {vmid} now holds another competition's red01 "
                f"({red01.occupant_label(vmid)}) — this range's red01 is gone")
            still = False
        # badauto's identity guard will not touch a VM its deploy never stamped
        elif _reclaim_unstamped_red(vmid, comp_path):
            still = _red_vm_still_exists(vmid)
    if still:
        raise RuntimeError(
            f"badauto destroy reported success but vmid {vmid} is STILL PRESENT "
            f"({red01.occupant_label(vmid) if verdict else 'unattributable'}) — red01 "
            f"survived teardown EVEN AFTER the unstamped-red01 reclaim. This is the scale8 "
            f"soak's leak (red01 998 left running, "
            f"with the beacon controller and its LLM key, after the driver printed DONE). "
            f"Destroy vmid {vmid} before starting another run on this range.")
    if still is False:
        log(f"teardown: red01 vmid {vmid} confirmed gone")
    else:
        log(f"teardown: red01 vmid {vmid} could not be verified gone — check by hand "
            f"(badauto destroy exited 0)")
    return vmid


def run_range_teardown(args, *, evidence_done=False, red_vmid=None):
    """Same terminal teardown the standalone CLI runs, in-process; journalled harness steps skip re-running against dead boxes."""
    from teardown import Refusal
    from teardown.runner import record_evidence_done, run_terminal_teardown

    comp_dir = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None)).resolve()
    teams = json.loads((comp_dir / "teams.json").read_text())
    boxes = json.loads((comp_dir / "boxes.json").read_text())
    name, _, _ = load_compfile(comp_dir / "Compfile")
    # red01's absence proof is independent of the artifact outcome, so it is journalled either
    # way; only a collection that produced a record may let the plan skip its own artifact step
    record_evidence_done(comp_dir,
                         test_dir=getattr(args, "test_dir", None) if evidence_done else None,
                         red_vmid=red_vmid)
    try:
        report = run_terminal_teardown(
            comp_dir, teams, boxes, name, env={**os.environ}, log=log,
            # --keep-templates keeps the golden + engine templates (the mid-event mode), so
            # a practice run's next cycle reuses the exact artifacts it tested.
            full=not getattr(args, "keep_templates", False))
    except Refusal as r:
        raise RuntimeError(f"range teardown refused: {r}") from r
    if not report.clean:
        raise RuntimeError("range teardown did not come back clean:\n"
                           + report.render())


def stage_teardown(args, creds=None):
    tunnel = getattr(args, "red_tunnel", None)
    if hasattr(tunnel, "shutdown"):
        tunnel.shutdown()
        log("teardown: red LLM tunnel stopped")
    collected = None
    if creds:
        # The final red pull MUST land BEFORE the report is generated. The report grades
        # red's own world.json (footholds, artifact set, beacon score), but that pull used
        # to live only inside teardown_red — i.e. AFTER write_interaction_report — so the
        # report raced it and graded red's PREVIOUS state. Caught live: world.json
        # held 2 Windows footholds while the report written 2 s earlier read 0, and the
        # rehearsal's windows_footholds gate failed against a world that did not exist yet.
        try:
            red_link.pull_red_state(args)
        except Exception as e:  # evidence capture must never block teardown
            log(f"WARNING: red state pull failed before the report: {type(e).__name__}: {e}")
        # The collector owns the red01 pull now — one implementation shared with
        # destroy-competition.py (artifacts_lib/artifacts_ops.py's docstring: two callers must agree) —
        # and it MUST run before `badauto destroy` below, which erases red01. It never
        # raises: an unreachable red01 is recorded as `unreachable` in collection.json.
        collected = test_folder.collect_run_artifacts(args)
        test_folder.write_interaction_report(args)
    log("teardown: red01 + NAT")
    env = {**os.environ, "BAuto_LLM_API_KEY": endpoints.api_key(local=True)}
    red_vmid = teardown_red(args, env)
    if args.keep_range:
        log("--keep-range: leaving the competition range up")
        return
    if getattr(args, "keep_templates", False):
        log("--keep-templates: templates kept for this competition's next run "
            "(team boxes, engine and bridges still torn down)")
    log("teardown: competition range")
    run_range_teardown(args, evidence_done=bool(collected), red_vmid=red_vmid)
