"""GCP golden image construction and adoption."""

import json
from pathlib import Path

from common.constants import GOLDEN_TAG
from providers.gcp import compute, image_ops, instance_ops, naming
from providers.gcp.naming import labels as ownership_labels
from providers.gcp.windows_bootstrap import _chpasswd_cmd, windows_bootstrap, windows_startup_script


def _ssh_public_key():
    from estate import config
    pub = Path(str(config.ssh_key_path()) + ".pub")
    return pub.read_text().strip() if pub.is_file() else ""


def build_golden_sets(ctx, stored, coverage_recorder):
    """Per box type: instance from base image -> plant -> custom image stamped with golden hash."""
    from engine import template_freeze
    from golden import golden_target_ops

    creds = compute.session()
    prefix = naming.prefix(ctx.comp_name, ctx.run_id)
    targets = golden_target_ops.golden_targets(ctx.engine_vmid, ctx.teams, ctx.boxes,
                                               slot=0, anchor_identifier=None)
    machine_cfg = json.loads(ctx.golden_config_path.read_text())["machines"]
    by_box = {m["name"].removesuffix("-golden"): m for m in machine_cfg}
    golden_ids = {}

    for target in targets:
        box = target["box"]["name"]
        image = naming.image_name(prefix, "golden", box)
        machine = naming.instance_name(prefix, target["vm_name"])
        digest = (ctx.golden_hashes or {}).get(box) or ""
        existing = compute.image(creds, image)
        if existing is not None:
            naming.require_owned(existing, ctx.comp_name, ctx.run_id, GOLDEN_TAG)
            if image_ops.image_hash(existing) == image_ops.hash_value(digest):
                print(f"  Golden {box}: image hash matches — reusing {image}")
                golden_ids[box] = target["vmid"]
                continue
            if not template_freeze.frozen_gate(
                    ctx.comp_dir, (stored.get("golden") or {}).get(box, {}).get("inputs"),
                    (ctx.golden_inputs or {}).get(box), f"golden {box}"):
                print(f"  Golden {box}: frozen — keeping the stamped image {image}")
                golden_ids[box] = target["vmid"]
                continue
            print(f"  Golden {box}: hash differs — rebuilding {image}")
            image_ops.delete_image(creds, image)
        else:
            kept = image_ops.find_kept_template_image(
                creds, ctx.comp_name, GOLDEN_TAG, digest, suffix=f"-golden-{box}-img")
            if kept is not None:
                print(f"  Golden {box}: hash matches kept {kept['name']} — adopting as {image}")
                image_ops.adopt_kept_image(
                    creds, image, kept,
                    labels={**ownership_labels(ctx.comp_name, ctx.run_id, GOLDEN_TAG,
                                               unit=target["vmid"]),
                            image_ops.HASH_LABEL: digest})
                golden_ids[box] = target["vmid"]
                continue

        image_labels = ownership_labels(ctx.comp_name, ctx.run_id, GOLDEN_TAG,
                                        unit=target["vmid"])
        if digest:
            image_labels = {**image_labels, image_ops.HASH_LABEL: digest}
        if box in (ctx.unbooted or ()):
            image_ops.create_from_image(
                creds, image, image_ops.resolve_base(creds, target["box"]["template"]),
                image_labels)
            golden_ids[box] = target["vmid"]
            print(f"  Golden {box}: unbooted (dc) — image cut straight from the base")
            continue
        built = _build_one_golden(ctx, creds, prefix, target, machine, by_box, coverage_recorder)
        image_ops.create_from_instance(creds, image, built, labels=image_labels)
        instance_ops.delete(creds, machine)
        golden_ids[box] = target["vmid"]
        print(f"  Golden {box}: image {image} ready")
    document = ctx.document()
    for box, unit in golden_ids.items():
        document.record("golden", compute.zone(), naming.image_name(prefix, "golden", box),
                        vmid=unit)
    document.save()
    return golden_ids, {0: golden_ids}


def _build_one_golden(ctx, creds, prefix, target, machine, by_box, coverage_recorder):
    from common.constants import SNAP_BASE
    from common.ssh_ops import box_ssh_retry, ssh_via_gateway, wait_for_boxes_ssh, wait_for_cloud_init
    from common.windows_ops import is_windows_template
    from guests.apt_dns_ops import fix_dns_on_boxes, prep_apt_on_boxes
    from guests.ubuntu_auth_ops import setup_ubuntu_auth
    from golden.golden_ops import windows_plan_features
    from nakonops.nakon_bundle_ops import build_nakon_bundle
    from nakonops.nakon_run_ops import run_nakon

    box = target["box"]["name"]
    identifier = target["ip"].split(".")[2]
    windows = is_windows_template(target["box"]["template"])
    info = compute.instance(creds, machine)
    if info is None:
        base = image_ops.resolve_base(creds, target["box"]["template"])
        meta = instance_ops.metadata(
            ctx.box_username, _ssh_public_key(),
            image_ops.cloud_config_user(ctx.box_username, ctx.box_password,
                                        _ssh_public_key()),
            windows_startup_ps1=windows_startup_script(
                windows_plan_features(ctx.comp_dir, box), ctx.box_password) if windows else "")
        info = instance_ops.create(
            creds, machine, image=base,
            machine=instance_ops.machine_type(target["box"]["cpu"],
                                               target["box"]["memory_mb"]),
            nics=[instance_ops.nic(naming.subnet_name(prefix, "t", identifier),
                                   target["ip"])],
            labels=ownership_labels(ctx.comp_name, ctx.run_id, "golden-build",
                                    unit=target["vmid"]),
            disk_gb=target["box"].get("disk_gb") or 0,
            meta=meta,
            network_tags=(naming.team_tag(identifier),))
        print(f"  Golden {box}: instance {machine} from {base}")
    else:
        naming.require_owned(info, ctx.comp_name, ctx.run_id, "golden-build")
        print(f"  Golden {box}: adopting the staged instance {machine} (re-planting)")
        instance_ops.start(creds, machine)
    wait_for_boxes_ssh(ctx.tf_ctx, [target], timeout=1800)
    if windows:
        windows_bootstrap(ctx, target)
    else:
        wait_for_cloud_init(ctx.tf_ctx, [target], timeout=240)
        setup_ubuntu_auth([target], ctx.tf_ctx)
        fix_dns_on_boxes([target], ctx.tf_ctx)
        prep_apt_on_boxes([target], ctx.tf_ctx)
        box_user = ctx.tf_ctx.get("box_username", "ubuntu")
        pw = ssh_via_gateway(ctx.tf_ctx, target["ip"],
                             _chpasswd_cmd(box_user, ctx.box_password),
                             timeout=120, user=box_user)
        if pw.returncode != 0:
            raise RuntimeError(f"password reset failed on golden {target['ip']}: "
                               f"{(pw.stderr or '').strip()[:120]}")
    image_ops.machine_image_mark(
        creds, naming.machine_image_name(prefix, target["vm_name"], SNAP_BASE),
        machine, ownership_labels(ctx.comp_name, ctx.run_id))

    machines = [{"name": f"{box}-golden",
                 "configurations": (by_box.get(box) or {}).get("configurations", [])}]
    result = None
    if machines[0]["configurations"]:
        bundle = build_nakon_bundle(ctx.golden_config_path)
        result = run_nakon(ctx.ssh_key, ctx.scoring_user, ctx.scoring_ip, bundle,
                           ctx.golden_config_path, only=[f"{box}-golden"],
                           timeout=2400, strict=True, jobs=ctx.nakon_jobs,
                           run_tag="golden")
        if result.failed:
            raise RuntimeError(f"golden plant for {box} had {len(result.failed)} FAILED "
                               f"step(s) — strict mode requires green")
    coverage_recorder(machines, result)
    if not windows:
        ok, err = box_ssh_retry(
            ctx.tf_ctx, target["ip"], ctx.tf_ctx.get("box_username", "ubuntu"),
            "command -v cloud-init >/dev/null 2>&1 || exit 0; "
            "sudo cloud-init clean --logs --machine-id",
            timeout=120, attempts=3, what="cloud-init clean")
        if not ok:
            raise RuntimeError(f"golden {box}: cloud-init clean failed: {err.strip()[:120]}")
    instance_ops.stop(creds, machine)
    return compute.instance(creds, machine)
