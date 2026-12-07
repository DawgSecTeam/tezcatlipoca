"""Estate plumbing shared by the deploy phases; stubbed by tests/_deploy_patch.dpatch."""

import providers

from common.constants import DEFAULT_ENGINE_MGMT_GW
from common.targets import has_in_path_firewall, slot_team_identifiers
from engine.engine_template_ops import _discover_vm_ipv4
from infra.guest_exec import wait_for_guest_agent
from estate import config

ENGINE_NAME = "quotient-engine"


def discover_engine_ip(node, vmid, timeout=300):
    wait_for_guest_agent(node, vmid, timeout=timeout)
    ip = _discover_vm_ipv4(node, vmid)
    if not ip:
        raise RuntimeError(
            f"could not discover the engine's management IP on vmid {vmid} — the guest "
            f"agent answered no usable address. Set TEZ_ENGINE_MGMT_IP (portable-node "
            f"mode) or fix the agent channel.")
    return ip


def engine_context(ctx):
    """A DHCP engine has no planned address, so the running VM's is discovered via the guest agent."""
    from estate import engine_setup
    engine_ctx = engine_setup.engine_ctx(ctx.comp_dir)
    if ctx.engine_mgmt_ip:
        engine_ctx["scoring_engine_ip"] = ctx.engine_mgmt_ip
    if not engine_ctx["scoring_engine_ip"]:
        engine_ctx["scoring_engine_ip"] = discover_engine_ip(ctx.node, ctx.engine_vmid)
    # The platform rides the ctx tf_ctx helpers use: the engine's in-range interface
    # address is .2 on gcp (the VPC owns each subnet's .1 gateway) and .1 on proxmox.
    engine_ctx["platform"] = getattr(ctx, "platform", "") or providers.PROXMOX
    return {**engine_ctx, "box_username": ctx.box_username, "event_name": ctx.name}


def create_engine_and_bridges(ctx):
    providers.of_ctx(ctx).create_estate(ctx)


def create_team_boxes(ctx, sources):
    providers.of_ctx(ctx).apply_team_boxes(ctx, sources)


def configure_engine_network(ctx, engine_ctx):
    # The satellite routes keep router traffic alive across an engine reboot mid-event.
    from estate import engine_setup
    from multinode.placement_record import satellite_routes_for
    from common.constants import RED_SEGMENT_SUBNET
    from common.utils import stages_red
    platform = providers.platform_of_ctx(ctx)
    teams = slot_team_identifiers(ctx)
    # On gcp the red subnet's .1 is the VPC gateway too: the engine holds .2 there.
    red_gw = f"10.200.0.{providers.resolve(platform).gateway_octet()}"
    engine_setup.configure_engine_network(
        engine_ctx, teams, teams if has_in_path_firewall(ctx) else [],
        satellite_routes_for(ctx.placement) if ctx.placement else [],
        red_segment=({"subnet": RED_SEGMENT_SUBNET, "gw": red_gw}
                     if stages_red(ctx.comp_dir) else None),
        macs=getattr(ctx, "engine_nic_macs", ()),
        platform=platform)
