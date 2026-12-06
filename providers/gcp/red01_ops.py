"""GCP red01 instance lifecycle."""

from pathlib import Path

from common import utils
from common.constants import RED_SEGMENT_GW, RED_SEGMENT_IP, RED_SEGMENT_SUBNET
from providers.gcp import compute, image_ops, instance_ops, naming, network_ops
from providers.gcp.naming import labels as ownership_labels

MGMT_RED01_IP = "10.224.0.20"
RED01_TAG = network_ops.RED01_TAG


def red01_deploy(comp_dir, **kwargs):
    from red import red01_ops
    from red.tlaloc_ops import red_disk_gb

    own = kwargs.get("ownership")
    if own is None:
        raise RuntimeError("red01_deploy needs the run's Ownership")
    creds = compute.session()
    comp = utils.competition_name(comp_dir)
    prefix = naming.prefix(comp, own.run_id)
    unit = red01_ops.red01_vmid_for(comp_dir, kwargs.get("engine_vmid"),
                                    kwargs.get("placement"))
    name = naming.instance_name(prefix, "tlaloc-red01")
    info = compute.instance(creds, name)
    if info is not None:
        if not naming.owned(info, comp, own.run_id):
            raise RuntimeError(f"red01 slot {name} is occupied by a machine that is not "
                               f"this run's (labels {info.get('labels')}) — a deploy never "
                               f"reconfigures or destroys another run's range")
        print(f"  red01      : adopting {name} (this run's)")
    else:
        pub = _pub_of(kwargs.get("ssh_key"))
        instance_ops.create(
            creds, name,
            image=image_ops.resolve_base(creds, "red01-base"),
            machine=instance_ops.machine_type(4, 8192),
            nics=[instance_ops.nic(naming.subnet_name(prefix, "mgmt"), MGMT_RED01_IP,
                                   external="EPHEMERAL"),
                  instance_ops.nic(naming.subnet_name(prefix, "red"), RED_SEGMENT_IP)],
            labels=ownership_labels(comp, own.run_id, "red01", unit=unit),
            disk_gb=int(red_disk_gb(comp_dir) or 60),
            network_tags=(RED01_TAG,),
            meta=instance_ops.metadata(red01_ops.RED_USER, pub,
                                       _red01_user_data(pub)))
        print(f"  red01      : instance {name} (mgmt via public NAT, red {RED_SEGMENT_IP})")
    primary = instance_ops.primary_nic_info(creds, name)
    if not primary["public"]:
        raise RuntimeError("red01's external IP is missing — its mgmt NIC create failed")
    red01_ops.record_identity(comp_dir, kwargs.get("placement"), vmid=unit,
                              ip=primary["public"], node=compute.zone())
    _install_red01_deps(kwargs.get("ssh_key"), primary["public"])
    return {"ok": True, "vmid": unit, "ip": primary["public"], "node": compute.zone(),
            "segment_ip": RED_SEGMENT_IP, "segment_subnet": RED_SEGMENT_SUBNET}


def _install_red01_deps(ssh_key, ip, attempts=20, timeout=1800):
    import shlex
    import time
    from red import red01_ops
    from red.tlaloc_ops import _ssh_run
    cmd = f"sudo -n bash -c {shlex.quote(red01_ops._apt_prelude())}"
    proc = None
    for _ in range(attempts):
        proc = _ssh_run(ssh_key, ip, cmd, timeout=timeout)
        if getattr(proc, "returncode", 1) == 0:
            print("  red01      : dependencies installed from the box")
            return
        time.sleep(15)
    raise RuntimeError(f"red01 at {ip} never installed its dependencies: "
                       f"{(getattr(proc, 'stderr', '') or '')[-300:]}")


def _pub_of(key):
    pub = Path(str(key) + ".pub")
    if not pub.is_file():
        raise RuntimeError(f"the SSH public key {pub} is missing — red01 cannot be built "
                           f"without the key that reaches it")
    return pub.read_text().strip()


def _red01_user_data(pub):
    return (
        "#cloud-config\n"
        "users:\n"
        "  - name: sysadmin\n"
        "    sudo: ALL=(ALL) NOPASSWD:ALL\n"
        "    shell: /bin/bash\n"
        "    ssh_authorized_keys:\n"
        f"      - {pub}\n"
        "write_files:\n"
        "  - path: /etc/netplan/70-red-segment-routes.yaml\n"
        "    permissions: '0600'\n"
        "    content: |\n"
        "      network:\n"
        "        version: 2\n"
        "        ethernets:\n"
        "          ens5:\n"
        "            optional: true\n"
        "            dhcp4: true\n"
        "            routes:\n"
        "              - to: 192.168.0.0/16\n"
        f"                via: {RED_SEGMENT_GW}\n"
        "              - to: 172.31.0.0/16\n"
        f"                via: {RED_SEGMENT_GW}\n"
        "  - path: /etc/systemd/network/10-netplan-ens5.network.d/override.conf\n"
        "    permissions: '0644'\n"
        "    content: |\n"
        "      [Link]\n"
        "      RequiredForOnline=no\n"
        "runcmd:\n"
        "  - [netplan, apply]\n"
        "  - [apt-get, update]\n"
        "  - [apt-get, install, -y, python3-paramiko, python3-requests]\n"
    )


def red01_destroy(comp_dir, **kwargs):
    from red import red01_ops
    from estate import state as estate_state

    own = kwargs.get("ownership")
    creds = compute.session()
    comp = utils.competition_name(comp_dir)
    removed_vm = False
    if own:
        mine = [i for i in compute.instances(creds)
                if i["name"].endswith("tlaloc-red01")
                and naming.owned(i, comp, own.run_id)]
        if len(mine) > 1:
            raise RuntimeError("more than one red01 carries this run's labels — refusing")
        if mine:
            instance_ops.delete(creds, mine[0]["name"])
            print(f"  red01      : destroyed {mine[0]['name']}")
            removed_vm = True
    removed = {"vm": removed_vm, "rules": False}
    if kwargs.get("engine_ip") and kwargs.get("ssh_key") and kwargs.get("engine_user"):
        removed["rules"] = red01_ops.remove_engine_rules(
            kwargs["engine_ip"], kwargs["ssh_key"], engine_user=kwargs["engine_user"]
        ).get("ok", False)
    estate_state.update(comp_dir, lambda doc: doc.data.pop("red", None))
    return removed


def red01_occupant_verdict(vmid, comp, run_id=None):
    creds = compute.session()
    mine = [i for i in compute.instances(creds)
            if i["name"].endswith("tlaloc-red01") and naming.owned(i, comp, run_id)]
    return "ours" if mine else "absent"
