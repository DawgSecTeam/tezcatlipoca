"""verify-competition.py's command line: argument parsing and the run/exit-code flow."""

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

from verifier.context import ENV_PATH, build_ctx
from verifier.creds import load_admin_password
from verifier.freeze import FROZEN, INCOMPLETE, do_freeze, do_unfreeze
from verifier.loaders import load_boxes, load_teams
from verifier.model import CheckError
from verifier.runner import PacketProfileError, run_gates
from verifier.summary import print_summary
from verifier.verdict import gate_verdict


def build_parser():
    parser = argparse.ArgumentParser(description="Verify a deployed Quotient competition range.")
    parser.add_argument("comp_dir", help="path to competitions/<id>")
    parser.add_argument("--engine-ip", help="override the scoring-engine IP (skip the state document)")
    parser.add_argument("--portal-concurrency", type=int, default=1, dest="portal_concurrency",
                        metavar="N", help="open N portal console relays simultaneously (default "
                                          "1); N>1 exercises pveproxy at event-size concurrency")
    parser.add_argument("--admin-password", help="override the Quotient admin password")
    parser.add_argument("--strict-services", action="store_true",
                        help="also require every service UP for a passing exit code")
    parser.add_argument("--allow-unverified", action="append", default=[],
                        dest="allow_unverified", metavar="GATE",
                        help="waive ONE gate's SKIP (could-not-evaluate) verdict so it "
                             "does not fail the exit code; repeatable, e.g. "
                             "--allow-unverified isolation. Without it a gate that "
                             "couldn't run is NOT a pass — a dead SSH must not exit 0. "
                             "A freeze never waives a gate, even with this.")
    parser.add_argument("--fix-round-loop", action="store_true", dest="fix_round_loop",
                        help="when the scoring round loop looks stopped after an engine "
                             "reboot, run the start/unpause POSTs instead of only warning")
    parser.add_argument("--expect-no-vulns", action="store_true", dest="expect_no_vulns",
                        help="validation comps that deliberately plant zero misconfigurations "
                             "(box_vulns.json all-empty): skip the misconfig gates instead of "
                             "failing on them")
    parser.add_argument("--packet", dest="packet_profile", default=None,
                        help="packet profile (path to a packet.yaml): adds packet-"
                             "fidelity gates — credentials.txt must match the packet's "
                             "published default credentials, and the packet's out-of-scope "
                             "accounts must exist on the boxes")
    parser.add_argument("--freeze", action="store_true",
                        help="after a PASSING verify of the COMPLETE gate set (all gates + "
                             "plant-coverage), record the template hashes + code commit in "
                             "the state document. A freeze needs the opt-in gates too, so "
                             "pass --strict-services --red-identity --red-teams all (and "
                             "--packet <profile> for a packet comp); a gate that did not "
                             "run refuses the freeze (exit 3) instead of recording a subset.")
    parser.add_argument("--unfreeze", action="store_true",
                        help="remove the freeze record (needs --confirm-unfreeze; for use "
                             "BEFORE the competition starts).")
    parser.add_argument("--confirm-unfreeze", action="store_true", dest="confirm_unfreeze")
    parser.add_argument("--red-identity", action="store_true", dest="red_identity",
                        help="also verify red's routed identity: red01 must reach a box with "
                             "its red-segment source IP (not the team gateway). Needs red01 "
                             "deployed; seg IP defaults to the range red segment address")
    parser.add_argument("--red-teams", choices=["own", "all"], default="own",
                        help="--red-teams all: additionally prove red01 can reach EVERY "
                             "team over SSH (one box each), not just its own segment. This "
                             "is the gate the scale8 soak lacked — routed red could not "
                             "reach any satellite team and it went unseen for 40 minutes. "
                             "Needs red01 deployed; pairs with --red-identity.")
    parser.add_argument("--red-ip", default=None,
                        help="red01 mgmt IP for --red-identity "
                             "(default: this competition's recorded red01 address)")
    parser.add_argument("--red-user", default="sysadmin", help="red01 SSH user for --red-identity")
    parser.add_argument("--red-seg-ip", default=None,
                        help="red01's red-segment address for --red-identity "
                             "(default: the range red segment address)")
    parser.add_argument("--interim", action="store_true",
                        help="this is the deploy-time reading, taken before red/blue staging: "
                             "label its gates as interim, because staging still registers "
                             "pins and the pre-T0 verify after it is the authoritative one")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    load_dotenv(ENV_PATH)

    comp_dir = Path(args.comp_dir).resolve()

    # The ambient estate identity follows the recorded platform; a workspace that cannot
    # be read defaults to proxmox (the pre-split behavior), so a missing identity still
    # refuses before anything else runs.
    import providers
    providers.require_identity(providers.platform_from_state(comp_dir))

    if not comp_dir.is_dir():
        print(f"ERROR: competition directory not found: {comp_dir}", file=sys.stderr)
        return 2

    # Multi-node: activate the recorded placement (env -> engine host, node routes) before
    # anything talks to Proxmox.
    from multinode.placement_record import activate_placement, read_placement
    placement = read_placement(comp_dir)
    if placement:
        activate_placement(placement)

    try:
        ctx = build_ctx(args, comp_dir)
        teams = load_teams(comp_dir)
        admin_password = load_admin_password(comp_dir, args.admin_password)
        boxes = load_boxes(comp_dir)
    except CheckError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    engine_ip = ctx["scoring_engine_ip"]
    base_url = f"http://{engine_ip}"
    print(f"Verifying competition '{comp_dir.name}' against engine {base_url}")

    # red01's address resolves from what this competition's deploy recorded.
    if args.red_ip is None:
        from red import red01_ops
        args.red_ip = red01_ops.recorded_identity(comp_dir).get("ip") or ""

    if args.unfreeze:
        return 0 if do_unfreeze(comp_dir, args.confirm_unfreeze) else 1

    try:
        outcome = run_gates(args, comp_dir, ctx, teams, admin_password, boxes, base_url)
    except PacketProfileError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    results, coverage_result = outcome.results, outcome.coverage_result

    _, passed = gate_verdict(results, args.allow_unverified)
    print_summary(results, args.allow_unverified, comp_dir)

    if args.freeze:
        freeze_outcome = do_freeze(comp_dir, results, coverage_result.passed)
        if freeze_outcome == FROZEN:
            print("\nRESULT: PASS — the complete gate set passed; the freeze record is written.")
            return 0
        if freeze_outcome == INCOMPLETE:
            # Exit 3, not 1: nothing failed — the evidence needed for a freeze was incomplete.
            print("\nRESULT: FREEZE REFUSED — a required gate did not run (or produced no "
                  "verdict); this is not a gate FAILURE, and the freeze record was not "
                  "written.")
            return 3
        print("\nRESULT: FAIL — the freeze was refused; see the reason above.")
        return 1

    print("\n" + ("RESULT: PASS — competition looks healthy."
                  if passed else "RESULT: FAIL — see failing checks above."))
    return 0 if passed else 1


def run():
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
