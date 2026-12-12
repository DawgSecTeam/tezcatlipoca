"""Phase 5: bootstrap the in-path firewalls, then cut the engine over."""

from functools import partial

import providers

from common.constants import RED_SEGMENT_GW, RED_SEGMENT_IP, RED_SEGMENT_SUBNET, SNAP_BASE
from net.firewall_ops import (bootstrap_firewalls, cut_over_engine, firewall_kind,
                          verify_in_path, write_team_configs)
from common.timing import timed
from common.utils import compfile_value, is_in_path_fw, record_degradation, run_concurrent, stages_red

from deploy_lib.phases._snapshots import snap_base


def phase5_firewall_bootstrap(ctx):
    if ctx.from_phase > 5:
        print("[5/8] Skipped (resume).")
        return
    fw_targets = [t for t in ctx.all_targets if is_in_path_fw(t["box"])]
    if not fw_targets:
        print("[5/8] No in-path firewall in this lineup — skipping.")
        return
    if providers.platform_of_ctx(ctx) != providers.PROXMOX:
        # In-path appliances are PVE clones (pfSense cannot run on GCP at all; the VyOS
        # image path lands with the gcp firewall workstream). A lineup that asks for one
        # is refused here rather than half-deploying an unrouteable team.
        raise SystemExit(
            "  ERROR: an in-path firewall box is only supported on the proxmox platform "
            "today (pfSense cannot run on GCP; VyOS-on-GCP is pending). Remove the "
            "in_path box from boxes.json or deploy this range on proxmox.")
    kind = firewall_kind(fw_targets[0]["box"].get("template", ""))
    print("[5/8] Bootstrapping the in-path firewalls (SSH config push → engine cutover)...")
    print(f"  Firewall kind: {kind}"
          + (" (generated set-command passes, live apply)" if kind == "vyos"
             else " (config.xml push + reboot)"))
    dnat = compfile_value(ctx.comp_dir / "Compfile", "firewall_dnat")
    red_dnat_spec = [s.strip() for s in dnat.split(",") if s.strip()] or None
    if not red_dnat_spec:
        # Red payloads dial the team gateway, which here is the firewall itself: with no LAN
        # port-forward the callbacks hit the firewall's own input policy and the day-0 seed
        # installs every implant and reports no channel, hours in.
        raise SystemExit(
            "  ERROR: this range puts a firewall at the team gateway, but the Compfile states "
            "no firewall_dnat — the C2 payloads dial 192.168.<tid>.1 and could never check in. "
            f"Add `firewall_dnat 8888->{RED_SEGMENT_IP},8080->{RED_SEGMENT_IP},"
            f"8443->{RED_SEGMENT_IP}` (port-for-port; target is red01's red-segment address).")
    with timed(ctx.comp_dir, 5, "firewall_configs", f"x{len(fw_targets)}"):
        config_paths = write_team_configs(ctx.comp_dir, ctx.teams,
                                          red_dnat_spec=red_dnat_spec, kind=kind)
    with timed(ctx.comp_dir, 5, "firewall_bootstrap", f"x{len(fw_targets)}"):
        bootstrap_firewalls(ctx.teams, fw_targets, config_paths, ctx.tf_ctx, node=ctx.node)
    with timed(ctx.comp_dir, 5, "engine_cutover"):
        # The engine keeps the red segment's gateway across the cutover: red01
        # routes the team subnets through it, so a cutover that drops it leaves
        # the day-0 seed with nowhere to reach the boxes.
        red_segment = ({"subnet": RED_SEGMENT_SUBNET, "gw": RED_SEGMENT_GW}
                       if stages_red(ctx.comp_dir) else None)
        cut_over_engine(ctx.tf_ctx, ctx.teams, red_segment=red_segment,
                        macs=getattr(ctx, "engine_nic_macs", ()))
    # The first managed box of each team (boxes.json order) proves the routed path a
    # plant/scoring step will take — probe it through the firewall.
    first_box = {}
    for t in ctx.all_targets:
        if not is_in_path_fw(t["box"]):
            first_box.setdefault(t["team_key"], t["ip"])
    with timed(ctx.comp_dir, 5, "verify_in_path"):
        verify_in_path(ctx.tf_ctx, ctx.teams, first_box, kind=kind)
    # The firewalls' tz-base lands HERE, after the cutover — a pre-cutover restore
    # point would capture a firewallless network pretending to be in-path.
    print(f"  Snapshotting the firewalls as '{SNAP_BASE}' (post-cutover restore point)...")
    snap_results = run_concurrent(fw_targets, partial(snap_base, ctx, phase=5), max_workers=4)
    for t, r in zip(fw_targets, snap_results):
        if isinstance(r, Exception):
            print(f"  WARNING: snapshot '{SNAP_BASE}' failed on {t['vm_name']}: {r}")
            record_degradation(f"snapshot '{SNAP_BASE}' failed", f"{t['vm_name']}: {r}")
    # for reporting, not skipping: a resume re-pushes and the cutover is idempotent
    ctx.state["firewalls_bootstrapped"] = True
    ctx.save_state()
