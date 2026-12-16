"""Base images: import a stock cloud image into this node's base-template slot.

The portable alternative to a hand-built base template. The profile names the image URL,
its identity (sha256) and the node-local vmid slot it occupies; phase 1 imports it when the
slot is empty. Nothing about the image is estate-specific, so a fresh node needs only the
API token and a datastore.

A base image carries no comp/run tag, so no destroy path can reclaim it (every
destroy-shaped API demands the deploy's full ownership set) — that is the blast-radius
rail, not an oversight: reclaiming one is a deliberate operator action.
"""

import os
import subprocess

import requests

from estate import config
from infra.client import proxmox_api, wait_for_proxmox_task
from infra.lifecycle import start_vm, stop_vm

BASES_TAG = "tezcatlipoca-base"
# The extensions `download-url` accepts for content=import (probed on PVE 9.2: .img is refused).
IMPORT_EXTENSIONS = ("qcow2", "raw", "vmdk", "ova")
SEAL_TIMEOUT = 900
# Waits out the image's first boot (cloud-init + unattended-upgrades) before apt is touched.
SETTLE_GATE = ("sudo timeout 900 cloud-init status --wait >/dev/null 2>&1 || true; "
               "for i in $(seq 1 120); do "
               "sudo fuser /var/lib/dpkg/lock-frontend /var/lib/apt/lists/lock >/dev/null 2>&1 "
               "|| exit 0; sleep 5; done; echo 'apt lock never freed'; exit 1")


def entries():
    return config.active().get("proxmox.image_map") or {}


def spec(name):
    """The image-map entry for a box template name, validated, or None when unmapped."""
    entry = entries().get(name)
    if entry is None:
        return None
    if not entry.get("url") or not entry.get("vmid"):
        raise SystemExit(f"  ERROR: [proxmox.image_map.{name}] needs 'url' and 'vmid'.")
    return entry


def stamp(name, entry):
    return (f"tezcatlipoca-base name={name} url={entry['url']} "
            f"sha256={entry.get('checksum') or 'unpinned'}")


def slot_state(node, name, entry):
    """('ready'|'stale'|'drift'|'absent', vmid) for this image's slot on this node.

    ready  — a template this pipeline imported from this exact entry.
    stale  — a template it imported from a DIFFERENT entry (the pin moved): refusing names the
             drift, because a base other ranges clone from is not this deploy's to replace.
    drift  — the slot holds anything else (a hand-built template, a live VM).
    absent — nothing there.
    """
    vmid = int(entry["vmid"])
    try:
        cfg = proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/config")["data"]
    except requests.exceptions.HTTPError as e:
        # An empty slot answers 500 'configuration file ... does not exist' (the pattern
        # infra/ownership._vm_config_or_none documents); anything else must fail loudly,
        # or a permission error would look like an empty slot and trigger an import.
        if "does not exist" in (getattr(e.response, "text", "") or ""):
            return "absent", vmid
        raise
    if cfg.get("template") and BASES_TAG in _tags(cfg):
        return ("ready" if stamp(name, entry) in str(cfg.get("description") or "")
                else "stale"), vmid
    return "drift", vmid


def _tags(cfg):
    return {t.strip() for t in str(cfg.get("tags") or "").replace(";", ",").split(",") if t.strip()}


def tagged_vmid(node, name):
    """The vmid of the clone-usable template for this name on this node, or None."""
    from golden.golden_target_ops import _template_vmid_map, resolve_template_name, template_vmid
    inventory = _template_vmid_map(node)
    if resolve_template_name(inventory, name) not in inventory:
        return None
    return template_vmid(inventory, name)


def needed(ctx):
    """The (node, image name) pairs this run must have before it clones anything."""
    pairs = set()
    engine_base = int(config.active().proxmox.template_vm_id or 0)
    engine_node = config.active().proxmox.node
    if ctx.placement:
        from multinode.placement_record import engine_record
        engine_node = engine_record(ctx.placement).node
        engine_base = int(engine_record(ctx.placement).engine_base_vmid or engine_base)
    for name, entry in entries().items():
        if int(entry.get("vmid") or 0) == engine_base:
            pairs.add((engine_node, name))
    for target in getattr(ctx, "all_targets", []) or []:
        box = target.get("box") or {}
        if box.get("unmanaged") or box.get("template") not in entries():
            continue
        pairs.add((target["node"], box["template"]))
    return pairs


def ensure_base_images(ctx):
    """Import every mapped base image this run needs and the node does not carry yet."""
    for node, name in sorted(needed(ctx)):
        entry = entries()[name]
        state, vmid = slot_state(node, name, entry)
        if state == "ready":
            print(f"  Base image '{name}' on {node} (vmid {vmid}, pinned bytes)")
            continue
        if state == "stale":
            raise SystemExit(
                f"  ERROR: vmid {vmid} on {node} holds base image '{name}' from a different "
                f"pinned input than [proxmox.image_map.{name}] names. Moving that pin is an "
                f"operator action, not a deploy's: reclaim the slot deliberately (its goldens "
                f"clone from it), or point the entry at a free vmid.")
        # A tagged template by this name is the estate's own base: the image_map entry is the
        # fallback for a node that has none, and the clone path resolves by name either way.
        existing = tagged_vmid(node, name)
        if existing is not None:
            print(f"  Base image '{name}': using the node's own template (vmid {existing}); "
                  f"[proxmox.image_map.{name}] is unused on {node}")
            continue
        if state == "drift":
            raise SystemExit(
                f"  ERROR: vmid {vmid} on {node} holds something that is not base image "
                f"'{name}' and is not a clone-usable template. Point "
                f"[proxmox.image_map.{name}] at a free vmid.")
        import_base(node, name, entry)


def import_base(node, name, entry):
    vmid = int(entry["vmid"])
    store = entry.get("import_store") or import_store(node)
    volid = download(node, entry, store)
    target_store = vm_store()
    iface = entry.get("disk_iface") or "scsi0"
    print(f"  Importing '{name}' on {node}: {entry['url']} -> vmid {vmid}")
    data = {
        "vmid": vmid,
        # Exactly the boxes.json template name: every resolver in the pipeline is keyed on it.
        "name": name,
        "ostype": entry.get("ostype") or "l26",
        "cores": 2,
        "memory": 2048,
        "agent": 1,
        "scsihw": "virtio-scsi-single",
        "serial0": "socket",
        iface: f"{target_store}:0,import-from={volid}",
        "ide2": f"{target_store}:cloudinit",
        # `template` is what every clone-path resolver filters on (golden_ops, infra/resources,
        # the box picker): an imported base that carried only its own tag would import and then
        # be invisible to the deploy that asked for it.
        "tags": f"{BASES_TAG},template",
        "description": stamp(name, entry),
    }
    upid = proxmox_api("POST", f"/nodes/{node}/qemu", data=data)["data"]
    wait_for_proxmox_task(node, upid, timeout=1800)
    seal = entry.get("seal")
    if seal:
        seal_image(node, vmid, seal)
    else:
        # Never booted, so its cloud-init state is still the vendor's pristine one. That is the
        # whole reason this path is safe: no `cloud-init clean` hazard to forget.
        print(f"    '{name}' imported unbooted (add [proxmox.image_map.{name}.seal] to install "
              f"a guest agent / apply family fixups)")
    upid = proxmox_api("POST", f"/nodes/{node}/qemu/{vmid}/template")["data"]
    wait_for_proxmox_task(node, upid, timeout=900)
    print(f"  Base image '{name}' is now a template on {node} (vmid {vmid})")


def import_store(node):
    """The node's store that accepts `import` content — where a downloaded image lands."""
    for store in proxmox_api("GET", f"/nodes/{node}/storage")["data"]:
        if "import" in str(store.get("content") or "").split(","):
            return store["storage"]
    raise SystemExit(
        f"  ERROR: no store on {node} accepts 'import' content, so a stock image cannot be "
        f"downloaded. Add it to the datastore's content (or set "
        f"[proxmox.image_map.<name>.import_store] to a store that has it).")


def vm_store():
    # Multi-node caveat: a satellite's node record carries its own datastore; the import tier
    # currently uses the global one, so image_map imports are engine-node-only (documented).
    if config.active().proxmox.datastore:
        return config.active().proxmox.datastore
    raise SystemExit("  ERROR: proxmox.datastore is unset — nowhere to put the imported disk.")


def import_filename(url):
    """A filename PVE accepts for `content=import`, derived from the URL.

    Vendor cloud images ship as `.img`, which `download-url` refuses ("invalid filename or
    wrong extension") — the file is a qcow2 regardless, so it is named as one. `import-from`
    also refuses an `iso`-content volume outright ("needs to be 'images' or 'import'"), so
    downloading as an ISO and importing that is not an alternative.
    """
    base = os.path.basename(url.split("?")[0]) or "image"
    stem, _, ext = base.rpartition(".")
    return base if ext.lower() in IMPORT_EXTENSIONS else f"{stem or base}.qcow2"


def download(node, entry, store):
    """Fetch the image to the node, verified, and return its volume id."""
    filename = entry.get("filename") or import_filename(entry["url"])
    data = {"content": "import", "url": entry["url"], "filename": filename}
    if entry.get("checksum"):
        data["checksum"] = entry["checksum"]
        data["checksum-algorithm"] = "sha256"
    else:
        print(f"    WARNING: '{entry['url']}' has no checksum — the imported bytes are "
              f"unpinned, and the golden hash cannot see upstream drift")
    upid = proxmox_api("POST", f"/nodes/{node}/storage/{store}/download-url", data=data)["data"]
    wait_for_proxmox_task(node, upid, timeout=3600)
    volid = f"{store}:import/{filename}"
    if not any(v.get("volid") == volid
               for v in proxmox_api("GET", f"/nodes/{node}/storage/{store}/content",
                                    params={"content": "import"})["data"]):
        raise SystemExit(f"  ERROR: {volid} is not on {node} after the download reported success.")
    return volid


def seal_image(node, vmid, seal):
    """Boot once, log in with the deploy key, run the pinned seal commands, reset cloud-init.

    Sealing is what a hand-built base template does by hand: install the guest agent, apply
    family fixups (Fedora SELinux, Alpine's missing packages), and reset cloud-init so clones
    re-initialize instead of looking like the same instance rebooting.
    """
    ip = seal.get("ip")
    if not ip:
        raise SystemExit(f"  ERROR: [proxmox.image_map.<name>.seal] needs 'ip' (a free "
                         f"address the image can boot on with egress for apt/dnf).")
    bridge = seal.get("bridge") or config.active().proxmox.mgmt_bridge
    proxmox_api("PUT", f"/nodes/{node}/qemu/{vmid}/config", data={
        "ciuser": seal.get("user") or "ubuntu",
        "sshkeys": _quoted_key(),
        "ipconfig0": f"ip={ip}/24" + (f",gw={seal['gw']}" if seal.get("gw") else ""),
        "net0": f"virtio,bridge={bridge}",
    })
    start_vm(node, vmid)
    from common.ssh_ops import forget_engine_host_key, wait_for_ssh
    # The seal IP is reused by the next import (and by the last seal boot), so its stale key is
    # a hard "REMOTE HOST IDENTIFICATION HAS CHANGED" that reads as an unreachable box forever.
    forget_engine_host_key(ip)
    user = seal.get("user") or "ubuntu"
    if not wait_for_ssh(config.active().ssh.private_key_path, user, ip, timeout=SEAL_TIMEOUT):
        raise RuntimeError(f"base image vmid {vmid} never accepted SSH at {ip} — the seal "
                           f"boot has no network or no cloud-init")
    # The image's OWN first boot is still installing packages when SSH appears: running apt
    # here without waiting loses the lock race and leaves cloud-init in `error` (seen live:
    # "TimeoutError: Could not get APT lock"). One guest-side gate, not two processes racing.
    _ssh(ip, user, SETTLE_GATE)
    for command in seal.get("commands") or []:
        _ssh(ip, user, command)
    _ssh(ip, user, "sudo cloud-init clean --logs --seed")
    stop_vm(node, vmid)
    # The seal boot's identity is not part of the image: every clone sets its own.
    proxmox_api("PUT", f"/nodes/{node}/qemu/{vmid}/config",
                data={"delete": "ciuser,sshkeys,ipconfig0,net0"})


def _quoted_key():
    from common.ssh_ops import quote_sshkeys
    return quote_sshkeys(config.active().ssh.public_key)


def _ssh(host, user, command, timeout=SEAL_TIMEOUT):
    argv = ["ssh", "-i", config.active().ssh.private_key_path,
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={_known_hosts()}",
            "-o", "BatchMode=yes", f"{user}@{host}", command]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"seal step failed on {host}: {command[:80]} -> "
                           f"{(result.stderr or result.stdout or '').strip()[:200]}")
    return result.stdout


def _known_hosts():
    from common.ssh_ops import DEFAULT_KNOWN_HOSTS
    return DEFAULT_KNOWN_HOSTS


def split_missing(boxes, tagged):
    """Box template names absent from this node, split into (will-import, unmapped).

    The preflight runs this before any mutation: an unmapped name is the old refusal, a
    mapped one is a scheduled import phase 1 will perform.
    """
    from golden.golden_target_ops import resolve_template_name
    absent = {b["template"] for b in boxes
              if b.get("template") and resolve_template_name(tagged, b["template"]) not in tagged}
    return sorted(n for n in absent if spec(n)), sorted(n for n in absent if spec(n) is None)
