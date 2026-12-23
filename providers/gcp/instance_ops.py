from providers.gcp import compute
from providers.gcp.client import gapi

# The guest SA is only there for the Windows image's own needs: the narrowest useful OAuth scope is the default and cloud-platform is an explicit profile opt-in
DEFAULT_GUEST_SCOPE = "https://www.googleapis.com/auth/logging.write"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def guest_scopes():
    from estate import config
    raw = str(config.active().get("gcp.windows_service_account_scopes") or "").strip()
    return ([s.strip() for s in raw.split(",") if s.strip()]
            or [DEFAULT_GUEST_SCOPE])


def machine_type(cpu, memory_mb):
    return f"e2-custom-{int(cpu)}-{int(memory_mb)}"


def nic(subnet_name, ip, external=None):
    """The create order IS the guest's NIC order: mgmt first, then teams, transit, red"""
    if external == "EPHEMERAL":
        access = {"name": "External NAT", "type": "ONE_TO_ONE_NAT"}
    elif external:
        access = {"name": "External NAT", "type": "ONE_TO_ONE_NAT", "natIP": external}
    else:
        access = None
    if access is None:
        return {"subnetwork": f"regions/{compute.region()}/subnetworks/{subnet_name}",
                "networkIP": ip}
    return {"subnetwork": f"regions/{compute.region()}/subnetworks/{subnet_name}",
            "networkIP": ip, "accessConfigs": [access]}


def metadata(ssh_user=None, ssh_public_key="", cloud_config="", windows_startup_ps1=""):
    items = []
    if ssh_user and ssh_public_key:
        items.append({"key": "ssh-keys",
                      "value": f"{ssh_user}:{ssh_public_key.strip()}"})
    if cloud_config:
        items.append({"key": "user-data", "value": cloud_config})
    if windows_startup_ps1:
        items.append({"key": "windows-startup-script-ps1",
                      "value": windows_startup_ps1})
    return {"items": items} if items else {}


def create(creds, name, *, image="", machine, nics, labels, disk_gb=0,
           network_tags=(), meta=None, can_ip_forward=False, machine_image="", log=print):
    log(f"  instance  : creating {name} ({machine}, {len(nics)} NIC(s))")
    body = {
        "name": name,
        "machineType": f"zones/{compute.zone()}/machineTypes/{machine}",
        "networkInterfaces": nics,
        "labels": labels,
        "metadata": meta or {"items": []},
    }
    if machine_image:
        body["sourceMachineImage"] = machine_image
    else:
        boot_source = {"sourceImage": image,
                       **({"diskSizeGb": int(disk_gb)} if disk_gb else {}),
                       **({"labels": dict(labels)} if labels else {})}
        body["disks"] = [{"boot": True, "autoDelete": True, "type": "PERSISTENT",
                          "initializeParams": boot_source}]
    from estate import config
    windows = any(item["key"] == "windows-startup-script-ps1"
                  for item in body["metadata"].get("items", ()))
    sa = config.active().gcp.windows_service_account if windows else ""
    if sa and sa == compute.default_service_account(creds):
        raise RuntimeError(
            "gcp.windows_service_account is the project's default service account: give the "
            "guest its own identity with no project IAM roles (at most "
            "roles/logging.logWriter), or unset gcp.windows_service_account")
    if sa:
        body["serviceAccounts"] = [{"email": sa, "scopes": guest_scopes()}]
    else:
        body["serviceAccounts"] = []
    if can_ip_forward:
        # The engine is the range's router: the VPC default route's next hop must be allowed to forward, or GCP drops every forwarded packet
        body["canIpForward"] = True
    if network_tags:
        body["tags"] = {"items": list(network_tags)}
    compute.wait_op(creds, gapi(creds, "POST", f"zones/{compute.zone()}/instances", data=body),
                    timeout=1800)
    return compute.instance(creds, name)


def start(creds, name):
    info = compute.instance(creds, name)
    if info and info.get("status") != "RUNNING":
        compute.wait_op(creds, gapi(creds, "POST",
                                   f"zones/{compute.zone()}/instances/{name}/start"),
                        timeout=900)


def boot_disk(creds, name):
    info = compute.instance(creds, name) or {}
    source = next((d.get("source") for d in info.get("disks") or [] if d.get("boot")), None)
    if not source:
        raise RuntimeError(f"{name} has no boot disk to grow")
    return source


def resize_boot_disk(creds, disk_url, target_gb):
    disk = gapi(creds, "GET", disk_url)
    current = int(disk.get("sizeGb") or 0)
    if current < int(target_gb):
        compute.wait_op(creds, gapi(creds, "POST", f"{disk_url}/resize",
                                    data={"sizeGb": str(int(target_gb))}))
    return current


def stop(creds, name, timeout=900):
    info = compute.instance(creds, name)
    if info and info.get("status") != "TERMINATED":
        compute.wait_op(creds, gapi(creds, "POST",
                                   f"zones/{compute.zone()}/instances/{name}/stop"),
                        timeout=timeout)


def suspend(creds, name, timeout=900):
    info = compute.instance(creds, name)
    if not info or info.get("status") != "RUNNING":
        return False
    compute.wait_op(creds, gapi(creds, "POST",
                               f"zones/{compute.zone()}/instances/{name}/suspend"),
                    timeout=timeout)
    return True


def delete(creds, name):
    try:
        operation = gapi(creds, "DELETE", f"zones/{compute.zone()}/instances/{name}")
    except RuntimeError as e:
        if "404" in str(e):
            return False
        raise
    compute.wait_op(creds, operation, timeout=900)
    return True


def nic_macs(creds, name):
    info = compute.instance(creds, name)
    return [n.get("macAddress") or "" for n in (info.get("networkInterfaces") or [])[1:]]


def primary_nic_info(creds, name):
    info = compute.instance(creds, name)
    first = (info.get("networkInterfaces") or [{}])[0]
    external = ""
    for access in first.get("accessConfigs") or []:
        external = access.get("natIP") or ""
    return {"private": first.get("networkIP") or "", "public": external}
