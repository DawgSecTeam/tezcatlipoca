"""GCP estate teardown, leftover sweep, and post-teardown verification."""

from concurrent.futures import ThreadPoolExecutor

from common.constants import GOLDEN_TAG
from providers.gcp import compute, image_ops, instance_ops, naming, network_ops
from providers.gcp.naming import labels as ownership_labels


def _par_map(fn, items, max_workers=8):
    if len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
        return list(pool.map(fn, items))


def destroy_estate(document, *, full=True, nodes=None, keep_red=False, log=print):
    creds = compute.session()
    identity = document.data.get("identity") or {}
    comp = identity.get("comp_name") or ""
    run_id = identity.get("run_id") or ""
    if not comp or not naming.run_hex(run_id):
        raise RuntimeError("GCP teardown requires a competition and a valid run ID")
    prefix = naming.prefix(comp, run_id)
    destroyed, refused, skipped, kept = [], [], [], []
    if keep_red:
        refused.append({
            "entry": {"kind": "red01", "name": "red01"},
            "reason": "--keep-red is incompatible with GCP VPC teardown (red01 is attached to the per-run VPC)",
        })
        return {"destroyed": destroyed, "skipped": skipped, "refused": refused, "kept": kept}

    for kind, role in (("team_box", None), ("jump", None), ("engine", None),
                       ("golden", GOLDEN_TAG), ("engine_template", "engine-template")):
        rows = list(document.resources(kind))
        if kind in ("golden", "engine_template") and not full:
            for row in rows:
                kept.append({**row, "reason": "--teams-only: templates stay"})
                log(f"  kept {kind} {row['name']} (--teams-only: templates stay)")
            continue

        def _delete_row(row):
            name = row["name"]
            if kind in ("golden", "engine_template"):
                info = compute.image(creds, name)
                if info is None:
                    return ("absent", row, None)
                if not naming.owned(info, comp, run_id, role or naming._ALL):
                    return ("refused", row, f"{name} is not this run's (labels {info.get('labels')})")
                image_ops.delete_image(creds, name)
            else:
                info = compute.instance(creds, name)
                if info is None:
                    return ("absent", row, None)
                if not naming.owned(info, comp, run_id):
                    return ("refused", row, f"{name} is not this run's (labels {info.get('labels')})")
                instance_ops.delete(creds, name)
            return ("destroyed", row, None)

        for status, row, reason in _par_map(_delete_row, rows):
            if status == "absent":
                document.forget(kind, name=row["name"], vmid=row.get("vmid"))
            elif status == "refused":
                refused.append({"entry": dict(row), "reason": reason})
            else:
                document.forget(kind, name=row["name"], vmid=row.get("vmid"))
                destroyed.append(dict(row))
                log(f"  destroyed {kind} {row['name']}")

    swept_instances = [i for i in compute.instances(creds) if naming.owned(i, comp, run_id)]

    def _sweep_inst(info):
        instance_ops.delete(creds, info["name"])
        log(f"  swept instance {info['name']} (label net)")

    _par_map(_sweep_inst, swept_instances)

    images = [i for i in compute.images(creds) if naming.owned(i, comp, run_id)
              and (full or i["labels"].get(naming.LABEL_ROLE) not in (GOLDEN_TAG, "engine-template"))]

    def _sweep_img(info):
        image_ops.delete_image(creds, info["name"])
        log(f"  swept image {info['name']} (label net)")

    _par_map(_sweep_img, images)

    marks = list(image_ops.list_marks(creds, ownership_labels(comp, run_id)))

    def _del_mark(mark):
        image_ops.delete_machine_image(creds, mark)
        log(f"  destroyed machine image {mark}")

    _par_map(_del_mark, marks)

    for disk in compute.disks(creds):
        if naming.owned(disk, comp, run_id) and not disk.get("users"):
            compute.delete_op(creds, disk["selfLink"])
            log(f"  destroyed orphan disk {disk['name']}")

    recorded_nets = {row["name"] for row in document.resources("network")}
    for row in list(document.resources("network")):
        if row["name"] != prefix:
            refused.append({"entry": dict(row), "reason": f"expected this run's VPC {prefix}"})
            continue
        if network_ops.delete_network(creds, prefix, run_id=run_id, recorded=True, log=log):
            destroyed.append(dict(row))
        document.forget("network", name=row["name"])
    if prefix not in recorded_nets:
        if network_ops.delete_network(creds, prefix, run_id=run_id, log=log):
            destroyed.append({"kind": "network", "node": "", "name": prefix})
    for row in list(document.resources("subnet")):
        document.forget("subnet", name=row["name"])
    document.save()
    return {"destroyed": destroyed, "skipped": skipped, "refused": refused, "kept": kept}


def sweep_tagged_leftovers(nodes, ownership, keep_templates=False, keep_red=False):
    """The label-scope net: instances carrying the FULL ownership set a crash left unrecorded."""
    creds = compute.session()
    ours = [i for i in compute.instances(creds)
            if naming.owned(i, ownership.comp, ownership.run_id)]
    if not ours:
        return []
    print(f"  Leftover sweep: {len(ours)} instance(s) carrying this run's labels")
    for info in ours:
        role = (info.get("labels") or {}).get(naming.LABEL_ROLE)
        if keep_red and role == "red01":
            continue
        instance_ops.delete(creds, info["name"])
        print(f"    swept {info['name']}")
    return []


def standing_owned(comp_name, run_id, full=True):
    """Post-teardown proof for a gcp run: what still carries its ownership labels."""
    creds = compute.session()
    problems = []

    def _kept(info):
        return not full and (info.get("labels") or {}).get(
            naming.LABEL_ROLE) in (GOLDEN_TAG, "engine-template")

    for info in compute.instances(creds):
        if naming.owned(info, comp_name, run_id):
            problems.append(f"instance {info['name']} still carries this run's labels")
    for info in compute.images(creds):
        if naming.owned(info, comp_name, run_id) and not _kept(info):
            problems.append(f"image {info['name']} still carries this run's labels")
    for info in compute.machine_images(creds):
        if naming.owned(info, comp_name, run_id):
            problems.append(f"machine image {info['name']} still carries this run's labels")
    prefix = naming.prefix(comp_name, run_id)
    for disk in compute.disks(creds):
        if naming.owned(disk, comp_name, run_id):
            problems.append(f"disk {disk['name']} still carries this run's labels")
        elif disk["name"].startswith(f"{prefix}-"):
            problems.append(f"disk {disk['name']} matches this run's prefix but lacks ownership labels")
    if compute.network(creds, prefix) is not None:
        problems.append(f"network {prefix} still stands")
    from providers.gcp.client import gapi_all
    for kind, path in (("router", f"regions/{compute.region()}/routers"),
                       ("subnet", f"regions/{compute.region()}/subnetworks"),
                       ("address", f"regions/{compute.region()}/addresses"),
                       ("firewall", "global/firewalls"),
                       ("route", "global/routes")):
        for item in gapi_all(creds, path):
            if str(item.get("name") or "").startswith(f"{prefix}-"):
                problems.append(f"{kind} {item['name']} still stands")
    return problems


def pre_stop_boxes(teams, boxes, default_node, team_nodes=None, ownership=None):
    return None
