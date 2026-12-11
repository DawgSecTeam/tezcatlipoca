"""Teardown CLI: a thin shim over the teardown package (docs/internals.md#teardown)."""

import json
import os
import sys
from pathlib import Path

import urllib3
from dotenv import load_dotenv

from teardown import Refusal
from engine.template_freeze import frozen_state
from estate import state as estate_state
from common.comp_paths import comps_root, resolve_comp_dir
from common.utils import competition_name, load_compfile, pick_competition

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ENV_PATH = Path(__file__).resolve().parent / ".env"
if not os.environ.get("TEZ_TEST_OFFLINE"):
    load_dotenv(ENV_PATH)


def load_destroyable_competitions():
    return [
        p.name
        for p in sorted(comps_root().iterdir())
        if p.is_dir()
        and (p / "Compfile").exists()
        and (
            ((p / "teams.json").exists() and (p / "boxes.json").exists())
            or bool((estate_state.read_flat(p) or {}).get("run_id"))
        )
    ]


# Orphan's comp dir is gone: the caller names comp + run tags and the VM's own tag set is the proof.
def orphan_reclaim(args):
    from estate import config
    from teardown import orphan_ops
    import providers

    if not (args.orphan_comp and args.orphan_run):
        print("  --orphan-comp and --orphan-run must be given together.")
        return 1
    run_tag = args.orphan_run
    if not run_tag.startswith("run-"):
        print(f"  '{run_tag}' is not a run tag — pass the tag itself (run-<8hex>), "
              f"not the bare id.")
        return 1
    # A FROZEN record refuses the reclaim BEFORE the prompt and before any dispatch: the
    # templates it protects are the verified artifacts the event runs on (F-064).
    try:
        orphan_ops.refuse_frozen_reclaim(
            args.orphan_comp, run_tag,
            allow_templates=args.allow_templates,
            end_of_competition=getattr(args, "end_of_competition", False))
    except Refusal as r:
        print(f"\n  REFUSED — {r}")
        return 1
    platform = providers.platform_from_env(getattr(args, "platform", None), {})
    if platform == providers.GCP:
        providers.require_identity(providers.GCP)
        print("─── Orphan reclaim (GCP) " + "─" * 37)
        print(f"  Target      : {providers.endpoint_label(providers.GCP)}")
        print(f"  Ownership   : tz-comp={args.orphan_comp} + tz-run={run_tag}")
        print("  Templates   : " + ("destroyed too" if args.allow_templates
                                    else "kept (--allow-templates to include)"))
        print()
        try:
            orphan_ops.refuse_when_state_exists(args.orphan_comp, run_tag)
            if not args.yes:
                typed = input(f"  Type the run tag to confirm ({run_tag}): ").strip()
                if typed != run_tag:
                    print("Cancelled — nothing was destroyed.")
                    return 0
            result = orphan_ops.reclaim_gcp(
                args.orphan_comp, run_tag,
                allow_templates=args.allow_templates,
                end_of_competition=getattr(args, "end_of_competition", False))
        except Refusal as r:
            print(f"\n  REFUSED — {r}")
            return 1
        print("\n─── Result " + "─" * 52)
        print(f"  scanned      : {result['scanned']} resource(s) in {result['zone']}")
        for row in result["destroyed"]:
            print(f"  destroyed    : {row['role']} {row['name']}")
        for row in result["kept_templates"]:
            print(f"  kept         : {row['role']} {row['name']} (pass --allow-templates)")
        for note in result["notes"]:
            print(f"  note         : {note}")
        if result["remaining"]:
            print(f"  NOT CLEAN    : still present: {result['remaining']} — re-run to retry")
            return 1
        print("  estate clean for this ownership set.")
        return 0
    config.require_proxmox_identity()
    # A orphaned range can span every node its deploy reached: reclaiming only the ambient
    # node left the satellite VMs and their jump behind, and reported a clean result.
    node = config.active().proxmox.node
    # A range spans every node its deploy reached (nodes.json); reclaiming only the ambient
    # node left the satellite VMs and their jump behind and reported a clean result.
    from multinode.nodes_config import load_nodes_config
    records, _problems = load_nodes_config()
    nodes = list(dict.fromkeys([node] + [r.node for r in records or []]))
    print("─── Orphan reclaim " + "─" * 43)
    print(f"  Node(s)     : {', '.join(nodes)}")
    print(f"  Ownership   : tezcatlipoca + comp-{args.orphan_comp} + {run_tag}")
    print("  Templates   : " + ("destroyed too" if args.allow_templates
                                else "kept (--allow-templates to include)"))
    print()
    try:
        orphan_ops.refuse_when_state_exists(args.orphan_comp, run_tag)
        if not args.yes:
            typed = input(f"  Type the run tag to confirm ({run_tag}): ").strip()
            if typed != run_tag:
                print("Cancelled — nothing was destroyed.")
                return 0
        result = orphan_ops.reclaim(
            args.orphan_comp, run_tag, node=node, nodes=nodes,
            allow_templates=args.allow_templates,
            end_of_competition=getattr(args, "end_of_competition", False))
    except Refusal as r:
        print(f"\n  REFUSED — {r}")
        return 1

    print("\n─── Result " + "─" * 52)
    # `scanned` tells "nothing matched" from "wrong node": a no-op must not read as a clean estate.
    print(f"  scanned      : {result['scanned']} guest(s) on {', '.join(result['nodes'])}")
    for row in result["destroyed"]:
        print(f"  destroyed    : vmid {row['vmid']} ({row['name']}) — {row['role']}")
    for row in result["kept_templates"]:
        print(f"  kept         : vmid {row['vmid']} ({row['name']}) — {', '.join(row['role'])} "
              f"(pass --allow-templates)")
    for note in result["notes"]:
        print(f"  note         : {note}")
    if result["remaining"]:
        print(f"  NOT CLEAN    : still present: {result['remaining']} — re-run to retry")
        return 1
    print("  estate clean for this ownership set.")
    return 0


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Destroy a deployed competition. Default is a FULL teardown "
                    "(golden + engine templates included) — exit 0 means nothing of "
                    "this deploy is left. --teams-only keeps the templates for the "
                    "next run of the SAME competition; goldens never carry across "
                    "competitions. A FROZEN competition requires "
                    "--end-of-competition.")
    parser.add_argument("--competition", metavar="NAME",
                        help="competition directory under competitions/ (skips the picker)")
    parser.add_argument("--comp-dir", dest="comp_dir", default=None,
                        help="path to the competition's dir (wins over --competition "
                             "resolution under the comps root)")
    parser.add_argument("--yes", action="store_true",
                        help="skip the type-the-ID confirmation (for scripted teardown)")
    parser.add_argument("--teams-only", action="store_true", dest="teams_only",
                        help="mid-event mode: destroy the team boxes but KEEP the "
                             "golden + engine templates (the next deploy reuses them "
                             "by hash)")
    parser.add_argument("--end-of-competition", action="store_true", dest="end_of_competition",
                        help="required when the competition is FROZEN — an accidental "
                             "teardown of the verified templates mid-event must be "
                             "impossible")
    parser.add_argument("--keep-red", action="store_true", dest="keep_red",
                        help="do not destroy the range's red01 (default: destroy it — it is "
                             "not estate-managed and survives the range otherwise)")
    parser.add_argument("--artifacts-timeout", type=int, default=45, metavar="SEC",
                        dest="artifacts_timeout",
                        help="Per-file timeout for the artifact pull (default 45s). The pull "
                             "never blocks the destroy; it warns and proceeds.")
    parser.add_argument("--team", metavar="TEAM", default=None,
                        help="mid-event team removal: destroy THIS team's clones, deactivate "
                             "it in Quotient and revoke its logins — the rest of the range "
                             "(other teams, engine, templates) is never addressed. Refuses "
                             "anything not owned by this deploy's run id.")
    parser.add_argument("--orphan-comp", metavar="NAME", dest="orphan_comp", default=None,
                        help="orphan reclaim: the competition name behind the VM tags "
                             "(tag comp-<NAME>), for a run whose comp dir is gone")
    parser.add_argument("--orphan-run", metavar="TAG", dest="orphan_run", default=None,
                        help="orphan reclaim: the deploy's run tag verbatim, e.g. run-1a2b3c4d")
    parser.add_argument("--allow-templates", action="store_true", dest="allow_templates",
                        help="orphan reclaim: also destroy this run's golden + engine-template "
                             "VMs (irreversible; a FROZEN record found in any visible comps "
                             "root still refuses without --end-of-competition)")
    parser.add_argument("--platform", choices=("proxmox", "gcp"), default=None,
                        help="orphan reclaim: target platform (defaults to TEZ_PLATFORM or proxmox)")
    args = parser.parse_args()

    print("=" * 64)
    print("  COMPETITION TEARDOWN")
    print("=" * 64)

    if args.orphan_comp or args.orphan_run:
        sys.exit(orphan_reclaim(args))

    if args.comp_dir:
        comp_dir = resolve_comp_dir(comp_dir=args.comp_dir)
        competition = args.competition or competition_name(comp_dir)
    else:
        competitions = load_destroyable_competitions()
        if not competitions:
            print("No destroyable competitions found.")
            print("(Competitions must have been deployed with create-competition.py")
            print("after teams.json support was added to qualify.)")
            sys.exit()

        if args.competition:
            if args.competition not in competitions:
                print(f"'{args.competition}' is not a destroyable competition. Found: {', '.join(competitions)}")
                sys.exit(1)
            competition = args.competition
        else:
            competition = pick_competition(competitions, label="destroyable", action="Select a competition to destroy")
        if competition is None:
            print("Quitting.")
            sys.exit()

        comp_dir = resolve_comp_dir(competition)

    # A live scrim owns this range; refuse before any destructive step.
    from scrim import lock_ops
    holder = lock_ops.lock_holder(comp_dir)
    if holder:
        print(f"\n  REFUSED — a scrim is running on this workspace "
              f"(pid {holder.get('pid')}, since {holder.get('started') or '?'}).")
        print(f"  It owns red01, the fire-test target and the Quotient session; destroying "
              f"the range under it erases its event. Wait for it to finish or cancel its run.")
        sys.exit(1)

    # The ambient estate identity follows the recorded platform, once the workspace is known.
    import providers
    providers.require_identity(providers.platform_from_state(comp_dir))

    name, scenario, difficulty = load_compfile(comp_dir / "Compfile")
    missing = [f for f in ("teams.json", "boxes.json") if not (comp_dir / f).exists()]
    if missing and not estate_state.load_flat(comp_dir).get("run_id"):
        if estate_state.EstateState.load(comp_dir).resources():
            refusal = Refusal(
                saw=f"{comp_dir} has no {', '.join(missing)}",
                expected="the teams.json + boxes.json a deploy generates once its range is built",
                remedy="destroy the workspace that owns the range; this one never held one")
            print(f"\n  REFUSED — {refusal}")
            sys.exit(1)
        # No generated config, no run id, nothing recorded: this workspace never built anything,
        # so teardown of it is a successful no-op. Refusing here left an abandoned deploy's range
        # on the board as teardown_failed/live forever, retried forever, and never released the
        # slots that block the next deploy of the same competition.
        from infra import reservations
        reservations.release(comp_dir)
        print(f"\n  Nothing of this run exists in {comp_dir} — no generated config, "
              "no run id and no recorded resource.")
        print("  Nothing was destroyed; the run's slot reservations are released.")
        return
    # Allow teardown of a partially-built run that has state/tags but no generated config yet.
    teams = json.loads((comp_dir / "teams.json").read_text()) \
        if (comp_dir / "teams.json").exists() else {}
    boxes = json.loads((comp_dir / "boxes.json").read_text()) \
        if (comp_dir / "boxes.json").exists() else []
    if missing:
        print(f"  NOTE: {comp_dir} has no {', '.join(missing)} — this workspace never "
              f"finished generating its range; tearing down by recorded resources and "
              f"ownership tags.")
    frozen = frozen_state(comp_dir)

    if args.team:
        from teardown.team_ops import run_team_teardown
        if frozen and not args.end_of_competition:
            print(f"\n  REFUSED — '{competition}' is FROZEN (frozen_at={frozen.get('frozen_at')}); "
                  f"pass --end-of-competition to modify a frozen event.")
            sys.exit(1)
        print("─── Deleting team " + "─" * 46)
        print(f"  Competition : {name} ({competition})")
        print(f"  Team        : {args.team}")
        print("  Only this team's clones are touched; the engine, templates and other")
        print("  teams are never addressed.\n")
        if not args.yes:
            typed = input(f"  Type '{args.team}' to confirm deleting this team: ").strip()
            if typed != args.team:
                print("Cancelled — nothing was destroyed.")
                return
        try:
            report = run_team_teardown(comp_dir, args.team, name=name, env={**os.environ})
        except Refusal as r:
            print(f"\n  REFUSED — {r}")
            sys.exit(1)
        print("\n─── Result " + "─" * 52)
        for problem in report["problems"]:
            print(f"  PROBLEM: {problem}")
        if not report["clean"]:
            sys.exit(1)
        print(f"Team '{args.team}' removed; the rest of the range is untouched.")
        return

    full = not args.teams_only
    mode = ("FULL (templates destroyed)" if full
            else "teams-only (templates kept)")
    print("Evidence is collected first; then every VM carrying this deploy's")
    print("full ownership set is force-stopped and destroyed.\n")
    print("─── About to destroy " + "─" * 42)
    from common.utils import env_summary
    print(f"  Targeting   : {env_summary()}")
    print(f"  Competition : {name} ({competition})")
    print(f"  Teams       : {len(teams)}")
    print(f"  Boxes       : {len(boxes)} type(s)")
    for b in boxes:
        print(f"    {b['name']} — {b['template']}")
    print(f"  Mode        : {mode}"
          + ("  [FROZEN — end-of-competition flag present]" if frozen and args.end_of_competition else ""))
    print()
    print("  This will destroy this run's recorded VMs in tier order — team boxes and")
    print("  jumps, then the golden set, then the engine template and engine, then the")
    print("  bridges (goldens are the linked clones' base disks, so the clones go first).")

    def confirm(comp_name):
        if args.yes:
            print(f"\n  --yes: skipping confirmation for '{comp_name}'.")
            return True
        typed = input(f"\n  Type the competition ID to confirm ({comp_name}): ").strip()
        if typed != comp_name:
            print("Cancelled — nothing was destroyed.")
            return False
        return True

    from teardown.runner import run_terminal_teardown
    try:
        report = run_terminal_teardown(
            comp_dir, teams, boxes, name, env={**os.environ},
            full=full, end_of_competition=args.end_of_competition,
            keep_red=args.keep_red, artifacts_timeout=args.artifacts_timeout,
            confirm=confirm)
    except Refusal as r:
        print(f"\n  REFUSED — {r}")
        sys.exit(1)
    if report is None:
        sys.exit()

    print("\n─── Verification " + "─" * 48)
    print(report.render())
    if not report.clean:
        sys.exit(1)

    print(f"\nInfrastructure for '{competition}' destroyed; estate verified clean.")
    print(f"Competition files preserved at competitions/{competition}/")


if __name__ == "__main__":
    main()
