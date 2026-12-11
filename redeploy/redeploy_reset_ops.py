"""Redeploy mode reset: per-box cheapest-that-works ladder (tz-ready, tz-base + replant, rebuild)."""

import ipaddress
import json
import time

import pipeline_api

from common.constants import SNAP_BASE, SNAP_READY
from common.pam_bundle import capture_pam_bundle
from infra.guest_exec import wait_for_guest_agent
import providers
from infra.lifecycle import list_snapshots, rollback_snapshot
from common.ssh_ops import classify_ssh_failure, ssh_on_gateway, wait_for_http
from estate import state as estate_state
from redeploy.redeploy_select_ops import box_platform
from redeploy.redeploy_plant_ops import prepare_nakon_assets
from redeploy.redeploy_light_ops import mode_rollback
from redeploy.redeploy_rebuild_ops import mode_rebuild


def scored_ports_for(comp_dir):
    path = comp_dir / "box_services.json"
    if not path.exists():
        return {}
    try:
        pins_by_box = json.loads(path.read_text())
    except json.JSONDecodeError:
        return {}
    # Private name: quotient's own port map, the same one that builds event.conf.
    from quotient.setup import _SERVICE_TO_CHECK
    ports = {}
    for box_name, pins in pins_by_box.items():
        out = set()
        for pin in pins or []:
            if isinstance(pin, dict) and pin.get("plant_only"):
                continue
            name = pin if isinstance(pin, str) else pin.get("name")
            port = pin.get("port") if isinstance(pin, dict) else None
            if not port:
                mapped = _SERVICE_TO_CHECK.get(name)
                port = mapped[1].get("Port") if mapped else None
            if port:
                try:
                    out.add(int(port))
                except (TypeError, ValueError):
                    pass
        if out:
            ports[box_name] = sorted(out)
    return ports


def ports_closed_from_engine(ctx, ip, ports, per_port_timeout=3):
    # The engine is Quotient's own vantage: an in-path firewall is traversed exactly as scoring does.
    if not ports:
        return set()
    try:
        # The address is interpolated into a remote `bash -c` probe: only a validated IPv4
        # literal may reach it, so boxes.json cannot smuggle shell text into the engine.
        ip = str(ipaddress.IPv4Address(str(ip)))
    except ValueError:
        return set(ports)
    probe = "; ".join(
        f"timeout {per_port_timeout} bash -c 'echo > /dev/tcp/{ip}/{p}' 2>/dev/null "
        f"&& echo P{p}=OK || echo P{p}=CLOSED"
        for p in ports)
    try:
        r = ssh_on_gateway(ctx, probe, timeout=per_port_timeout * len(ports) + 20)
    except Exception:
        return set(ports)
    if r.returncode != 0:
        return set(ports)
    tokens = set((r.stdout or "").split())
    return {p for p in ports if f"P{p}=OK" not in tokens}


RESET_PROBE_ATTEMPTS = 3
RESET_PROBE_GAP_S = 20
# Per-section budget: an agent that dies mid-capture must not hold an escalation for minutes.
PAM_BUNDLE_TIMEOUT_S = 20


def _capture_pam_bundle(comp_dir, node, t, detail, *, run_id=None, teams=None, boxes=None):
    # The live trap is the only evidence — capture it before the next rung destroys the disk.
    # It lands in the run's artifacts folder; teardown does not archive comp_dir/evidence.
    from artifacts_lib.lifecycle import test_folder_for_teardown
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    try:
        path, _manifest = test_folder_for_teardown(
            comp_dir, run_id=run_id, teams=teams, boxes=boxes, node=node,
            script="redeploy-competition.py")
        dest = path / "evidence" / "pam-trap" / f"{stamp}-{t['team_key']}-{t['box_name']}"
        result = capture_pam_bundle(
            t.get("node") or node, t["vmid"], dest, timeout=PAM_BUNDLE_TIMEOUT_S,
            metadata={"source": "redeploy --mode reset", "team": t["team_key"],
                      "box": t["box_name"], "vm_name": t["vm_name"], "verdict": "pam-trap",
                      "detail": detail})
    except (Exception, SystemExit) as e:             # noqa: BLE001 - must not change reset
        print(f"    WARNING: PAM support-bundle capture failed ({type(e).__name__}) — "
              f"reset continues")
        return
    print(f"    PAM support bundle: {dest} ({result['captured']} section(s))")


def probe_box_health(ctx, t, ports, node):
    # The SSH leg catches the planted-box trap: it dies at SSH preauth with its ports still listening.
    node = t.get("node") or node
    windows = box_platform(t["box"]) == "windows"
    # gcp has no guest agent: a Windows box's channel is the sshd its startup script installs
    # (the probe the deploy's readiness wait uses).
    gcp = (ctx or {}).get("platform") == "gcp"
    detail = "no attempt"
    for attempt in range(1, RESET_PROBE_ATTEMPTS + 1):
        if attempt > 1:
            time.sleep(RESET_PROBE_GAP_S)
        if windows and gcp:
            from common.ssh_ops import ssh_via_gateway
            ok = ssh_via_gateway(ctx, t["ip"], "cmd /c echo ok", timeout=20,
                                 user=ctx.get("box_username", "ubuntu")).returncode == 0
            if not ok:
                detail = "ssh not answering"
                continue
        elif windows:
            if not wait_for_guest_agent(node, t["vmid"], timeout=20):
                detail = "guest agent silent"
                continue
        else:
            klass = classify_ssh_failure(ctx, t["ip"], user=ctx.get("box_username", "ubuntu"))
            if klass == "pam-trap":
                return "pam-trap", ("SSH dies at the PAM account stage preauth — planted-box "
                                    "restart trap (docs/known-issues.md)")
            if klass != "ok":
                detail = f"ssh {klass}"
                continue
        missing = ports_closed_from_engine(ctx, t["ip"], ports)
        if not missing:
            return "healthy", ("ssh + scored ports" if windows and gcp else
                               "guest agent + scored ports" if windows else "ssh + scored ports")
        detail = "closed scored port(s): " + ", ".join(str(p) for p in sorted(missing))
    return "unhealthy", detail



def _gcp_restore(rctx):
    """The gcp restore-point API and the context it needs: a machine image restores by
    RECREATING the instance, so the provider owns both the listing and the rollback."""
    import types
    from common.utils import competition_name
    state = rctx.state or {}
    ctx = types.SimpleNamespace(comp_name=competition_name(rctx.comp_dir),
                                run_id=state.get("run_id") or "",
                                comp_dir=rctx.comp_dir)
    return providers.resolve(providers.GCP), ctx


def _is_gcp(rctx):
    return ((rctx.state or {}).get("platform") or "proxmox") == "gcp"


def _points(rctx, target):
    if _is_gcp(rctx):
        impl, ctx = _gcp_restore(rctx)
        return impl.restore_points_list(ctx, target)
    return list_snapshots(target.get("node") or rctx.node, target["vmid"])


def _rollback(rctx, target, point):
    if _is_gcp(rctx):
        impl, ctx = _gcp_restore(rctx)
        impl.restore_point_rollback(ctx, target, point)
        return
    rollback_snapshot(target.get("node") or rctx.node, target["vmid"], point)

def mode_prepared(targets, rctx):
    """Range-atomic reset to the prepared restore points; competition-ops.py start re-arms.

    Not a per-box ladder: a rolled-back DC beside a live member is a dead trust, and boxes
    carrying round-N implants beside a pre-seed red01 is the desync the prepared points
    exist to remove. A range that cannot reset whole is a range to redeploy.
    """
    ctx, node, comp_dir, state = rctx.ctx, rctx.node, rctx.comp_dir, rctx.state
    teams, boxes = rctx.teams or {}, rctx.boxes or []
    whole = len(teams) * len(boxes)
    if len(targets) != whole:
        raise SystemExit(
            f"  ERROR: --mode prepared resets the WHOLE range ({whole} box(es)); the selection "
            f"covers {len(targets)}. Reset everything, or use --mode reset for a per-box repair.")

    box_vms = [{"vm_name": t["vm_name"], "vmid": t["vmid"], "node": t.get("node") or node}
               for t in targets]
    serial_vms = []
    red = state.get("red") or {}
    if red.get("vmid"):
        # A gcp machine is named after its vm_name: the platform's stems, not the role words.
        serial_vms.append({"vm_name": "tlaloc-red01" if _is_gcp(rctx) else "red01",
                           "vmid": int(red["vmid"]), "node": red.get("node") or node})
    engine_vmid = state.get("scoring_vm_id")
    if engine_vmid:
        serial_vms.append({"vm_name": "quotient-engine" if _is_gcp(rctx) else "engine",
                           "vmid": int(engine_vmid), "node": state.get("node") or node})
    vms = box_vms + serial_vms

    missing = [v["vm_name"] for v in vms if SNAP_READY not in _points(rctx, v)]
    if missing:
        raise SystemExit(
            f"  ERROR: no '{SNAP_READY}' restore point on {', '.join(missing)} — this range "
            f"predates prepared snapshots; use --mode reset (the repair ladder).")

    print(f"\n  Prepared reset: rolling {len(vms)} VM(s) back to '{SNAP_READY}'...")
    from common.utils import run_concurrent

    def _rollback_one(v):
        print(f"    {v['vm_name']}: rollback")
        _rollback(rctx, v, SNAP_READY)

    results = run_concurrent(box_vms, _rollback_one, max_workers=4)
    for r in results:
        if isinstance(r, Exception):
            raise r
    for v in serial_vms:
        _rollback_one(v)

    # A gcp recreate re-assigns the engine's and red01's public addresses and the provider
    # records them in the document; every wait and gate below dials them, and the write at the
    # end must not put the pre-rollback values back.
    if _is_gcp(rctx):
        ctx.update(pipeline_api.engine_ctx(comp_dir))
        state.update(estate_state.read_flat(comp_dir) or {})
        red = state.get("red") or red

    # The engine's point holds the teams and a stopped clock; the rollback took the inject
    # windows with it, so start must recreate them anchored at now.
    state["engine_unpaused"] = False
    state.pop("injects_created", None)
    state.pop("injects_fingerprint", None)
    state.pop("started", None)
    state["red_staged"] = True
    state["red_loop_held"] = True
    state.pop("red_deployed", None)
    estate_state.write_flat(comp_dir, state)

    pipeline_api.wait_for_boxes_ssh(ctx, targets, timeout=900)
    if wait_for_http(f"http://{ctx['scoring_engine_ip']}/api/login", timeout=180) is False:
        raise RuntimeError(
            f"Quotient did not come back on HTTP at {ctx['scoring_engine_ip']} after rollback")
    if red.get("red_ip"):
        # The rollback restored whatever unit enablement that snapshot carried. A prepared
        # range is unarmed by contract, so the reset holds red itself — otherwise the reboot it
        # just caused starts the loop, and the range attacks with no event open.
        from red import sliver_ops, tlaloc_ops
        tlaloc_ops.hold_unit(ctx["ssh_key_path"], red["red_ip"])
        print(f"  red01       : {tlaloc_ops.UNIT} stopped and disabled — the range is held")
        c2 = sliver_ops.sliver_enabled(comp_dir)
        if c2:
            # Same reasoning as the hold for the C2: a rebooted red01 restores its listeners on
            # whichever of its Sliver servers gets there first, and that is not the state a fresh
            # deploy leaves. The arm reconciles too; doing it here is what lets the comparison
            # below honestly say "restored".
            tlaloc_ops.bring_up_listeners(ctx["ssh_key_path"], red["red_ip"])
            print("  red01       : C2 listeners reconciled onto the main server")
        # The engine's red DNAT rules are NOT reinstalled here: the restore point carries the
        # `range-red-firewall` script and its enabled timer, and the timer re-asserts the kernel
        # chains within 35 s of this boot. Installing them from the reset as well would hide a
        # broken timer behind the reset's own work — the comparison below is what has to hold.
    # The claim itself, measured rather than asserted: what the range was at the snapshot,
    # against what this rollback produced.
    from prepared import fingerprint
    diffs = fingerprint.check(comp_dir)
    for line in diffs:
        print(f"    {line}")
    failures = [d for d in diffs if not d.startswith("note:")]
    if failures:
        raise SystemExit("  ERROR: the rollback did not restore the prepared point: "
                         + "; ".join(failures[:5])
                         + " — this range is not a clean start; investigate before arming.")
    print(f"\n  Prepared: {len(vms)} VM(s) reset to the built-but-unarmed state. Re-arm with:")
    print(f"      python3 competition-ops.py start --comp-dir {comp_dir}")
    return targets, {}


def mode_reset(targets, rctx):
    # A PAM-trap box escalates one rung, not straight to rebuild: the trap lives on the post-plant disk.
    ctx, node, comp_dir, boxes = rctx.ctx, rctx.node, rctx.comp_dir, rctx.boxes
    print(f"\n  Reset ladder: '{SNAP_READY}' rollback -> '{SNAP_BASE}' rollback + replant "
          f"-> golden rebuild. Escalating only the boxes each rung leaves unhealthy.")
    ports_by_box = scored_ports_for(comp_dir)
    levels = {}
    assets = []

    def nakon_assets():
        if not assets:
            assets.extend(prepare_nakon_assets(comp_dir, boxes))
        return assets

    def _rung(batch, run):
        try:
            return run(batch) or [], []
        except (Exception, SystemExit) as e:
            print(f"    rung failed wholesale ({type(e).__name__}: {e}) — escalating the batch")
            return [], list(batch)

    def _split_by_snapshot(batch, snap):
        have, missing = [], []
        for t in batch:
            if snap in _points(rctx, t):
                have.append(t)
            else:
                missing.append(t)
        return have, missing

    def _probe_all(batch, level_label):
        escalate = []
        for t in batch:
            verdict, detail = probe_box_health(ctx, t, ports_by_box.get(t["box_name"], ()), node)
            name = f"{t['team_key']}/{t['box_name']}"
            if verdict == "healthy":
                print(f"    {name}: healthy ({detail})")
                levels[t["vm_name"]] = level_label
            elif verdict == "pam-trap":
                print(f"    {name}: PAM PLANTED-BOX TRAP — {detail}")
                _capture_pam_bundle(comp_dir, node, t, detail,
                                    run_id=rctx.state.get("run_id"),
                                    teams=rctx.teams, boxes=rctx.boxes)
                escalate.append(t)
            else:
                print(f"    {name}: unhealthy ({detail})")
                escalate.append(t)
        return escalate

    pending = list(targets)

    have_ready, pending = _split_by_snapshot(pending, SNAP_READY)
    for t in pending:
        print(f"    {t['team_key']}/{t['box_name']}: no '{SNAP_READY}' snapshot — starts at rung 2")
    if have_ready:
        print(f"\n  [reset 1/3] {len(have_ready)} box(es): rollback to '{SNAP_READY}'...")
        restored, carry = _rung(have_ready, lambda b: mode_rollback(
            b, rctx, SNAP_READY, None, None, reconfigure=False))
        pending += carry + _probe_all(restored, f"'{SNAP_READY}' rollback")

    have_base, pending = _split_by_snapshot(pending, SNAP_BASE)
    for t in pending:
        print(f"    {t['team_key']}/{t['box_name']}: no '{SNAP_BASE}' snapshot — starts at rebuild")
    if have_base:
        print(f"\n  [reset 2/3] {len(have_base)} box(es): rollback to '{SNAP_BASE}' + replant...")
        cfg, bundle = nakon_assets()
        restored, carry = _rung(have_base, lambda b: mode_rollback(
            b, rctx, SNAP_BASE, cfg, bundle, reconfigure=True))
        pending += carry + _probe_all(restored, f"'{SNAP_BASE}' rollback + replant")

    if pending:
        print(f"\n  [reset 3/3] {len(pending)} box(es): rebuild from golden template...")
        cfg, bundle = nakon_assets()
        rebuilt, carry = _rung(pending, lambda b: mode_rebuild(
            b, rctx, cfg, bundle))
        pending += carry + _probe_all(rebuilt, "golden rebuild")

    print(f"\n{'='*64}")
    print("  Reset summary")
    print(f"{'='*64}")
    still_broken = []
    fixed = []
    for t in targets:
        name = f"{t['team_key']}/{t['box_name']}"
        label = levels.get(t["vm_name"])
        if label:
            fixed.append(t)
            print(f"    {name}: fixed via {label}")
        else:
            still_broken.append(t)
            print(f"    {name}: STILL BROKEN (every rung failed — see the per-box lines above)")
    if still_broken:
        raise SystemExit(
            f"\n  {len(still_broken)} box(es) remain broken after the full reset ladder — "
            f"diagnose by hand (verify-competition.py, engine console) before re-running.")
    return fixed, levels
