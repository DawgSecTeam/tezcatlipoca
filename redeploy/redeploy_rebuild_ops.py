"""Redeploy mode rebuild: re-clone a box from its golden template and re-run the convergence.

The clone itself goes through `estate.apply.create_team_box` — the same creator the deploy
uses. A hand-rolled clone here had already drifted from it (no guest agent, no DNS
nameserver, no post-clone 400 retry, no disk auto-detection, no `in_path` NIC order), and the
box it produced was not the box the deploy would have produced.
"""

import types

import pipeline_api
import providers

from common.targets import describe_target
from common.utils import load_users_config
from engine.template_freeze import stored_template_hash
from estate import state as estate_state
from redeploy.redeploy_plant_ops import post_base_converge


def _golden_for(rctx, t):
    """The golden vmid this box is rebuilt from, in this box's node slot."""
    state, comp_dir = rctx.state, rctx.comp_dir
    by_slot = state.get("golden_ids_by_slot") or {}
    if by_slot:
        from multinode.placement_record import read_placement, slot_of_team
        placement = read_placement(comp_dir)
        slot = slot_of_team(placement, t["team_key"]) if placement else 0
        slot_ids = by_slot.get(str(slot)) or {}
    else:
        slot_ids = state.get("golden_template_ids") or {}
    name = t["box"]["name"]
    if name not in slot_ids:
        raise SystemExit(
            f"  ERROR: state has no golden template for '{t['box']['template']}' "
            f"(slot golden ids: {sorted(slot_ids)}) — a rebuild from the ORIGINAL "
            f"template would miss every golden-stage install (services, vulns). "
            f"Redeploy the range instead.")
    vmid = int(slot_ids[name])
    expected = (state.get("golden_hashes") or {}).get(name)
    on_node = stored_template_hash(t.get("node") or rctx.node, vmid)
    if expected and on_node and on_node != expected:
        print(f"    WARNING: golden template for '{name}' on the node "
              f"({on_node[:12]}) differs from the verified hash "
              f"({expected[:12]}) — rebuilding from the node's template "
              f"anyway. If this competition is frozen, investigate after the event.")
    return vmid


def mode_rebuild(targets, rctx, nakon_config_path, nakon_bundle):
    node, comp_dir, state = rctx.node, rctx.comp_dir, rctx.state
    box_password = state.get("box_password")
    if not box_password:
        raise SystemExit(
            "  ERROR: the state document has no box_password — can't recreate a box with the "
            "login the rest of the range uses. Rebuild is unavailable for this competition."
        )
    platform = state.get("platform") or providers.PROXMOX
    impl = providers.resolve(platform)
    box_username, _credlist = load_users_config(comp_dir)

    rebuilt = []
    for t in targets:
        source = _golden_for(rctx, t) if platform == providers.PROXMOX else None
        if platform == providers.PROXMOX:
            print(f"  Rebuilding {describe_target(t)} from golden vmid {source} (linked clone)...")
        else:
            print(f"  Rebuilding {describe_target(t)} from its golden image...")
        ctx = types.SimpleNamespace(
            comp_name=rctx.comp_name, run_id=state.get("run_id") or "", comp_dir=comp_dir,
            node=node, source_vmid=source, all_targets=[t],
            box_username=box_username, box_password=box_password, tf_ctx=rctx.ctx,
            document=lambda: estate_state.EstateState.load(comp_dir))
        impl.recreate_box(ctx, t)
        rebuilt.append(t)
        print(f"    NOTE: {t['vm_name']} was recreated outside the deploy. It carries this "
              f"run's ownership, so the next deploy adopts it instead of rebuilding.")
    timeout = 1800 if platform == providers.GCP else 600
    pipeline_api.wait_for_boxes_ssh(rctx.ctx, rebuilt, timeout=timeout)
    pipeline_api.wait_for_cloud_init(rctx.ctx, rebuilt, timeout=300)
    post_base_converge(rebuilt, rctx, take_base=True)
    return rebuilt
