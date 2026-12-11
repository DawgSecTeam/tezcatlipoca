"""Multi-node placement: parse --team-node, resolve placement, take the engine lock."""

import providers

from nakonops.nakon_lock_ops import acquire_engine_lock
from multinode.placement_record import activate_placement
from multinode.placement_planner import resolve_placement


def parse_team_node(team_node):
# --team-node '103=node-b,team4=node-a' -> {key: node}; key is a team id or subnet.
    if not team_node:
        return None
    if isinstance(team_node, dict):
        return team_node
    out = {}
    for pair in str(team_node).split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "=" not in pair:
            raise SystemExit(f"  ERROR: --team-node entry {pair!r} is not TEAM=NODE")
        k, v = pair.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def apply_engine_placement(ctx, comp_dir, team_node, engine_node, nodes_path=None):
    # Env must point at the engine's host before the endpoint-keyed lock and any node-scoped
    # call, so placement resolves first. A recorded placement wins; a resume without one
    # adopts its deployed endpoint instead of re-balancing a live range.
    if providers.platform_of_ctx(ctx) != providers.PROXMOX:
        # One zone per range is the gcp model (config gcp.zone): no PVE nodes to place
        # across, no per-node endpoints to activate, and no nodes.json to read. A
        # placement recorded by an old proxmox range never survives the platform gate.
        # Silently discarding an explicitly requested topology is not fail-closed
        # (F-090): refuse by name, before any cloud mutation.
        requested = [flag for flag, value in
                     (("--team-node", team_node), ("--engine-node", engine_node),
                      ("--nodes", nodes_path)) if value]
        if requested:
            raise SystemExit(
                f"  ERROR: {', '.join(requested)} cannot be honored on the gcp "
                f"platform: one range is one zone (gcp.zone), with no per-team hosts "
                f"or satellite jumps to place. This deploy would silently be "
                f"single-zone, so it is refused — drop the flag(s), or deploy on "
                f"proxmox.")
        ctx.placement = None
        ctx.state["multi_node"] = False
        run_id = ctx.state.get("run_id") or ctx.comp_name
        acquire_engine_lock(ctx.engine_vmid, scope=f"{providers.platform_of_ctx(ctx)}-{run_id}")
        return
    ctx.placement, _engine_record = resolve_placement(
        comp_dir, ctx.engine_vmid, ctx.teams, ctx.boxes, ctx.comp_name,
        team_overrides=parse_team_node(team_node), engine_override=engine_node,
        resume_endpoint=(ctx.previous_state.get("deployed_endpoint") if ctx.resuming else None),
        nodes_path=nodes_path)
    if ctx.placement:
        activate_placement(ctx.placement)
        # The banner printed the pre-placement env and reads as the wrong host on a
        # --nodes run; restate the target now that it is real.
        from common.utils import env_summary
        print(f"  Effective target: {env_summary()}")
    ctx.state["multi_node"] = bool(ctx.placement)
    acquire_engine_lock(ctx.engine_vmid)
