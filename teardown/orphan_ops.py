"""Reclaim an orphaned run: the VMs a discarded comp dir left behind."""

import os

import requests

from common.constants import comp_tag
from infra.client import destroy_bridge_if_exists, node_bridges, proxmox_api
from infra.ownership import (Ownership, Refusal, bridge_owned_by, destroy_vm_if_exists,
                             parse_vm_tags)

TEMPLATE_ROLES = ("tezcatlipoca-golden", "engine-template")
RETIRE_PATH = "/api/ranges/retire"


def refuse_when_state_exists(comp, run_tag):
# orphan mode is for a run whose comp dir is gone; a dir that still holds the run id — in ANY
# comps root this checkout can see, not only the invoking one — is the sanctioned path
    from common.comp_paths import visible_comps_roots
    from estate import state as estate_state
    for root in visible_comps_roots():
        for candidate in sorted(root.iterdir()):
            if not candidate.is_dir():
                continue
            if (estate_state.read_flat(candidate) or {}).get("run_id") == run_tag:
                raise Refusal(
                    saw=f"{candidate} (comps root {root}) holds state for {run_tag}",
                    expected="a run whose comp dir no longer exists",
                    remedy=f"teardown the range from its own state: "
                           f"destroy-competition.py --comp-dir {candidate} --yes")


def refuse_frozen_reclaim(comp, run_tag, *, allow_templates=False, end_of_competition=False):
# A FROZEN record survives only in a state document: find one anywhere visible and refuse an
# orphan reclaim of it — the templates it protects are the verified artifacts the event runs on.
    if end_of_competition:
        return
    from common.comp_paths import visible_comps_roots
    from engine.template_freeze import frozen_state
    from estate import state as estate_state
    for root in visible_comps_roots():
        for candidate in sorted(root.iterdir()):
            if not candidate.is_dir():
                continue
            flat = estate_state.read_flat(candidate) or {}
            if not flat:
                continue
            frozen = frozen_state(candidate)
            if not frozen:
                continue
            name = flat.get("comp_name") or candidate.name
            same_run = flat.get("run_id") == run_tag
            # a frozen record is competition-wide, never run-scoped: it has no run id itself,
            # so destroying this competition's templates on behalf of any run would cross it
            if not (same_run or (allow_templates and name == comp)):
                continue
            raise Refusal(
                saw=f"{candidate} (comps root {root}) holds a FROZEN record "
                    f"(frozen_at {frozen.get('frozen_at')}) for competition '{comp}' "
                    f"and run {run_tag}",
                expected="--end-of-competition intent before an orphan reclaim of a "
                         "frozen competition",
                remedy="re-run with --end-of-competition if the event is genuinely over",
                detail=f"'{comp}' is FROZEN: {candidate} (under comps root {root}) records "
                       f"frozen_at {frozen.get('frozen_at')}. An orphan reclaim of this run "
                       f"would destroy estate the freeze exists to protect. Re-run with "
                       f"--end-of-competition if the event is genuinely over.")


def dashboard_handoff():
# Dashboard address + bearer, inherited from the parent; a manual host has none and that must not fail the reclaim.
    # Deliberately NO .env fallback: a stray file would let a reclaim retire a range on
    # whatever dashboard it names. The handoff exists only in the parent's environment.
    host = os.environ.get("TEZ_DASHBOARD_HOST", "")
    # The service BINDS 0.0.0.0, which is a wildcard, not a connect address.
    host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    tokens = os.environ.get("TEZ_DASHBOARD_TOKENS", "")
    token = next((p.split("=", 1)[1].strip() for p in tokens.split(",") if "=" in p), "")
    if not (host and token):
        return "", ""
    return f"http://{host}:{os.environ.get('TEZ_DASHBOARD_PORT') or 8787}", token


def _retire_call(run_tag):
    return ("    curl -fsS -X POST http://<dashboard-host>:<port>/api/ranges/retire "
            "-H 'Authorization: Bearer <token>' -H 'Content-Type: application/json' "
            f"-d '{{\"run\": \"{run_tag}\", \"by\": \"orphan reclaim\"}}'")


def retire_range(run_tag, *, log=print):
# A reclaim is not a run, so the dashboard store is only updated here; reporting must never fail the reclaim.
    base, token = dashboard_handoff()
    if not (base and token):
        log("  dashboard    : no handoff (TEZ_DASHBOARD_HOST/TEZ_DASHBOARD_TOKENS) — the board "
            "still reads this range as live; retire it with:")
        log(_retire_call(run_tag))
        return None
    try:
        resp = requests.request("POST", base + RETIRE_PATH,
                                json={"run": run_tag, "by": "orphan reclaim"},
                                headers={"Authorization": f"Bearer {token}"}, timeout=15)
    except requests.RequestException as exc:
        log(f"  dashboard    : unreachable ({exc}) — the board was NOT updated; retire it with:")
        log(_retire_call(run_tag))
        return None
    if resp.status_code != 200:
        try:
            detail = str(resp.json().get("detail", "")).strip()
        except ValueError:
            detail = resp.text.strip()
        log(f"  dashboard    : refused ({resp.status_code}) {detail} — the board was NOT updated")
        return None
    view = resp.json()
    log(f"  dashboard    : retired {view.get('key')} (state {view.get('state')})")
    return view


def reclaim(comp, run_tag, *, node, nodes=None, allow_templates=False,
            end_of_competition=False, log=print):
# Destroys VMs carrying {tezcatlipoca, comp-<comp>, <run_tag>}; `remaining` non-empty means the reclaim did not finish.
    refuse_frozen_reclaim(comp, run_tag, allow_templates=allow_templates,
                          end_of_competition=end_of_competition)
    ownership = Ownership(comp, run_tag)
    nodes = list(dict.fromkeys([node, *(nodes or [])]))
    vms = []
    for n in nodes:
        try:
            vms += [dict(v, _node=n) for v in proxmox_api("GET", f"/nodes/{n}/qemu")["data"]]
        except Exception as e:                               # noqa: BLE001 - reported below
            log(f"  WARNING: could not list VMs on {n}: {e}")
    destroyed, kept, notes = [], [], []
    # Non-templates FIRST: a linked clone's base volume still in use makes the template's
    # destroy fail, and vmid order puts a golden (1xxx) before its team boxes (12xx+).
    ordered = sorted(vms, key=lambda v: (bool(parse_vm_tags(v.get("tags")) & set(TEMPLATE_ROLES)),
                                         v["vmid"]))
    for vm in ordered:
        tags = parse_vm_tags(vm.get("tags"))
        if comp_tag(comp) in tags and not ownership.tags <= tags:
            others = sorted(t for t in tags if t.startswith("run-"))
            notes.append(f"vmid {vm['vmid']} ({vm.get('name')}) is comp-{comp} but carries "
                         f"{', '.join(others) or 'no run tag'}, not {run_tag} — not touched")
            continue
        if not ownership.tags <= tags:
            continue
        role = tags & set(TEMPLATE_ROLES)
        if role and not allow_templates:
            kept.append({"vmid": vm["vmid"], "name": vm.get("name"), "role": sorted(role)})
            continue
        log(f"  vmid {vm['vmid']} ({vm.get('name')}) — "
            f"{'+'.join(sorted(role)) or 'plain vm'}")
        destroy_vm_if_exists(vm["_node"], vm["vmid"],
                             expect_tags=ownership.with_role(*role).tags, require_owned=True)
        destroyed.append({"vmid": vm["vmid"], "name": vm.get("name"),
                          "role": "+".join(sorted(role)) or "vm"})
    # Bridges carry no tags, so their comment is the whole proof: only this run's come out.
    bridges = []
    for n in nodes:
        for iface, comment in node_bridges(n).items():
            if not iface.startswith("vmbr"):
                continue
            if bridge_owned_by(comment, comp, run_tag):
                log(f"  bridge {iface} on {n} ({comment})")
                if destroy_bridge_if_exists(n, iface):
                    bridges.append(iface)
            elif "comp-" in comment or "tezcatlipoca" in comment:
                notes.append(f"bridge {iface} on {n} is another run's ({comment}) — not touched")
            elif iface != "vmbr0" and iface[4:].isdigit():
                notes.append(f"bridge {iface} on {n} carries no ownership comment — not touched")
    remaining = []
    for n in nodes:
        try:
            remaining += [v["vmid"] for v in proxmox_api("GET", f"/nodes/{n}/qemu")["data"]
                          if v["vmid"] in {d["vmid"] for d in destroyed}]
        except Exception:                                    # noqa: BLE001 - already warned
            pass
    # A leftover means the reclaim did not finish, so the range still exists and must stay live.
    if not remaining:
        retire_range(run_tag, log=log)
    return {"destroyed": destroyed, "kept_templates": kept, "notes": notes,
            "bridges": bridges, "remaining": remaining, "scanned": len(vms),
            "nodes": nodes}


def reclaim_gcp(comp, run_tag, *, allow_templates=False, end_of_competition=False, log=print):
    """Reclaim an orphaned GCP run by label/prefix proof (`tz-comp`, `tz-run`)."""
    refuse_frozen_reclaim(comp, run_tag, allow_templates=allow_templates,
                          end_of_competition=end_of_competition)
    from common.constants import GOLDEN_TAG
    from providers.gcp import compute, image_ops, instance_ops, naming, network_ops, pipeline
    if not naming.run_hex(run_tag):
        raise RuntimeError("GCP orphan reclaim requires a valid run ID")
    creds = compute.session()
    prefix = naming.prefix(comp, run_tag)
    destroyed, kept, notes = [], [], []
    instances = list(compute.instances(creds))
    images = list(compute.images(creds))
    marks = list(compute.machine_images(creds))
    scanned = len(instances) + len(images) + len(marks)

    for info in instances:
        if not naming.owned(info, comp, run_tag):
            continue
        role = (info.get("labels") or {}).get(naming.LABEL_ROLE) or "instance"
        instance_ops.delete(creds, info["name"])
        destroyed.append({"name": info["name"], "role": role})
        log(f"  destroyed instance {info['name']} ({role})")

    for info in marks:
        if not naming.owned(info, comp, run_tag):
            continue
        image_ops.delete_machine_image(creds, info["name"])
        destroyed.append({"name": info["name"], "role": "machine-image"})
        log(f"  destroyed machine image {info['name']}")

    for info in images:
        if not naming.owned(info, comp, run_tag):
            continue
        role = (info.get("labels") or {}).get(naming.LABEL_ROLE) or "image"
        if role in (GOLDEN_TAG, "engine-template") and not allow_templates:
            kept.append({"name": info["name"], "role": role})
            continue
        image_ops.delete_image(creds, info["name"])
        destroyed.append({"name": info["name"], "role": role})
        log(f"  destroyed image {info['name']} ({role})")

    for disk in compute.disks(creds):
        if naming.owned(disk, comp, run_tag) and not disk.get("users"):
            compute.delete_op(creds, disk["selfLink"])
            destroyed.append({"name": disk["name"], "role": "disk"})
            log(f"  destroyed orphan disk {disk['name']}")

    if network_ops.delete_network(creds, prefix, run_id=run_tag, log=log):
        destroyed.append({"name": prefix, "role": "network"})

    remaining = pipeline.standing_owned(comp, run_tag, full=allow_templates)
    if not remaining:
        retire_range(run_tag, log=log)
    return {"destroyed": destroyed, "kept_templates": kept, "notes": notes,
            "remaining": remaining, "scanned": scanned, "zone": compute.zone()}
