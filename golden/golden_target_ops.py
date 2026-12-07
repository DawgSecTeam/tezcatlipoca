"""Golden slot arithmetic: vmids, IPs, template lookup, per-box target records."""

import json
import re

from common.constants import GOLDEN_IP_BASE
from infra.client import cluster_vms_for, proxmox_api
from multinode.placement_record import golden_vmid_for_slot
from common.utils import is_unmanaged


# Golden boxes sit just above the engine's slot; preflight gates the span for collisions with team vmid space.
def golden_vmid_for(engine_vmid, box_idx):
    return golden_vmid_for_slot(engine_vmid, 0, box_idx)


def golden_ip_for(anchor_identifier, box_idx):
    return f"192.168.{anchor_identifier}.{GOLDEN_IP_BASE + box_idx}"


def _is_template(node, vmid):
    try:
        return bool(proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/config")["data"].get("template"))
    except Exception:
        return False


def _vm_exists(node, vmid):
    vms = proxmox_api("GET", f"/nodes/{node}/qemu")["data"]
    return any(v["vmid"] == vmid for v in vms)


# The satellite's own endpoint owns its templates; a primary-side cluster query would never see them.
# Colliding names collect into a list instead of silently overwriting: a duplicate template name
# once made preflight verify one vmid while the clones took the other (109 vs 1016, 2026-11-12),
# and the goldens booted with no cloud-init drive. Resolve every read through template_vmid().
def _template_vmid_map(node):
    vms = cluster_vms_for(node)
    out = {}
    for vm in vms:
        if vm.get("node") and vm["node"] != node:
            continue
        # /cluster/resources joins tags with ';' (config GET uses ','), so split on both.
        tags = {t.strip() for t in str(vm.get("tags") or "").replace(";", ",").split(",") if t.strip()}
        if "template" in tags and vm.get("status") == "stopped":
            prev = out.get(vm["name"])
            out[vm["name"]] = vm["vmid"] if prev is None else \
                sorted({*(prev if isinstance(prev, list) else [prev]), vm["vmid"]})
    return out


def template_vmid(template_map, name):
    name = resolve_template_name(template_map, name)
    vmid = template_map.get(name)
    if isinstance(vmid, list):
        raise RuntimeError(
            f"template name '{name}' is ambiguous: vmids {vmid} are all stopped templates — "
            "rename the stale one; a clone would boot whichever ordering decides")
    return vmid


def resolve_template_name(inventory, name):
    """Resolve the two box template names that differ across Proxmox nodes."""
    if name in inventory or not name:
        return name
    base = name.removesuffix("-fix")
    if base in ("base-ubuntu24.04", "base-debian13-lite"):
        alternate = base + "-fix" if name == base else base
        if alternate in inventory:
            return alternate
    return name


def golden_source_of(config):
    """The template vmid a golden clone was stamped with, or None (never recorded)."""
    m = re.search(r"from-template=(\d+)", str((config or {}).get("description") or ""))
    return int(m.group(1)) if m else None


# A malformed domain_roles.json raises rather than reading as no-domain, which would give every
# team the same DomainSID off a booted shared golden.
def unbooted_golden_boxes(comp_dir):
    path = comp_dir / "domain_roles.json"
    if not path.exists():
        return set()
    try:
        roles = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise SystemExit(f"  ERROR: {path} is unreadable/malformed ({str(e)[:80]}) — "
                         "cannot decide which goldens must stay unbooted")
    if not isinstance(roles, dict) or not all(
            isinstance(name, str) and isinstance(role, str)
            for name, role in roles.items()):
        raise SystemExit(
            f"  ERROR: {path} must map box names to 'dc' or 'member' strings")
    bad = {name: role for name, role in roles.items() if role not in ("dc", "member")}
    if bad:
        raise SystemExit(
            f"  ERROR: {path} has invalid role value(s): "
            + ", ".join(f"{name}={role!r}" for name, role in sorted(bad.items()))
            + " (expected 'dc' or 'member')")
    names = {b["name"] for b in json.loads((comp_dir / "boxes.json").read_text())}
    unknown = [name for name in roles if name not in names]
    if unknown:
        raise SystemExit(
            f"  ERROR: {path} names box(es) absent from boxes.json: "
            + ", ".join(sorted(unknown)))
    return {name for name, role in roles.items() if role == "dc"}


# box_idx stays positional — build from the full box list, never a filtered one. Slot 0 anchors
# on team1's subnet; a satellite slot on its first local team's bridge.
def golden_targets(engine_vmid, teams, boxes, slot=0, anchor_identifier=None):
    if anchor_identifier is None:
        anchor_identifier = str(teams["team1"]["identifier"])
    return [
        {
            "box": box,
            "box_idx": box_idx,
            "vmid": golden_vmid_for_slot(engine_vmid, slot, box_idx),
            "ip": golden_ip_for(anchor_identifier, box_idx),
            "vm_name": f"golden-{box['name']}",
            "machine": f"{box['name']}-golden",
            "gateway": f"192.168.{anchor_identifier}.1",
            "bridge": f"vmbr{anchor_identifier}",
        }
        for box_idx, box in enumerate(boxes)
        if not is_unmanaged(box)  # no golden for firewall/appliance boxes; box_idx stays positional
    ]
