"""prepare(): everything deploy() must do before phase 1, as one ordered, testable step."""

import os

import providers

from config.config_prompts import confirm_deploy

from deploy_lib.configs import generate_stage_configs_and_hashes
from deploy_lib.context import DeployContext
from infra.gates import check_resume_gates, run_range_gates
from deploy_lib.inputs import (load_competition_inputs, load_competition_spec,
                               load_prior_deploy_state, resolve_engine_vmid)
from deploy_lib.placement import apply_engine_placement
from deploy_lib.secrets import mint_competition_secrets, resolve_competition_teams
from deploy_lib.targets import enumerate_deploy_targets
from deploy_lib.estate_inputs import build_estate_inputs, engine_mgmt_ip_from_env


def _select_engine_mgmt_ip(ctx):
# Scan every hosting node the placement covers; skip this run's own engine/jumps and claim
#     the gateway + jump addresses so an auto-selected engine never takes one of them.
    from infra import collisions
    from common.constants import DEFAULT_ENGINE_MGMT_GW
    from estate import config
    claimed = {config.active().engine.mgmt_gw or DEFAULT_ENGINE_MGMT_GW}
    skip = {ctx.engine_vmid}
    nodes = [config.active().proxmox.node]
    if ctx.placement:
        nodes = [rec["node"] for rec in ctx.placement["nodes"].values()]
        claimed |= {s["jump_mgmt_ip"] for s in ctx.placement.get("satellites") or []}
        skip |= {s["jump_vmid"] for s in ctx.placement.get("satellites") or []}
    return collisions.select_engine_ip(
        collisions.scan_vms_for(nodes), claimed, skip, ctx.comp_tags)


def _gcp_engine_public_ip(ctx):
    """The live engine instance's public IP (the run's gcp address), or "" when absent."""
    from providers.gcp import compute, instance_ops, naming
    run_id = getattr(ctx, "run_id", "") or (ctx.previous_state or {}).get("run_id") or ""
    if not run_id:
        return ""
    name = naming.instance_name(naming.prefix(ctx.comp_name, run_id), "quotient-engine")
    creds = compute.session()
    if compute.instance(creds, name) is None:
        return ""
    return instance_ops.primary_nic_info(creds, name).get("public") or ""


def _reconcile_gcp_addresses(ctx):
    """Record the live engine and red01 public addresses into the run document on a resume.

    This project re-assigns an instance's EPHEMERAL external address on stop/start, and every
    prepared machine image stops its machine: after a snapshot, the document's addresses are
    stale and everything downstream (HTTP waits, the red rules, the arm) dials them
    (live 2026-11-29: the engine's tz-ready moved it and phase 8 timed out).
    """
    from providers.gcp import compute, instance_ops, naming
    run_id = getattr(ctx, "run_id", "") or (ctx.previous_state or {}).get("run_id") or ""
    if not run_id:
        return
    creds = compute.session()
    prefix = naming.prefix(ctx.comp_name, run_id)

    def live_ip(vm_name):
        name = naming.instance_name(prefix, vm_name)
        if compute.instance(creds, name) is None:
            return ""
        return instance_ops.primary_nic_info(creds, name).get("public") or ""

    if ctx.engine_mgmt_ip and ctx.state.get("engine_mgmt_ip") != ctx.engine_mgmt_ip:
        ctx.state["engine_mgmt_ip"] = ctx.engine_mgmt_ip
        print(f"  engine      : address reconciled with the live instance "
              f"({ctx.engine_mgmt_ip})")
    red = ctx.state.get("red") or {}
    ip = live_ip("tlaloc-red01") if red.get("vmid") else ""
    if ip and (red.get("ip") != ip or red.get("red_ip") != ip):
        red.update(ip=ip, red_ip=ip)
        if isinstance(red.get("c2"), dict):
            red["c2"]["box"] = ip
        print(f"  red01       : address reconciled with the live instance ({ip})")


def _resolve_engine_mgmt_ip(ctx, override):
    from common.constants import DEFAULT_ENGINE_MGMT_GW
    from estate import config
    if ctx.platform == providers.GCP:
        # The engine's gcp address is the EPHEMERAL public IP phase 2 reserves and records;
        # TEZ_ENGINE_MGMT_IP is the Proxmox flat-L2 knob and must never supply it. A
        # from-phase-4 resume read the Proxmox value here, clobbered the recorded public IP
        # with 10.0.0.252, and every box wait then proxied to an unreachable host
        # (live 2026-11-28). The live engine instance is the authority on a resume: a
        # stop/start re-assigns the EPHEMERAL external address on this project (every prepared
        # machine image stops its machine), so the recorded value goes stale the moment a
        # snapshot is taken (live 2026-11-29: the engine's tz-ready moved it and phase 8 timed
        # out dialling the recorded IP).
        recorded = (ctx.previous_state or {}).get("engine_mgmt_ip") or ""
        return _gcp_engine_public_ip(ctx) or recorded
    from multinode.placement_record import engine_record
    record = engine_record(ctx.placement) if ctx.placement else None
    # The state document is the record for a single-node range: placement has no engine
    # record there, and a resume that fell through to DEFAULT_ENGINE_MGMT_IP retargeted the
    # engine at .250 while the VM was built at the operator's .243 (live 2026-11-11).
    recorded = ((record.engine_mgmt_ip if record else "")
                or ((ctx.placement or {}).get("engine_mgmt_ip") or "")
                or ((ctx.previous_state or {}).get("engine_mgmt_ip") or ""))
    ip = override or recorded
    # Auto-select only on a fresh deploy where nobody chose an address. An incomplete
    # agent scan makes every candidate a guess, so the default is kept and the preflight
    # refuses (the decision beside ENGINE_MGMT_BAND).
    if (override is None and not recorded and not ctx.resuming
            and not config.active().is_set("engine.mgmt_ip")):
        selected, _unchecked = _select_engine_mgmt_ip(ctx)
        if selected:
            ip = selected
            ctx.engine_mgmt_ip_auto_selected = True
            # Marked so engine_mgmt_ip_gate cannot read this as an operator pin.
            os.environ["TEZ_ENGINE_MGMT_IP_IS_AUTO_SELECTED"] = "1"
            print(f"  Engine mgmt IP: {selected} (auto-selected — agent scan complete)")
    ip = engine_mgmt_ip_from_env(ip)
    gw = (config.active().engine.mgmt_gw or (record.engine_mgmt_gw if record else "")
          or DEFAULT_ENGINE_MGMT_GW)
    config.active().activate({"engine.mgmt_gw": gw})
    return ip


def _record_placement_identities(ctx, *, persist=True):
# Write every identity this run will create into the placement, before preflight reads it.
    from estate import config
    from multinode.placement_record import record_placement_identities
    from red import red01_ops
    record_placement_identities(
        ctx.comp_dir, ctx.placement, ctx.engine_mgmt_ip, config.active().engine.mgmt_gw,
        red01=red01_ops.identity(
            ctx.comp_dir, ctx.engine_vmid, config.active().proxmox.node,
            placement=ctx.placement),
        persist=persist)


def prepare(comp_dir, num_teams=None, assume_yes=False, from_phase=1, scoring_vmid=None,
            team_node=None, engine_node=None, force_from_phase=False, nodes_path=None,
            team_identifiers=None, engine_mgmt_ip=None, platform=None, auto_block=False):
# Deliberately no write lock here: deploy() holds it across the whole run. The frozen
# gate still runs here so a config-class freeze refuses before any estate mutation.
# Preflight and interactive confirmation run BEFORE any disk or credential mutation:
# declining or failing preflight leaves the workspace untouched.
    ctx = DeployContext(comp_dir=comp_dir, from_phase=from_phase, assume_yes=assume_yes)
    from estate import state as estate_state
    resolve_engine_vmid(ctx, comp_dir, from_phase, scoring_vmid)
    # The engine lock is taken further down: placement must point the env at the engine's host first.

    load_competition_spec(ctx, comp_dir)

    load_prior_deploy_state(ctx, comp_dir, from_phase)
    ctx.platform = providers.platform_from_env(platform, ctx.previous_state)
    recorded = ctx.previous_state.get("platform") or providers.PROXMOX
    if ctx.previous_state.get("run_id") and ctx.platform != recorded:
        raise SystemExit(f"  ERROR: this workspace records a {recorded} run. "
                         f"Use a fresh workspace to deploy on {ctx.platform}.")
    if ctx.platform == providers.GCP and from_phase > 2:
        from infra.gates import check_stale_estate_state
        check_stale_estate_state(comp_dir, ctx.comp_name, ctx.previous_state,
                                 ctx.engine_vmid, from_phase=2)
    ctx.state["platform"] = ctx.platform
    # Gate 1 (gates.py): refuse an unsound resume before anything else keys on it.
    check_resume_gates(comp_dir, ctx.state_path, ctx.previous_state, from_phase,
                       force=force_from_phase)

    load_competition_inputs(ctx, comp_dir)

    resolve_competition_teams(ctx, num_teams, from_phase, team_identifiers)

    if auto_block and not team_identifiers and not ctx.resuming and ctx.platform == providers.PROXMOX:
        from infra.client import cluster_vms_for, proxmox_api
        from infra.collisions import _free_team_block
        node = config.active().proxmox.node
        vms = cluster_vms_for(node)
        used = {int(vm["vmid"]) for vm in vms if vm.get("vmid") is not None}
        bridges = {n.get("iface") for n in proxmox_api("GET", f"/nodes/{node}/network")["data"]}
        current_ids = [int(t["identifier"]) for t in ctx.teams.values()]
        collides = any(
            f"vmbr{i}" in bridges or f"vmbrW{i}" in bridges
            or bool({200 + i * 10 + b for b in range(len(ctx.boxes))} & used)
            for i in current_ids)
        if collides:
            block = _free_team_block(used, len(ctx.boxes), len(ctx.teams),
                                     existing_bridges=bridges)
            if block:
                spec = ",".join(str(i) for i in block)
                print(f"  [auto-block] default team block {current_ids} collides — "
                      f"selected --team-identifiers {spec}")
                resolve_competition_teams(ctx, num_teams, from_phase, spec)

    apply_engine_placement(ctx, comp_dir, team_node, engine_node, nodes_path)

    ctx.engine_mgmt_ip = _resolve_engine_mgmt_ip(ctx, engine_mgmt_ip)
    if ctx.platform == providers.GCP and ctx.resuming:
        _reconcile_gcp_addresses(ctx)
    if ctx.placement:
        _record_placement_identities(ctx, persist=False)
    # The banner above printed the pre-placement, pre-flag target; restate it now that it
    # is real (caught live: a canary dialed .244 while the banner said .252).
    from common.utils import env_summary
    print(f"  Effective target: {env_summary()}")

    # Gate 2 (gates.py): stale-estate refusal + capacity/collision preflight.
    run_range_gates(ctx, comp_dir, from_phase)

    if not assume_yes and not ctx.resuming:
        if not confirm_deploy(ctx.name, ctx.scenario, ctx.difficulty, ctx.teams, ctx.boxes):
            print("  Deployment cancelled.")
            return None

    from config.packet_ops import ensure_packet_secrets
    ensure_packet_secrets(comp_dir)
    estate_state.clear_teardown_journal(comp_dir)
    if ctx.placement:
        from multinode.placement_record import write_placement
        write_placement(comp_dir, ctx.placement)

    if not ctx.resuming:
        mint_competition_secrets(ctx)

    generate_stage_configs_and_hashes(ctx, comp_dir)

    build_estate_inputs(ctx, comp_dir)

    enumerate_deploy_targets(ctx, comp_dir)

    ctx.boxes_by_name = {b["name"]: b for b in ctx.boxes}
    ctx.reclaim_run_id = ctx.previous_state.get("run_id") or ""
    return ctx
