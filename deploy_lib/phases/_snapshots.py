"""The restore points (tz-base before the sweep, tz-ready on a prepared range)."""

from functools import partial
from pathlib import Path

import providers

from common.constants import SNAP_BASE, SNAP_READY
from common.timing import timed
from common.utils import run_concurrent
from prepared.fingerprint import REFERENCE, record as record_fingerprint


def snap_base(ctx, t, phase=4):
# Take the pre-sweep SNAP_BASE restore point on one target (the run_concurrent unit).
#     Phase 4 takes the managed boxes'; phase 5 takes the firewalls' after the cutover.
    with timed(ctx.comp_dir, phase, "snapshot", t["vm_name"]):
        providers.of_ctx(ctx).restore_point_create(
            ctx, t, SNAP_BASE,
            description="tezcatlipoca: booted, networked, pre-sweep")
    if providers.platform_of_ctx(ctx) == providers.GCP and t.get("ip") and getattr(ctx, "tf_ctx", None):
        # Taking a machine image on GCP stops and restarts the instance; Windows boxes need
        # ~45-60s after restart before sshd answers again in phase 6.
        from common.ssh_ops import wait_for_boxes_ssh
        wait_for_boxes_ssh(ctx.tf_ctx, [t], timeout=300)


def snap_ready(ctx, t):
# Take the prepared SNAP_READY restore point on one target: built, not yet compromised.
    with timed(ctx.comp_dir, 8, "snapshot", t["vm_name"]):
        providers.of_ctx(ctx).restore_point_create(
            ctx, t, SNAP_READY,
            description="tezcatlipoca: built and hardened, implants not deployed")


def snap_red(ctx, red_summary):
# red01's prepared point: the C2 and its payload matrix exist, no implant is deployed yet.
#     A round resets here, so the re-arm reuses the matrix instead of freezing it again.
    if not red_summary:
        return
    from red import red01_ops
    # the platform's instance stem: a gcp machine is named after vm_name, and "red01" is not one
    target = {"vm_name": red01_ops.NAME, "vmid": red_summary["vmid"],
              "node": red_summary["node"]}
    with timed(ctx.comp_dir, 8, "snapshot", "red01"):
        providers.of_ctx(ctx).restore_point_create(
            ctx, target, SNAP_READY,
            description="tezcatlipoca: C2 + payload matrix built, implants not deployed")
    if providers.platform_of_ctx(ctx) == providers.GCP:
        # Taking the point stops the machine and this project re-assigns its ephemeral
        # address; the arm and every red call after this dial the recorded one.
        ip = providers.of_ctx(ctx).public_ip(ctx, target)
        if ip and ip != red_summary.get("red_ip"):
            print(f"  red01       : address re-assigned by the snapshot ({ip})")
            red_summary.update(ip=ip, red_ip=ip)
            if isinstance(red_summary.get("c2"), dict):
                red_summary["c2"]["box"] = ip
            ctx.save_state()


def snap_engine(ctx):
# The engine's prepared point: event.conf, credlist and seeded teams in place, clock stopped
#     and no inject yet, so a reset re-anchors the event without re-cloning the VM.
    target = {"vm_name": "quotient-engine", "vmid": ctx.engine_vmid, "node": ctx.node}
    with timed(ctx.comp_dir, 8, "snapshot", "engine"):
        providers.of_ctx(ctx).restore_point_create(
            ctx, target, SNAP_READY,
            description="tezcatlipoca: engine prepared, teams seeded, clock stopped")
    if providers.platform_of_ctx(ctx) == providers.GCP:
        # Same re-assignment as red01's: the rest of this phase (unpause, injects) dials
        # ctx.scoring_ip, and tf_ctx proxies every box hop through it.
        ip = providers.of_ctx(ctx).public_ip(ctx, target)
        if ip and ip != ctx.scoring_ip:
            print(f"  engine      : address re-assigned by the snapshot ({ip})")
            ctx.engine_mgmt_ip = ip
            ctx.scoring_ip = ip
            ctx.state["engine_mgmt_ip"] = ip
            if ctx.tf_ctx:
                ctx.tf_ctx["scoring_engine_ip"] = ip
            ctx.save_state()
        from common.ssh_ops import wait_for_http
        if wait_for_http(f"http://{ctx.scoring_ip}/api/login", timeout=180) is False:
            raise RuntimeError(
                f"Quotient engine at {ctx.scoring_ip} did not come back on HTTP after snapshot")


def snap_prepared(ctx):
# One prepared point for the whole range: every box, red01 and the engine, at one moment.
#     Taken once — a resume must never capture a disk an earlier attempt already armed.
#     The point is only half of it: what the range LOOKS like at that moment (rules, listeners,
#     bound ports, VM definitions) is recorded beside it, so a reset can show its work.
    # The provider answers "does this target already carry the point": the PVE snapshot
    # listing is a PVE call, and passing the zone as a node 500'd every gcp deploy at the
    # prepared snapshot (live 2026-11-29, scrim-one-gcp).
    impl = providers.of_ctx(ctx)

    def _points(target):
        return impl.restore_points_list(ctx, target)

    fresh = [t for t in ctx.all_targets if SNAP_READY not in _points(t)]
    if fresh:
        print(f"  Snapshotting {len(fresh)} box(es) as '{SNAP_READY}' (prepared)...")
        results = run_concurrent(fresh, partial(snap_ready, ctx), max_workers=4)
        errors = [(t, r) for t, r in zip(fresh, results) if isinstance(r, Exception)]
        for t, r in errors:
            print(f"  WARNING: snapshot '{SNAP_READY}' failed on {t['vm_name']}: {r}")
        if errors:
            raise errors[0][1]
    red = ctx.state.get("red") or {}
    # The vm_name is the platform's instance stem (gcp names the machine after it), so it is
    # the engine's and red01's real stems, not the role words.
    from red import red01_ops
    if red.get("vmid") and SNAP_READY not in _points(
            {"vm_name": red01_ops.NAME, "vmid": int(red["vmid"]),
             "node": red.get("node") or ctx.node}):
        snap_red(ctx, red)
    if SNAP_READY not in _points(
            {"vm_name": "quotient-engine", "vmid": ctx.engine_vmid, "node": ctx.node}):
        snap_engine(ctx)
    if not (Path(ctx.comp_dir) / REFERENCE).exists():
        record_fingerprint(ctx.comp_dir)
        print("  prepared      : restore point fingerprinted (boxes, engine, red01)")
