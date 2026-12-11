"""Images: base resolution through gcp.image_map, custom images (goldens, engine
template), and machine images (the tz restore points).

Goldens become custom images derived from each golden instance's boot disk —
the `qm template` equivalent — and every reuse/rebuild decision reads the hash
the image itself carries as a LABEL (`tezcatlipoca-m4 hash=`), node-side truth
like the PVE template description.
"""

import yaml

from providers.gcp import compute
from providers.gcp.client import gapi

HASH_LABEL = "tezcatlipoca-m4"
# GCP label values cap at 63 chars; a sha256 is 64 hex. The stamp keeps the digest's WEAKEST
# bit (the last char) dropped — both write and compare go through this, so reuse semantics
# are unchanged.
HASH_MAX = 63


def hash_value(digest):
    return str(digest)[:HASH_MAX]


def resolve_base(creds, template_name):
    """boxes.json's template name -> an absolute sourceImage URL.

    A map entry is {"project": ..., "image": "<family or concrete build name>"}.
    Stock families resolve to their newest non-deprecated image (builds move daily);
    a name ending in -v<digits> (…) `-v20261105` is a concrete build and is used as-is.
    """
    from estate import config
    entry = (config.active().get("gcp.image_map") or {}).get(template_name)
    if not entry:
        raise SystemExit(
            f"  ERROR: template {template_name!r} has no [gcp.image_map] entry — the gcp "
            f"platform cannot pick its base image. Add `{template_name} = "
            f"{{ project = \"ubuntu-os-cloud\", image = \"ubuntu-2404-lts-amd64\" }}` under "
            f"[gcp.image_map] in the profile, or deploy this competition on proxmox.")
    project, image = entry.get("project"), entry.get("image")
    if not project or not image:
        raise SystemExit(f"  ERROR: [gcp.image_map.{template_name}] needs 'project' and 'image'.")
    if image.rsplit("-", 1)[-1][:1] == "v" and image.rsplit("-", 1)[-1][1:].isdigit():
        return f"projects/{project}/global/images/{image}"
    info = compute.newest_family_image(creds, project, image)
    if info.get("status") == "DEPRECATED":
        raise SystemExit(
            f"  ERROR: image family {project}/{image} ({info.get('name')}) is DEPRECATED — pin "
            f"a live family in gcp.image_map before the goldens bake it into a range.")
    return f"projects/{project}/global/images/{info['name']}"


def cloud_config_user(username, password, public_key):
    """The PVE ciuser/cipassword/sshkeys equivalent (cloud-init on the GCE datasource)."""
    key = (public_key or "").strip()
    # Serialize a document, never interpolate: the password reaches GCE metadata as data, so
    # a newline or YAML metacharacter must stay inside its scalar instead of composing keys
    # cloud-init would execute (e.g. a top-level runcmd).
    config = {
        "users": [{
            "name": username,
            "plain_text_passwd": password,
            "lock_passwd": False,
            "sudo": "ALL=(ALL) NOPASSWD:ALL",
            "shell": "/bin/bash",
            "ssh_authorized_keys": [key],
        }],
        "ssh_pwauth": True,
    }
    return "#cloud-config\n" + yaml.safe_dump(config, sort_keys=False, default_flow_style=False)


def image_hash(info):
    """The hash label an image carries (None when it stamps none — a foreign image)."""
    return (info.get("labels") or {}).get(HASH_LABEL)


def find_kept_template_image(creds, comp_name, role, expected_hash, suffix=""):
    """A hash-matching template image kept by a prior `--teams-only` run of this competition."""
    from common.constants import comp_slug
    from providers.gcp.naming import LABEL_COMP, LABEL_ROLE, LABEL_RUN, owned
    if not expected_hash:
        return None
    wanted = hash_value(expected_hash)
    for info in compute.images(creds, [(LABEL_COMP, comp_slug(comp_name)), (LABEL_ROLE, role)]):
        run = (info.get("labels") or {}).get(LABEL_RUN)
        if not owned(info, comp_name, run, role):
            continue
        if suffix and not str(info.get("name") or "").endswith(suffix):
            continue
        if image_hash(info) == wanted and info.get("status") in (None, "READY"):
            return info
    return None


def adopt_kept_image(creds, target_name, candidate, labels, log=print):
    """Copy a kept image into this run's ownership."""
    cand_name = candidate["name"]
    return create_from_image(
        creds, target_name,
        f"projects/{creds['project_id']}/global/images/{cand_name}",
        labels, log=log)


def create_from_instance(creds, name, instance_info, labels, family=None, log=print):
    """A stopped instance's boot disk becomes a custom image (goldens, engine template).

    The hash label is clamped to GCP's 63-char value cap here — a caller passing the raw
    64-char digest survives instead of failing the create after a 20-minute build.
    """
    source = next(d["source"] for d in instance_info.get("disks", []) if d.get("boot"))
    labels = dict(labels)
    if HASH_LABEL in labels:
        labels[HASH_LABEL] = hash_value(labels[HASH_LABEL])
    if len(name) > 63:
        raise SystemExit(f"  ERROR: image name {name!r} exceeds GCP's 63-char limit")
    body = {"name": name, "sourceDisk": source, "labels": labels}
    if family:
        body["family"] = family
    log(f"  image     : creating {name}")
    compute.wait_op(creds, gapi(creds, "POST", "global/images", data=body), timeout=3600)
    return compute.image(creds, name)


def create_from_image(creds, name, source_image, labels, log=print):
    """An image cut from another image without booting anything — the unbooted (dc)
    golden: the sysprepped base verbatim, so every clone specializes its own SID."""
    labels = dict(labels)
    if HASH_LABEL in labels:
        labels[HASH_LABEL] = hash_value(labels[HASH_LABEL])
    if len(name) > 63:
        raise SystemExit(f"  ERROR: image name {name!r} exceeds GCP's 63-char limit")
    log(f"  image     : creating {name} (from image)")
    compute.wait_op(creds, gapi(creds, "POST", "global/images", data={
        "name": name, "sourceImage": source_image, "labels": labels}), timeout=3600)
    return compute.image(creds, name)


def delete_image(creds, name):
    try:
        operation = gapi(creds, "DELETE", f"global/images/{name}")
    except RuntimeError as e:
        if "404" in str(e):
            return False
        raise
    compute.wait_op(creds, operation)
    return True


def machine_image_mark(creds, name, instance_name, labels, log=print):
    """The tz-base/tz-ready point: a machine image (config + disks) of the stopped instance.

    Machine images are GLOBAL: the body references the zonal source, but the collection
    lives under global/machineImages — the regional path is a frontend 404 (live-probed).
    """
    log(f"  snapshot  : {name}")
    existing = compute.machine_image(creds, name)
    if existing is not None:
        from providers.gcp import naming
        naming.require_owned(existing, labels[naming.LABEL_COMP], labels[naming.LABEL_RUN])
        # Refresh pre-plant mark on re-plant; GCE refuses duplicate machine image names (409).
        delete_machine_image(creds, name)
    compute.wait_op(creds, gapi(creds, "POST", "global/machineImages", data={
        "name": name,
        "sourceInstance": f"zones/{compute.zone()}/instances/{instance_name}",
        "labels": labels}), timeout=3600)
    return name


def list_marks(creds, labels, *, ready_only=False):
    return {mi["name"] for mi in compute.machine_images(creds, list(labels.items()))
            if all((mi.get("labels") or {}).get(k) == v for k, v in labels.items())
            and (not ready_only or mi.get("status") == "READY")}


def delete_machine_image(creds, name):
    # gapi prepends the project root: a projects/-prefixed path doubled it, the 404
    # read as "already gone" through delete_op's tolerance, and nothing was deleted.
    return compute.delete_op(creds, f"global/machineImages/{name}")
