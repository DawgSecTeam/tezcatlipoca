"""The GCP provider facade: Compute Engine ranges — one VPC per run, labels for ownership."""

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common import utils
from common.ssh_ops import forget_engine_host_key, ssh_on_gateway, wait_for_ssh
from common.timing import timed
from providers.gcp import compute, image_ops, instance_ops, naming, network_ops
from providers.gcp.golden_ops import _build_one_golden, _ssh_public_key, build_golden_sets
from providers.gcp.naming import labels as ownership_labels
from providers.gcp.red01_ops import (
    MGMT_RED01_IP, RED01_TAG, _install_red01_deps, _pub_of, _red01_user_data,
    red01_deploy, red01_destroy, red01_occupant_verdict,
)
from providers.gcp.teardown_ops import (
    destroy_estate, pre_stop_boxes, standing_owned, sweep_tagged_leftovers,
)
from providers.gcp.windows_bootstrap import (
    BOOTSTRAP_STABLE_S, _SAFE_PW_RE, _chpasswd_cmd, windows_bootstrap, windows_startup_script,
)

PLATFORM = "gcp"
MGMT_ENGINE_IP = network_ops.MGMT_ENGINE_IP



def gateway_octet() -> int:
    return 2


def box_ip(identifier: int, last_octet: int) -> str:
    return f"192.168.{identifier}.{last_octet + 1}"


def engine_nic_name(index: int) -> str:
    return f"ens{5 + index}"


def exec_linux(node, vmid, cmd, timeout=120):
    raise NotImplementedError("GCP has no guest agent; use SSH via engine gateway")


def exec_windows(node, vmid, script, timeout=120):
    raise NotImplementedError("GCP has no guest agent; use SSH via engine gateway")


def _creds():
    return compute.session()


def _prefix(ctx):
    return naming.prefix(ctx.comp_name, ctx.run_id)



def _instance_name(prefix, target):
    return naming.instance_name(prefix, target["vm_name"])



def reclaim_interrupted(ctx):
    """This same run's crash leftovers (instances only; images carry hash stamps)."""
    creds = _creds()
    ours = [i for i in compute.instances(creds)
            if naming.owned(i, ctx.comp_name, ctx.run_id)]
    if any(i["labels"].get(naming.LABEL_ROLE) not in naming.BUILD_ROLES for i in ours):
        raise RuntimeError("A deployed GCP instance is standing. Resume or destroy the range first.")
    if not ours:
        print("  Reclaim: nothing of this run left standing")
        return
    for info in ours:
        instance_ops.delete(creds, info["name"])
        print(f"  reclaiming {info['name']} (this run's interrupted attempt)")



def _engine_ports(comp_dir):
    """Team-facing engine ports: the scoreboard plus every C2 gateway port the engine DNATs."""
    from red import c3rberus_ops, gaia_ops, sliver_ops
    ports = {"80", str(gaia_ops.c2_plan(comp_dir)["callback_port"])}
    if sliver_ops.sliver_enabled(comp_dir):
        ports |= {str(spec["gateway"]) for spec in sliver_ops.transport_ports().values()}
    if c3rberus_ops.selected(comp_dir):
        ports |= {str(spec["gateway"]) for spec in c3rberus_ops.extend_transport_map({}).values()}
    return ports


def engine_template(ctx):
    from common.targets import has_in_path_firewall, slot_team_identifiers
    from common.utils import compfile_value, stages_red
    from engine import template_freeze
    from engine.engine_bootstrap_ops import bootstrap_scoring_engine
    from engine.engine_identity_ops import clean_engine_for_template, stamp_engine_build
    from estate import config
    from guests.box_settle_ops import _box_settled_via_ssh, wait_boxes_settled

    creds = _creds()
    prefix = _prefix(ctx)
    network_ops.ensure_network(ctx.document(), comp_name=ctx.comp_name, run_id=ctx.run_id,
                               team_identifiers=slot_team_identifiers(ctx),
                               in_path=has_in_path_firewall(ctx), red=stages_red(ctx.comp_dir),
                               engine_ports=_engine_ports(ctx.comp_dir))
    name = naming.image_name(prefix, "engine")
    base = image_ops.resolve_base(creds, "engine-base")
    quotient_ref = compfile_value(ctx.comp_dir / "Compfile", "quotient_ref")
    base_key = int.from_bytes(hashlib.sha256(base.encode()).digest()[:8], "big")
    engine_inputs = template_freeze.engine_hash_inputs(base_key, quotient_ref,
                                                       bootstrap_scoring_engine,
                                                       platform=PLATFORM)
    engine_hash = template_freeze.hash_from_inputs(engine_inputs)
    stored = template_freeze.load_template_hashes(ctx.comp_dir)

    existing = compute.image(creds, name)
    if existing is not None:
        naming.require_owned(existing, ctx.comp_name, ctx.run_id, "engine-template")
    rebuild = True
    if existing is not None:
        if image_ops.image_hash(existing) == image_ops.hash_value(engine_hash):
            print(f"  Engine image hash matches — reusing {name}")
            rebuild = False
        elif not template_freeze.frozen_gate(
                ctx.comp_dir, (stored.get("engine") or {}).get("inputs"),
                engine_inputs, "engine template"):
            print(f"  Engine image {name}: frozen — keeping the stamped image")
            rebuild = False
    else:
        kept = image_ops.find_kept_template_image(
            creds, ctx.comp_name, "engine-template", engine_hash, suffix="-engine-img")
        if kept is not None:
            print(f"  Engine image hash matches kept {kept['name']} — adopting as {name}")
            image_ops.adopt_kept_image(
                creds, name, kept,
                labels={**ownership_labels(ctx.comp_name, ctx.run_id, "engine-template"),
                        image_ops.HASH_LABEL: engine_hash})
            rebuild = False
    if rebuild:
        if existing is not None:
            print("  Engine image hash differs — rebuilding...")
            image_ops.delete_image(creds, name)
        vm_name = f"{prefix}-enginebuild"
        old_build = compute.instance(creds, vm_name)
        if old_build is not None:
            naming.require_owned(old_build, ctx.comp_name, ctx.run_id, "engine-build")
            instance_ops.delete(creds, vm_name)
        username = config.active().engine.username
        build = instance_ops.create(
            creds, vm_name, image=base,
            machine=instance_ops.machine_type(4, 8192),
            nics=[instance_ops.nic(naming.subnet_name(prefix, "mgmt"), MGMT_ENGINE_IP,
                                   external="EPHEMERAL")],
            labels=ownership_labels(ctx.comp_name, ctx.run_id, "engine-build"),
            disk_gb=40, network_tags=(network_ops.ENGINE_TAG,),
            meta=instance_ops.metadata(username, _ssh_public_key()))
        build_ip = (build["networkInterfaces"][0].get("accessConfigs") or [{}])[0].get("natIP")
        forget_engine_host_key(build_ip)
        print(f"    engine build VM {build_ip} (from {base})")
        if not wait_for_ssh(Path(ctx.ssh_key_abs), username, build_ip, timeout=900):
            raise RuntimeError(f"engine-template build VM {build_ip} never accepted SSH")
        build_ctx = {"ssh_key_path": str(ctx.ssh_key_abs), "vm_username": username,
                     "box_username": username, "scoring_engine_ip": build_ip,
                     "platform": PLATFORM, "engine_build": {"name": vm_name}}
        stamp_engine_build(build_ctx, template_freeze.engine_template_vmid(ctx.engine_vmid))

        def build_ssh(ctx, _ip, cmd, *, timeout, user):
            return ssh_on_gateway(ctx, cmd, timeout=timeout)

        unsettled = wait_boxes_settled(
            [{"vmid": ctx.engine_vmid, "ip": build_ip}], None, timeout=600,
            ssh_fallback=lambda target: _box_settled_via_ssh(build_ctx, target, run=build_ssh),
            cloud_init_ctx=build_ctx, cloud_init_run=build_ssh)
        if unsettled:
            print("    WARNING: engine build VM never fully settled — proceeding")
            utils.record_degradation("engine build VM never fully settled", build_ip)
        bootstrap_scoring_engine(build_ctx, ctx.postgres_password, ctx.redis_password,
                                 quotient_ref=quotient_ref)
        clean_engine_for_template(build_ctx,
                                  template_freeze.engine_template_vmid(ctx.engine_vmid))
        instance_ops.stop(creds, vm_name)
        image_ops.create_from_instance(
            creds, name, compute.instance(creds, vm_name),
            labels={**ownership_labels(ctx.comp_name, ctx.run_id, "engine-template"),
                    image_ops.HASH_LABEL: engine_hash})
        instance_ops.delete(creds, vm_name)
        print(f"    {name} is the engine template image (hash stamped)")
    ctx.state["engine_template_vmid"] = template_freeze.engine_template_vmid(ctx.engine_vmid)
    ctx.state["engine_template_hash"] = engine_hash
    template_freeze.save_template_hashes(
        ctx.comp_dir, engine={"hash": engine_hash, "inputs": engine_inputs})
    ctx.save_state()
    document = ctx.document()
    document.record("engine_template", compute.zone(), name)
    document.save()
    return name


def create_estate(ctx):
    from common.targets import has_in_path_firewall, slot_team_identifiers
    from common.utils import stages_red
    from estate import config

    creds = _creds()
    prefix = _prefix(ctx)
    teams = slot_team_identifiers(ctx)
    document = ctx.document()
    with timed(ctx.comp_dir, 2, "create_network"):
        net = network_ops.ensure_network(
            document, comp_name=ctx.comp_name, run_id=ctx.run_id,
            team_identifiers=teams, in_path=has_in_path_firewall(ctx),
            red=stages_red(ctx.comp_dir))
    engine_name = _instance_name(prefix, {"vm_name": "quotient-engine"})
    engine_image = naming.image_name(prefix, "engine")
    username = config.active().engine.username
    engine = compute.instance(creds, engine_name)
    if engine is not None:
        naming.require_owned(engine, ctx.comp_name, ctx.run_id, "engine")
    else:
        nics = [instance_ops.nic(net["mgmt_subnet"], MGMT_ENGINE_IP,
                                 external="EPHEMERAL")]
        for identifier in teams:
            nics.append(instance_ops.nic(naming.subnet_name(prefix, "t", identifier),
                                         utils.engine_team_gateway(identifier, PLATFORM)))
        if has_in_path_firewall(ctx):
            for identifier in teams:
                nics.append(instance_ops.nic(naming.subnet_name(prefix, "w", identifier),
                                             f"172.31.{identifier}.1"))
        if stages_red(ctx.comp_dir):
            nics.append(instance_ops.nic(naming.subnet_name(prefix, "red"), "10.200.0.2"))
        instance_ops.create(
            creds, engine_name,
            image=f"projects/{creds['project_id']}/global/images/{engine_image}",
            machine=instance_ops.machine_type(4, 8192), nics=nics,
            labels=ownership_labels(ctx.comp_name, ctx.run_id, "engine",
                                    unit=ctx.engine_vmid),
            disk_gb=40, network_tags=(network_ops.ENGINE_TAG,),
            can_ip_forward=True,
            meta=instance_ops.metadata(username, _ssh_public_key()))
    document.record("engine", compute.zone(), engine_name, vmid=ctx.engine_vmid)
    document.save()
    network_ops.ensure_engine_route(creds, prefix, engine_name, teams)
    primary = instance_ops.primary_nic_info(creds, engine_name)
    if not primary["public"]:
        raise RuntimeError("the engine's external IP is missing — the mgmt NIC create failed")
    ctx.engine_mgmt_ip = primary["public"]
    ctx.state["engine_mgmt_ip"] = primary["public"]
    document.section("identity")["engine_mgmt_ip"] = primary["public"]
    ctx.save_state()
    ctx.engine_nic_macs = instance_ops.nic_macs(creds, engine_name)
    print(f"  Engine: {engine_name} at {primary['public']} (mgmt)")



def apply_team_boxes(ctx, sources):
    _apply_targets(ctx, ctx.all_targets)


def _apply_targets(ctx, targets):
    creds = _creds()
    prefix = _prefix(ctx)
    from common.utils import is_unmanaged
    from common.windows_ops import is_windows_template
    from golden.golden_ops import windows_plan_features
    for target in targets:
        if is_unmanaged(target["box"]):
            raise SystemExit(f"  ERROR: unmanaged box {target['box']['name']} has no gcp path — the "
                             f"platform matrix refuses this lineup")
    document = ctx.document()
    doc_lock = threading.Lock()
    ssh_pub = _ssh_public_key()

    def _create_one(target):
        box = target["box"]
        name = _instance_name(prefix, target)
        info = compute.instance(creds, name)
        if info is not None:
            naming.require_owned(info, ctx.comp_name, ctx.run_id, "team_box")
            with doc_lock:
                document.record("team_box", compute.zone(), name, vmid=target["vmid"])
                document.save()
            return
        golden_image = naming.image_name(prefix, "golden", box["name"])
        if is_windows_template(box["template"]):
            meta = instance_ops.metadata(
                ctx.box_username, ssh_pub,
                windows_startup_ps1=windows_startup_script(
                    windows_plan_features(ctx.comp_dir, box["name"]),
                    ctx.box_password))
        else:
            meta = instance_ops.metadata(ctx.box_username, ssh_pub)
        instance_ops.create(
            creds, name,
            image=f"projects/{creds['project_id']}/global/images/{golden_image}",
            machine=instance_ops.machine_type(box["cpu"], box["memory_mb"]),
            nics=[instance_ops.nic(naming.subnet_name(prefix, "t", target["identifier"]),
                                   target["ip"])],
            labels=ownership_labels(ctx.comp_name, ctx.run_id, "team_box",
                                    unit=target["vmid"]),
            network_tags=(naming.team_tag(target["identifier"]),),
            disk_gb=box.get("disk_gb") or 0,
            meta=meta)
        with doc_lock:
            document.record("team_box", compute.zone(), name, vmid=target["vmid"])
            document.save()

    if len(targets) <= 1:
        for target in targets:
            _create_one(target)
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            list(pool.map(_create_one, targets))


def recreate_box(ctx, target):
    from common.constants import GOLDEN_TAG
    from common.windows_ops import is_windows_template
    from golden.golden_ops import windows_plan_features
    creds = _creds()
    prefix = _prefix(ctx)
    name = _instance_name(prefix, target)
    golden = naming.image_name(prefix, "golden", target["box"]["name"])
    image = compute.image(creds, golden)
    if image is None or image.get("status") != "READY":
        raise RuntimeError(f"Golden image {golden} is unavailable")
    naming.require_owned(image, ctx.comp_name, ctx.run_id, GOLDEN_TAG)
    info = compute.instance(creds, name)
    if info is not None:
        naming.require_owned(info, ctx.comp_name, ctx.run_id, "team_box")
        instance_ops.stop(creds, name)
        instance_ops.delete(creds, name)
    _apply_targets(ctx, [target])
    if is_windows_template(target["box"]["template"]):
        windows_bootstrap(ctx, target,
                          features=windows_plan_features(ctx.comp_dir, target["box"]["name"]))



def restore_point_create(ctx, target, name, description=""):
    creds = _creds()
    prefix = _prefix(ctx)
    instance = _instance_name(prefix, target)
    info = compute.instance(creds, instance)
    if info is None:
        raise RuntimeError(f"Cannot take snapshot {name}: {instance} does not exist")
    naming.require_owned(info, ctx.comp_name, ctx.run_id)
    machine_image = naming.machine_image_name(prefix, target["vm_name"], name)
    was_running = info.get("status") != "TERMINATED"
    if was_running:
        instance_ops.stop(creds, instance, timeout=1800)
    try:
        image_ops.machine_image_mark(
            creds, machine_image, instance,
            ownership_labels(ctx.comp_name, ctx.run_id, unit=target["vmid"]))
    finally:
        if was_running:
            instance_ops.start(creds, instance)
    return True


def public_ip(ctx, target):
    creds = _creds()
    return instance_ops.primary_nic_info(creds, _instance_name(_prefix(ctx), target))["public"]


def restore_points_list(ctx, target):
    creds = _creds()
    prefix = _prefix(ctx)
    head = f"{_instance_name(prefix, target)}-"
    marks = set()
    for name in image_ops.list_marks(creds, ownership_labels(ctx.comp_name, ctx.run_id),
                                     ready_only=True):
        if name.startswith(head):
            marks.add(name[len(head):])
    return marks


def restore_point_rollback(ctx, target, name):
    creds = _creds()
    prefix = _prefix(ctx)
    instance = _instance_name(prefix, target)
    info = compute.instance(creds, instance)
    mark = naming.machine_image_name(prefix, target["vm_name"], name)
    snapshot = compute.machine_image(creds, mark)
    if snapshot is None:
        raise SystemExit(f"  ERROR: no machine image {mark} to roll back to — take the point "
                         f"first (a deploy's phase 8 does), or redeploy the range.")
    naming.require_owned(snapshot, ctx.comp_name, ctx.run_id)
    if snapshot.get("status", "READY") != "READY":
        raise RuntimeError(f"Machine image {mark} is not ready")
    if info is not None:
        naming.require_owned(info, ctx.comp_name, ctx.run_id)
    source = {**(info or {}), **(snapshot.get("sourceInstanceProperties") or {}),
              **(snapshot.get("instanceProperties") or {})}
    nics = [{"subnetwork": nic["subnetwork"], "networkIP": nic.get("networkIP")}
            for nic in source.get("networkInterfaces") or []]
    for nic, live in zip(nics, source.get("networkInterfaces") or []):
        if live.get("accessConfigs"):
            first = live["accessConfigs"][0]
            nic["accessConfigs"] = [{"name": first.get("name") or "External NAT",
                                     "type": first.get("type") or "ONE_TO_ONE_NAT"}]
    machine = (source.get("machineType") or "").rsplit("/", 1)[-1]
    if not machine or not nics:
        raise RuntimeError(f"Machine image {mark} has no recoverable machine type or NICs")
    labels = dict(source.get("labels") or {})
    labels.update(ownership_labels(ctx.comp_name, ctx.run_id, unit=target["vmid"]))
    if naming.LABEL_ROLE not in labels:
        labels[naming.LABEL_ROLE] = {"quotient-engine": "engine", "tlaloc-red01": "red01"}.get(
            target["vm_name"], "team_box")
    if info is not None:
        instance_ops.delete(creds, instance)
    created = instance_ops.create(
        creds, instance,
        machine_image=f"projects/{creds['project_id']}/global/machineImages/{mark}",
        machine=machine, nics=nics, labels=labels,
        network_tags=((source.get("tags") or {}).get("items") or ()),
        meta={"items": (source.get("metadata") or {}).get("items") or []},
        can_ip_forward=bool(source.get("canIpForward")))
    public = instance_ops.primary_nic_info(creds, instance).get("public") or ""
    comp_dir = getattr(ctx, "comp_dir", None)
    if public and comp_dir:
        from estate import state as estate_state

        def _update_ip(document):
            identity = document.data.setdefault("identity", {})
            red = document.data.get("red") or {}
            if (identity.get("scoring_vm_id") is not None
                    and int(target.get("vmid") or -1) == int(identity["scoring_vm_id"])
                    and identity.get("engine_mgmt_ip") != public):
                identity["engine_mgmt_ip"] = public
                print(f"  rollback  : engine address re-recorded as {public}")
            elif (red.get("vmid") is not None
                  and int(target.get("vmid") or -1) == int(red["vmid"])):
                red.update(ip=public, red_ip=public)
                if isinstance(red.get("c2"), dict):
                    red["c2"]["box"] = public
                print(f"  rollback  : red01 address re-recorded as {public}")

        estate_state.update(comp_dir, _update_ip)
    print(f"  rollback  : {target['vm_name']} re-created from {name}")
    return created


def restore_point_hint(ctx, target):
    if not restore_points_list(ctx, target):
        return (f"no machine images for {target['vm_name']} — either this range predates "
                f"snapshotting or the machine-images quota filled. Use --mode "
                f"reconfigure on gcp.")
    return ""



def pause_estate(document, *, log=print):
    creds = compute.session()
    identity = document.data.get("identity") or {}
    comp = identity.get("comp_name") or ""
    run_id = identity.get("run_id") or ""
    if not comp or not naming.run_hex(run_id):
        raise RuntimeError("GCP pause requires a competition and a valid run ID")
    team_names = {row["name"] for row in document.resources("team_box")
                  if row.get("name")}
    failures, paused = [], []
    for info in compute.instances(creds):
        if info["name"] not in team_names:
            continue
        if not naming.owned(info, comp, run_id) or info.get("status") != "RUNNING":
            continue
        try:
            if instance_ops.suspend(creds, info["name"]):
                paused.append(info["name"])
                log(f"  Paused instance {info['name']}")
        except Exception as e:                               # noqa: BLE001
            failures.append(f"{info['name']}: {e}")
    if failures:
        raise RuntimeError("could not pause every team box: " + "; ".join(failures))
    return paused


def live_unit_numbers(comp_name="", run_id=""):
    creds = compute.session()
    units = set()
    for info in compute.instances(creds):
        if comp_name and not naming.owned(info, comp_name, run_id or None,
                                          allow_any_run=not run_id):
            continue
        raw = (info.get("labels") or {}).get(naming.LABEL_UNIT)
        if raw:
            try:
                units.add(int(raw))
            except ValueError:
                continue
    return units
