"""Engine recovery from the engine template and phase-7 reseed."""

import sys
import pipeline_api

from common.constants import (DEFAULT_ENGINE_MGMT_GW, RED_SEGMENT_GW,
                              RED_SEGMENT_SUBNET, SCORING_ENGINE_VMID, red_bridge_name)
from common.utils import competition_name, stages_red
from multinode.placement_record import resolved_mgmt_bridge
from engine.engine_event_ops import push_event_conf
from engine.engine_health_ops import ensure_nat_forwarding
from engine.engine_identity_ops import prepare_engine_from_template
from estate import state as estate_state
from nakonops.nakon_lock_ops import acquire_engine_lock
from engine.template_freeze import stored_template_hash
from common.timing import timed
from common.ssh_ops import forget_engine_host_key, wait_for_ssh
from estate import config


def _identifiers(comp_dir, teams, boxes):
    placement = estate_state.EstateState.load(comp_dir).data.get("placement")
    slots = (placement or {}).get("team_slots") or {}
    teams_on_engine = [teams[k]["identifier"] for k in sorted(teams) if slots.get(k, 0) == 0]
    return placement, teams_on_engine, any(b.get("in_path") for b in boxes)


def _replace_engine(comp_dir, state, teams, boxes):
# Scoped by construction — the destroy names one vmid and the create builds one VM, so no
#     team box can be wiped.
    from estate import apply as estate_apply, config as estate_config, engine_setup
    from infra.ownership import Ownership, destroy_vm_if_exists
    placement, identifiers, in_path = _identifiers(comp_dir, teams, boxes)
    cfg = estate_config.active()
    node = cfg.proxmox.node
    vmid = int(state.get("scoring_vm_id") or SCORING_ENGINE_VMID)
    ownership = Ownership(competition_name(comp_dir), state["run_id"])
    destroy_vm_if_exists(node, vmid, expect_tags=ownership.tags)
    estate_apply.create_engine(
        estate_state.EstateState.load(comp_dir), ownership, node, vmid=vmid,
        template_vmid=int(state["engine_template_vmid"]),
        team_identifiers=identifiers, transit_identifiers=identifiers if in_path else [],
        # The RECORDED address wins: an auto-selected band IP lives in the document, while the
        # process config still holds the profile default (.250), which the new engine would
        # then take while every later step dials the recorded one.
        mgmt_ip=(state.get("engine_mgmt_ip") or config.active().engine.mgmt_ip),
        mgmt_gw=(state.get("engine_mgmt_gw") or config.active().engine.mgmt_gw
                 or DEFAULT_ENGINE_MGMT_GW),
        mgmt_bridge=resolved_mgmt_bridge(placement),
        username=cfg.engine.username,
        ssh_public_key=cfg.ssh.public_key,
        red_bridge=red_bridge_name(state.get("run_id")) if stages_red(comp_dir) else None)
    engine_setup.cold_boot(node, vmid)


def _address_engine(comp_dir, state, teams, boxes, ctx):
    from estate import engine_setup
    from multinode.placement_record import satellite_routes_for
    placement, identifiers, in_path = _identifiers(comp_dir, teams, boxes)
    from estate import apply as estate_apply
    engine_setup.configure_engine_network(
        ctx, identifiers, identifiers if in_path else [],
        satellite_routes_for(placement) if placement else [],
        red_segment=({"subnet": RED_SEGMENT_SUBNET, "gw": RED_SEGMENT_GW}
                     if stages_red(comp_dir) else None),
        macs=estate_apply.engine_nic_macs(config.active().proxmox.node,
                                         int(state.get("scoring_vm_id") or 1000)))


def engine_recovery(name, comp_dir, teams, boxes, state, assume_yes=False):
    if (state.get("platform") or "proxmox") != "proxmox":
        raise SystemExit(
            f"  ERROR: --mode engine-recovery is Proxmox-only (platform is "
            f"'{state.get('platform')}'); use --mode prepared or redeploy the range instead.")
    if not state.get("engine_template_vmid"):
        raise SystemExit(
            "  ERROR: the state document has no engine_template_vmid — redeploy the range instead.")
    engine_vmid = int(state.get("scoring_vm_id") or 1000)
    acquire_engine_lock(engine_vmid)
    node = config.active().proxmox.node

    # Frozen semantics: a hash mismatch is a loud warning, never a mid-event blocker.
    expected = state.get("engine_template_hash")
    on_node = stored_template_hash(node, int(state["engine_template_vmid"]))
    if expected and on_node and on_node != expected:
        print(f"  WARNING: engine template on the node ({on_node[:12]}) differs from the "
              f"verified hash ({expected[:12]}) — recovering from the node's template "
              f"anyway. If this competition is frozen, investigate after the event.")

    if not assume_yes and not args_yes_engine_recovery():
        return False

    for p in ("postgres_password", "redis_password", "admin_password"):
        if not state.get(p):
            raise SystemExit(f"  ERROR: state has no {p} — cannot re-apply per-deploy "
                             f"engine state. Redeploy the range instead.")

    # The engine template clone wipes the scoring DB. Clear phase 7/8's done-flags and record
    # the reset BEFORE that destructive step: a failure in any later step must leave a
    # document that makes the documented --from-phase 8 re-seed run, not one whose stale
    # `seeded/engine_unpaused/injects_created` flags skip it over an empty DB (F-074).
    for flag in ("seeded", "engine_unpaused", "injects_created", "injects_fingerprint",
                 "portal_up"):
        state.pop(flag, None)
    state["engine_recovery_in_progress"] = True
    estate_state.write_flat(comp_dir, state)

    with timed(comp_dir, "recovery", "engine_recovery_total"):
        with timed(comp_dir, "recovery", "replace_engine"):
            _replace_engine(comp_dir, state, teams, boxes)
        ctx = pipeline_api.engine_ctx(comp_dir)
        forget_engine_host_key(ctx["scoring_engine_ip"])
        if wait_for_ssh(ctx["ssh_key_path"], ctx["vm_username"],
                        ctx["scoring_engine_ip"], timeout=300) is False:
            raise RuntimeError(
                f"Recovered engine at {ctx['scoring_engine_ip']} never accepted SSH within 300s")
        with timed(comp_dir, "recovery", "engine_network"):
            _address_engine(comp_dir, state, teams, boxes, ctx)
        if state.get("firewalls_bootstrapped"):
            # An in-path range's engine does not hold 192.168.<id>.1 any more: re-applying the
            # pre-cutover netplan puts the engine back on the firewalls' gateway address and
            # silently bypasses them.
            from common.constants import RED_SEGMENT_GW, RED_SEGMENT_SUBNET
            from net.firewall_ops import cut_over_engine
            from estate import apply as estate_apply
            cut_over_engine(ctx, teams,
                            red_segment=({"subnet": RED_SEGMENT_SUBNET,
                                          "gw": RED_SEGMENT_GW}
                                         if stages_red(comp_dir) else None),
                            macs=estate_apply.engine_nic_macs(node, engine_vmid))
        if stages_red(comp_dir) and state.get("red"):
            # The re-cloned engine has no red rules; without them red01 cannot reach a team — and
            # the timer rewrites the whole rule set from the transport map, so a sliver range
            # recovers with every C2 port, not just the mythic callback.
            from red import sliver_ops, tlaloc_ops
            ports = (sliver_ops.c2_plan(comp_dir, red_ip=state["red"].get("red_ip"))["ports"]
                     if sliver_ops.sliver_enabled(comp_dir) else None)
            tlaloc_ops.install_red_rules(
                comp_dir, ctx["scoring_engine_ip"], ctx["ssh_key_path"],
                engine_user=ctx["vm_username"],
                team_identifiers=[teams[k]["identifier"] for k in sorted(teams)],
                callback_port=state["red"].get("callback_port"),
                callback_host=state["red"].get("callback_host") or "",
                callback_ports=ports)
        with timed(comp_dir, "recovery", "engine_from_template"):
            prepare_engine_from_template(ctx, state["postgres_password"],
                                         state["redis_password"])
        push_event_conf(comp_dir, teams, boxes, ctx, name,
                        inject_password=state.get("inject_password"),
                        admin_password=state["admin_password"],
                        scoring_password=state.get("scoring_password"),
                        postgres_password=state["postgres_password"],
                        redis_password=state["redis_password"],
                        box_creds=state.get("box_creds") or {},
                        box_password=state.get("box_password"),
                        extra_credlists=({"domain": state["domain_creds"]}
                                         if state.get("domain_creds") else None))
        ensure_nat_forwarding(ctx)
        if (state.get("remote_access") or {}).get("enabled"):
            from net import remote_access_ops
            placement, local_ids, _ = _identifiers(comp_dir, teams, boxes)
            all_ids = [str(teams[k]["identifier"]) for k in sorted(teams)]
            local_strs = [str(i) for i in local_ids]
            sat_ids = [i for i in all_ids if i not in local_strs]
            ra_rec = state["remote_access"]
            def record_router_key(key_id):
                ra_rec.setdefault("router_key_ids", []).append(key_id)
                estate_state.write_flat(comp_dir, state)

            remote_access_ops.enroll_engine_router(
                ctx, ra_rec.get("comp_id") or competition_name(comp_dir), all_ids,
                router_name=ra_rec.get("router_node") or "", scoreboard_ip=ra_rec.get("engine_ip") or "",
                record_key=record_router_key)
            remote_access_ops.push_remote_access_firewall(
                ctx, ctx["scoring_engine_ip"], local_strs, sat_ids)

    # Recovery finished with the flags already reset: drop the marker so a later resume is
    # not mistaken for an interrupted recovery.
    state.pop("engine_recovery_in_progress", None)
    estate_state.write_flat(comp_dir, state)

    print(f"\n  Engine recovered from template (vmid {state['engine_template_vmid']}).")
    print("  The scoring DB is EMPTY — re-seed with:")
    print(f"    python3 create-competition.py --comp-dir {comp_dir} --from-phase 8 --yes")
    return True


def reseed_event(comp_dir):
# Offsets resolve at phase-8 time — a rollback-ready alone left every inject already closed.
#     Phase 8 is the seed; phase 7 would re-run domains, the disruptive final pass and the
#     red plant, and re-take every box's tz-ready snapshot mid-event.
    import subprocess
    from pathlib import Path
    driver = Path(__file__).resolve().parents[1] / "create-competition.py"
    subprocess.run([sys.executable, str(driver), "--comp-dir", str(Path(comp_dir).resolve()),
                    "--from-phase", "8", "--yes"], check=True)


def args_yes_engine_recovery():
    answer = input("  Recover the scoring engine from its template? The scoring DB "
                   "(teams/scores/injects) is LOST and must be re-seeded. [y/N] ").strip()
    return answer.lower() in ("y", "yes")
