"""Redeploy a subset of a live competition's boxes (rollback-ready/base, reconfigure, rebuild)."""

import argparse
import os
from pathlib import Path

import urllib3
from dotenv import load_dotenv

import pipeline_api
from common.comp_paths import comps_root, resolve_comp_dir
from common.constants import SNAP_BASE, SNAP_READY
from nakonops.nakon_lock_ops import acquire_engine_lock, release_engine_lock
from infra.client import proxmox_api
from infra.lifecycle import snapshot_support_hint
from infra.ownership import parse_vm_tags
from common.targets import describe_target
from redeploy.redeploy_engine_ops import engine_recovery, reseed_event
from redeploy.redeploy_gate_ops import load_deployed_range, range_identity
from redeploy.redeploy_context import RedeployContext
from redeploy.redeploy_light_ops import mode_reconfigure, mode_resync, mode_rollback
from redeploy.redeploy_plant_ops import prepare_nakon_assets
from redeploy.redeploy_rebuild_ops import mode_rebuild
from redeploy.redeploy_reset_ops import mode_prepared, mode_reset
from redeploy.redeploy_select_ops import select_targets
from common.utils import competition_name, load_compfile, pick_competition, valid_comp_name
from estate import config

ENV_PATH = Path(__file__).resolve().parent / ".env"
if not os.environ.get("TEZ_TEST_OFFLINE"):
    load_dotenv(ENV_PATH)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Only reset returns per-box levels; the rest report just the boxes they touched.
MODES = {
    "rollback-ready": lambda t, r, cfg, bundle: (
        mode_rollback(t, r, SNAP_READY, cfg, bundle, reconfigure=False), None),
    "rollback-base": lambda t, r, cfg, bundle: (
        mode_rollback(t, r, SNAP_BASE, cfg, bundle, reconfigure=True), None),
    "reconfigure": lambda t, r, cfg, bundle: (mode_reconfigure(t, r, cfg, bundle), None),
    "resync": lambda t, r, cfg, bundle: (mode_resync(t, r), None),
    "reset": lambda t, r, cfg, bundle: mode_reset(t, r),
    "prepared": lambda t, r, cfg, bundle: mode_prepared(t, r),
    "rebuild": lambda t, r, cfg, bundle: (mode_rebuild(t, r, cfg, bundle), None),
}


def main():
    parser = argparse.ArgumentParser(
        description="Redeploy a subset of a live competition's boxes without tearing down the "
                    "range. Selection flags combine with AND; with none given, every box in "
                    "the competition is selected.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  # one team's boxes, back to the state the competition started in
  redeploy-competition.py --competition <comp-id> --teams 3

  # one box for one team
  redeploy-competition.py --competition <comp-id> --teams 3 --boxes web01

  # one team's linux boxes, rebuilt from tz-base and re-planted by Nakon
  redeploy-competition.py --competition <comp-id> --teams 3 --platform linux \\
      --mode rollback-base

  # see what would be touched, change nothing
  redeploy-competition.py --competition <comp-id> --teams 3 --dry-run

  # one box, cheapest reset that works (rollback -> replant -> rebuild as needed)
  redeploy-competition.py --competition <comp-id> --teams 3 --boxes web01 --mode reset
""",
    )
    parser.add_argument("--competition", help="Competition ID (competitions/<id>). Omit for a "
                                              "menu of deployed competitions.")
    parser.add_argument("--comp-dir", dest="comp_dir", default=None,
                        help="path to the competition's dir (wins over --competition "
                             "resolution under the comps root)")
    parser.add_argument("--teams", help="Comma-separated teams: 'team2', '2' or the subnet "
                                        "identifier '102' all select the same team.")
    parser.add_argument("--boxes", help="Comma-separated box names from boxes.json, e.g. "
                                        "'web01,db01'.")
    parser.add_argument("--platform", choices=["linux", "windows"],
                        help="Only boxes whose template is this platform.")
    parser.add_argument("--mode", default="rollback-ready",
                        choices=["rollback-ready", "rollback-base", "reconfigure", "rebuild",
                                 "resync", "engine-recovery", "reset", "prepared"],
                        help="What to do to the selected boxes (default: rollback-ready). "
                             "prepared = the whole range back to its prepared restore points "
                             "(boxes, red01, engine) for a round rerun; re-arm with "
                             "competition-ops.py start. "
                             "resync = align credentials with the engine and re-set box "
                             "passwords via the guest agent, touching nothing else. "
                             "engine-recovery = re-clone the engine VM from the engine "
                             "template (fresh empty scoring DB; re-seed with "
                             "--from-phase 8); ignores box selection flags. "
                             "reset = cheapest-that-works ladder per box: tz-ready "
                             "rollback, then tz-base rollback + replant, then golden "
                             "rebuild — escalating only the boxes each rung leaves "
                             "unhealthy, and reporting what each box ended up with.")
    parser.add_argument("--dry-run", action="store_true", dest="dry_run",
                        help="Print the resolved targets and their snapshots, then exit.")
    parser.add_argument("--yes", action="store_true", help="Skip the confirmation prompt.")
    parser.add_argument("--reset-event", action="store_true", dest="reset_event",
                        help="With rollback-ready/rollback-base: also restart the event from the "
                             "engine template (fresh scoring DB) and re-run phase 7, so scores "
                             "reset and injects re-open anchored at now. Use for scrim reruns.")
    args = parser.parse_args()

    comp_name = args.competition
    if comp_name is not None and not valid_comp_name(comp_name):
        raise SystemExit(f"  ERROR: invalid competition name {comp_name!r} — use "
                         "[a-z0-9._-], no path separators.")
    if not comp_name and not args.comp_dir:
        candidates = [
            p.name for p in sorted(comps_root().iterdir())
            if p.is_dir() and (p / "Compfile").exists() and (p / "teams.json").exists()
        ]
        if not candidates:
            raise SystemExit("No deployed competitions found (need Compfile + teams.json).")
        comp_name = pick_competition(candidates, label="deployed",
                                     action="Select a competition to redeploy from")
        if comp_name is None:
            raise SystemExit("Quitting.")

    comp_dir = resolve_comp_dir(comp_name, args.comp_dir)
    # Display only (ownership: the state document); without this a --comp-dir run prints "comp".
    comp_name = comp_name or competition_name(comp_dir)

    # The ambient estate identity follows the recorded platform; an unreadable workspace
    # defaults to proxmox, so a missing identity refuses before anything else runs.
    import providers
    providers.require_identity(providers.platform_from_state(comp_dir))

    if not comp_dir.is_dir():
        raise SystemExit(f"  ERROR: no such competition: {comp_dir}")

    name, _scenario, difficulty = load_compfile(comp_dir / "Compfile")
    teams, boxes, state, state_path = load_deployed_range(comp_dir)

    # Multi-node: the placement record is authoritative — activate before any node-scoped call.
    from multinode.placement_record import activate_placement, read_placement
    placement = read_placement(comp_dir)
    if placement:
        activate_placement(placement)

    if args.mode == "engine-recovery":
        engine_recovery(name, comp_dir, teams, boxes, state, assume_yes=args.yes)
        return
    if args.reset_event and args.mode not in ("rollback-ready", "rollback-base", "reset"):
        raise SystemExit("  ERROR: --reset-event only applies to rollback-ready/rollback-base/reset.")

    targets = select_targets(comp_dir, teams, boxes, args)
    if not targets:
        raise SystemExit("  No boxes matched the given filters — nothing to do.")

    node = config.active().proxmox.node
    ctx = pipeline_api.engine_ctx(comp_dir)
    rctx = RedeployContext(
        comp_dir=comp_dir, name=name, comp_name=comp_name, node=node,
        teams=teams, boxes=boxes, difficulty=difficulty, state=state,
        state_path=state_path, ctx=ctx)

    print(f"\n{'='*64}")
    print(f"  Redeploy — {name} ({comp_name})")
    print(f"  {range_identity(state, node)}")
    print(f"{'='*64}")
    print(f"  Mode: {args.mode}")
    print(f"  {len(targets)} of {len(teams) * len(boxes)} box(es) selected:\n")
    # The restore points are the provider's: PVE lists snapshots by node/vmid, gcp lists
    # machine images by label, and a PVE call with the zone as a node 500s every gcp run here.
    from redeploy.redeploy_reset_ops import _is_gcp, _points
    snaps_by_box = {}
    for t in targets:
        tnode = t.get("node") or node
        snaps = _points(rctx, t)
        snaps_by_box[t["vm_name"]] = snaps
        have = ", ".join(sorted(snaps)) if snaps else "none"
        if _is_gcp(rctx):
            print(f"    {describe_target(t)}  [points: {have}]")
            continue
        try:
            cfg = proxmox_api("GET", f"/nodes/{tnode}/qemu/{t['vmid']}/config")["data"]
            tags = ", ".join(sorted(parse_vm_tags(cfg.get("tags")))) or "UNTAGGED"
        except Exception:
            tags = "?"
        print(f"    {describe_target(t)}  [snapshots: {have}]  [tags: {tags}]")
    print()

    if args.mode == "reset":
        print("  reset ladder — cheapest rung each box would start at:")
        for t in targets:
            snaps = snaps_by_box[t["vm_name"]]
            if SNAP_READY in snaps:
                first = f"1/3 ('{SNAP_READY}' rollback)"
            elif SNAP_BASE in snaps:
                first = f"2/3 ('{SNAP_BASE}' rollback + replant)"
            else:
                first = "3/3 golden rebuild — no usable snapshots"
            print(f"    {t['team_key']}/{t['box_name']}: rung {first}")
        print()

    if args.dry_run:
        print("  --dry-run: nothing was changed.")
        return

    needed = {"rollback-ready": SNAP_READY, "rollback-base": SNAP_BASE}.get(args.mode)
    if needed:
        missing = [t for t in targets if needed not in snaps_by_box[t["vm_name"]]]
        if missing:
            print(f"  ERROR: {len(missing)} selected box(es) have no '{needed}' snapshot:")
            for t in missing:
                print(f"    {describe_target(t)}")
            if _is_gcp(rctx):
                print("\n  A gcp point is a machine image named after the instance; a range "
                      "without it never reached the deploy's snapshot phase.")
            else:
                print("\n  " + snapshot_support_hint(missing[0].get("node") or node,
                                                    missing[0]["vmid"]))
            raise SystemExit(1)

    if not args.yes:
        if args.mode not in ("reconfigure", "resync"):
            print("  This DISCARDS everything the defending team(s) have done to these boxes.")
        answer = input(f"  Redeploy {len(targets)} box(es) in mode '{args.mode}'? [y/N] ").strip()
        if answer.lower() not in ("y", "yes"):
            print("  Cancelled — nothing was changed.")
            return

    acquire_engine_lock(int(state.get("scoring_vm_id") or 1000))

    nakon_config_path = nakon_bundle = None
    if args.mode in ("rollback-base", "reconfigure", "rebuild"):
        # mode_reset prepares these lazily; a reset settling at tz-ready must not demand unused stage files.
        nakon_config_path, nakon_bundle = prepare_nakon_assets(comp_dir, boxes)

    done, levels = MODES[args.mode](targets, rctx, nakon_config_path, nakon_bundle)

    if args.reset_event:
        print("\n  --reset-event: restarting the event from the engine template...")
        if engine_recovery(name, comp_dir, teams, boxes, state, assume_yes=True):
            release_engine_lock()  # the reseed child takes the engine lock itself
            reseed_event(comp_dir)

    print(f"\n{'='*64}")
    print(f"  Redeployed {len(done)} box(es) in mode '{args.mode}'")
    print(f"{'='*64}")
    for t in done:
        print(f"    {describe_target(t)}")
    print(f"\n  Verify with: python3 verify-competition.py competitions/{comp_name}")
    print(f"  Scoreboard:  http://{ctx['scoring_engine_ip']}")


if __name__ == "__main__":
    main()
