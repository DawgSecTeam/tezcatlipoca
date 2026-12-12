"""red01: the red team's VM — clone, network identity, engine rules and teardown."""

import base64
import subprocess
from pathlib import Path

from common.constants import (GOLDEN_VMID_OFFSET, MAX_BOXES_PER_TEAM, RED_SEGMENT_GW,
                              RED_SEGMENT_IP, RED_SEGMENT_SUBNET, SSH_KEEPALIVE)
from common.ssh_ops import quote_sshkeys
from common.utils import box_dns, compfile_value
from estate import config
from infra.client import proxmox_api, wait_for_proxmox_task
from infra.guest_exec import guest_agent_exec_root, wait_for_guest_agent
from infra.lifecycle import start_vm
from infra.ownership import clone_marker, destroy_vm_if_exists

RED_USER = "sysadmin"
NAME = "tlaloc-red01"
DEFAULT_TEMPLATE = "base-ubuntu24.04-fix"
# The C2 payload matrix compiles on red01. The base template is 2 vCPU / 4 GB and
# is shared with other clones, so raise the resources on THIS clone only, after
# the clone and before the guest starts (never on the template).
RED01_CORES = 4
RED01_MEMORY_MB = 8192
# python3-paramiko is tlaloc's SSH transport; without it every box action fails
# and the day-0 seed plants nothing while exiting 0. grpcio/protobuf are the
# Sliver operator client (the generated stubs are sent with the package).
DEPS = "python3-yaml python3-paramiko python3-grpcio python3-protobuf " \
       "cloud-guest-utils lvm2 nmap"
ROUTE_NOTE = "192.168.0.0/16"


def default_red_vmid(engine_vmid, slots_used):
    """One golden stride past this placement's last golden band."""
    return int(engine_vmid) + GOLDEN_VMID_OFFSET + (int(slots_used) + 1) * MAX_BOXES_PER_TEAM


def red01_vmid_override(comp_dir):
    raw = compfile_value(Path(comp_dir) / "Compfile", "red01_vmid", "")
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def red01_vmid_for(comp_dir, engine_vmid=None, placement=None):
    override = red01_vmid_override(comp_dir)
    if override is not None:
        return override
    recorded = ((placement or {}).get("red01") or {}).get("vmid")
    if recorded:
        return int(recorded)
    if engine_vmid is None:
        return None
    return default_red_vmid(engine_vmid, len((placement or {}).get("satellites") or []))


def red01_ip_override(comp_dir):
    return compfile_value(Path(comp_dir) / "Compfile", "red01_ip", "") or ""


def red01_ip_for(comp_dir, placement=None):
    """The address red01 actually holds: Compfile pin, then the state's record, then placement.

    A single-node deploy has no placement; reading only the placement made `red01_ip_for`
    answer "" for a live range and every caller re-select a different address.
    """
    return (red01_ip_override(comp_dir)
            or (recorded_identity(comp_dir) or {}).get("ip") or ""
            or (((placement or {}).get("red01") or {}).get("ip") or ""))


def red01_ip_is_explicit(comp_dir):
    return bool(red01_ip_override(comp_dir))


def red01_target(comp_dir, engine_vmid=None, placement=None):
    return red01_vmid_for(comp_dir, engine_vmid, placement), red01_ip_for(comp_dir, placement)


def identity(comp_dir, engine_vmid, node, placement=None):
    vmid, ip = red01_target(comp_dir, engine_vmid, placement)
    return {"vmid": vmid, "ip": ip, "node": node,
            "explicit_ip": red01_ip_is_explicit(comp_dir)}


def select_red_ip(comp_dir, placement, engine_mgmt_ip="", comp_tags=None):
    from infra import collisions
    from multinode.placement_record import resolved_mgmt_bridge
    from multinode.placement_record import write_red01_ip
    claimed = {engine_mgmt_ip or "", config.active().engine.mgmt_gw or ""}
    nodes = [config.active().proxmox.node]
    skip = set()
    if placement:
        claimed |= {s["jump_mgmt_ip"] for s in placement.get("satellites") or []}
        nodes = [rec["node"] for rec in placement["nodes"].values()]
        skip |= {s["jump_vmid"] for s in placement.get("satellites") or []}
        skip.add(placement.get("engine_vmid") or 0)
    ip, unchecked = collisions.select_red_ip(
        collisions.scan_vms_for(nodes), claimed, skip, comp_tags,
        # The band lives on the management bridge; a guest whose NICs are all on another
        # bridge (the untrustedbr lab) cannot hold an address there, so the scan skips it
        # instead of refusing the whole band on its account.
        bridges={resolved_mgmt_bridge(placement)})
    if ip and placement:
        write_red01_ip(comp_dir, placement, ip)
    return ip, unchecked


def recorded_identity(comp_dir):
    """This competition's red01 identity, from the state's `red` section.

    The placement copy is only a mirror; reading it FIRST made a stale placement outrank the
    section that `record_identity` writes on a single-node deploy.
    """
    from estate import state
    document = state.EstateState.load(comp_dir)
    recorded = document.section("red") or {}
    placed = (document.data.get("placement") or {}).get("red01") or {}
    return {"vmid": recorded.get("vmid") or placed.get("vmid"),
            "ip": recorded.get("ip") or placed.get("ip") or "",
            "node": recorded.get("node") or placed.get("node")}


def record_identity(comp_dir, placement, *, vmid, ip, node):
    from estate import state
    from multinode.placement_record import write_placement
    # A single-node deploy has no placement document; the state's own `red`
    # section is what teardown reads, so it is written either way.
    document = state.EstateState.load(comp_dir)
    document.section("red").update(vmid=int(vmid), ip=ip, node=node)
    # red01 is a linked clone of a golden, so it belongs in the inventory the teardown walks:
    # a red01 recorded only in the `red` section was invisible to the clone-before-base order
    # and could only be removed by one step, whose failure then broke the golden tier.
    document.record("red", node, NAME, vmid=int(vmid))
    document.save()
    if placement is None:
        return
    placement["red01"] = {"vmid": int(vmid), "ip": ip, "node": node,
                          "explicit_ip": red01_ip_is_explicit(comp_dir)}
    write_placement(comp_dir, placement)


def ssh_argv(ssh_key, host, remote, timeout=30, user=RED_USER):
    return ["ssh", "-i", str(ssh_key), "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", *SSH_KEEPALIVE,
            "-o", f"ConnectTimeout={timeout}", f"{user}@{host}", remote]


def _run(cmd, *, runner=None, timeout=60, input_bytes=None):
    runner = runner or _default_runner
    return runner(cmd, input=input_bytes, timeout=timeout)


def _default_runner(cmd, **kwargs):
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    return subprocess.run(cmd, **kwargs)


def _wait_ssh(ssh_key, ip, timeout, user=RED_USER):
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if _run(ssh_argv(ssh_key, ip, "true", timeout=10, user=user),
                    timeout=25).returncode == 0:
                return True
        except subprocess.TimeoutExpired:
            pass
        time.sleep(5)
    return False


def _config(node, vmid, data):
    """Retry the brief post-clone window where Proxmox refuses a config PUT."""
    import time
    for attempt in range(4):
        try:
            proxmox_api("PUT", f"/nodes/{node}/qemu/{vmid}/config", data=data)
            return
        except Exception as exc:                                # noqa: BLE001
            if attempt == 3:
                raise RuntimeError(f"red01 config PUT failed on vmid {vmid}: {exc}") from exc
            time.sleep(2 * (attempt + 1))


def _exit_codes(*names):
    return f"echo {' '.join(names)}"


def _estate_ubuntu_template(node):
    """This estate's Ubuntu base, by the configured template vmid's own name.

    DEFAULT_TEMPLATE hardcodes the field node's 'base-ubuntu24.04-fix'; the realm ships the same
    image as 'base-ubuntu24.04', so a red01 deploy there died with "template not found". Which
    name exists is an estate fact (proxmox.template_vm_id already names the right vmid per node)."""
    want = int(config.active().proxmox.template_vm_id or 0)
    if not want:
        return None
    for vm in proxmox_api("GET", f"/nodes/{node}/qemu")["data"]:
        if int(vm["vmid"]) == want and vm.get("template"):
            return vm.get("name")
    return None


def find_template(node, name):
    for vm in proxmox_api("GET", f"/nodes/{node}/qemu")["data"]:
        if vm.get("template") and vm.get("name") == name:
            return int(vm["vmid"])
    raise RuntimeError(f"red01 template {name!r} not found on node {node} — install it "
                       f"(a qemu-guest-agent + cloud-init Ubuntu template)")


def _netplan(iface, ip, gw, red_iface, mgmt_mac="", red_mac=""):
    # Static netplan replaces cloud-init's (including DNS); match by MAC because predictable
    # NIC names are not stable across reboots/rollbacks.
    mgmt_match = f"      match:\n        macaddress: '{mgmt_mac}'\n" if mgmt_mac else ""
    red_match = f"      match:\n        macaddress: '{red_mac}'\n" if red_mac else ""
    return (f"network:\n  version: 2\n  ethernets:\n"
            f"    {iface}:\n{mgmt_match}      dhcp4: no\n      addresses: ['{ip}/24']\n"
            f"      nameservers:\n        addresses: [{', '.join(box_dns().split())}]\n"
            f"      routes:\n        - to: default\n          via: {gw}\n"
            f"    {red_iface}:\n{red_match}      dhcp4: no\n"
            f"      addresses: ['{RED_SEGMENT_IP}/24']\n"
            f"      routes:\n        - to: {ROUTE_NOTE}\n          via: {RED_SEGMENT_GW}\n")


RED01_INGRESS_PATHS = ("/usr/local/sbin/range-red01-ingress.sh",
                       "/etc/systemd/system/range-red01-ingress.service",
                       "/etc/systemd/system/range-red01-ingress.timer")
RED01_INGRESS_UNIT = """[Unit]
Description=tezcatlipoca red01 ingress firewall (re-asserted every 30s)
After=network-online.target docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/range-red01-ingress.sh
"""
RED01_INGRESS_TIMER = """[Unit]
Description=re-assert red01's ingress policy

[Timer]
OnBootSec=30
OnUnitActiveSec=30

[Install]
WantedBy=timers.target
"""


def red01_ingress_script(mgmt_ip, red_subnet=None, team_ports=None):
    """Input policy for red01: operator SSH from the management LAN, the red segment, and the
    C2 transports from the team subnets — nothing else.

    A DNAT rewrites the destination only: the callbacks reach red01 with the team box's own
    source (the engine's nat-ACCEPT deliberately keeps them out of the team SNAT, so blue sees
    who really dialled), which the red-segment accept alone would DROP. Those ports are named
    one by one rather than opening the team subnets, and co-tenants on the flat management L2
    stay out. A dedicated chain keeps Docker's own INPUT rules intact.
    """
    from common.constants import RED_SEGMENT_SUBNET
    red = str(red_subnet or RED_SEGMENT_SUBNET)
    mgmt_prefix = mgmt_ip.rsplit(".", 1)[0] + ".0/24"
    callbacks = "".join(
        f"iptables -A RANGE-RED01-IN -s 192.168.0.0/16 -p {proto} --dport {port} -j ACCEPT\n"
        for port in sorted({int(p) for p in (team_ports or ()) if str(p).isdigit()})
        for proto in ("tcp", "udp"))
    return f"""#!/bin/bash
set -u
iptables -N RANGE-RED01-IN 2>/dev/null || true
iptables -F RANGE-RED01-IN
iptables -C INPUT -j RANGE-RED01-IN 2>/dev/null || iptables -I INPUT 1 -j RANGE-RED01-IN
iptables -A RANGE-RED01-IN -i lo -j ACCEPT
iptables -A RANGE-RED01-IN -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
iptables -A RANGE-RED01-IN -p icmp -j ACCEPT
{callbacks}# operator SSH stays on the management LAN (key-only auth); Docker-published services are
# reached through the red segment below, not from the management L2.
iptables -A RANGE-RED01-IN -s {mgmt_prefix} -p tcp --dport 22 -j ACCEPT
iptables -A RANGE-RED01-IN -s {red} -j ACCEPT
iptables -A RANGE-RED01-IN -j DROP
"""


def install_red01_ingress(node, vmid, ip, team_ports=None):
    script = red01_ingress_script(ip, team_ports=team_ports)
    _write(node, vmid, RED01_INGRESS_PATHS[0], script, "755")
    _write(node, vmid, RED01_INGRESS_PATHS[1], RED01_INGRESS_UNIT, "644")
    _write(node, vmid, RED01_INGRESS_PATHS[2], RED01_INGRESS_TIMER, "644")
    _exec(node, vmid,
          "systemctl daemon-reload && "
          "systemctl enable --now range-red01-ingress.timer && "
          f"{RED01_INGRESS_PATHS[0]}", 180)


def _mac_from_net(value):
    for part in str(value).split(","):
        if part.startswith("virtio=") or part.count(":") == 5:
            return part.split("=", 1)[-1].strip().lower()
    return ""


def _iface_mac(node, vmid, name):
    return _exec(node, vmid, f"cat /sys/class/net/{name}/address").strip().lower()


def _apt_prelude():
    # Mask and kill unattended-upgrades (exact names, never -f) and drop stale locks before apt.
    return ("export DEBIAN_FRONTEND=noninteractive; "
            "systemctl mask --now apt-daily.timer apt-daily-upgrade.timer "
            "unattended-upgrades.service apt-daily.service apt-daily-upgrade.service 2>/dev/null; "
            "pkill -9 -x unattended-upgrade 2>/dev/null; "
            "pkill -9 -x unattended-upgr 2>/dev/null; sleep 2; "
            "rm -f /var/lib/apt/lists/lock /var/cache/apt/archives/lock "
            "/var/lib/dpkg/lock /var/lib/dpkg/lock-frontend 2>/dev/null; "
            "dpkg --configure -a >/dev/null 2>&1; "
            "for i in $(seq 1 12); do "
            "apt-get -o DPkg::Lock::Timeout=900 update -qq && break; sleep 10; "
            "done; "
            "for i in $(seq 1 3); do "
            "apt-get -o DPkg::Lock::Timeout=900 install -y -qq " + DEPS +
            " && break; sleep 10; done")


def _exec(node, vmid, script, timeout=300):
    rc, out, err = guest_agent_exec_root(node, vmid, script, timeout=timeout)
    if rc != 0:
        raise RuntimeError(f"guest command failed on red01 (rc {rc}): "
                           f"{(err or out or '')[:300]}")
    return out or ""


def deploy(comp_dir, *, engine_vmid, ssh_key, ownership, placement=None, node=None,
           engine_ip="", red_bridge=None, template=None, runner=None, dry_run=False):
    """Resume-safe: a VM already carrying this run's tags is adopted and reconfigured, never destroyed."""
    comp_dir = Path(comp_dir)
    node = node or config.active().proxmox.node
    vmid = red01_vmid_for(comp_dir, engine_vmid, placement)
    if vmid is None:
        raise RuntimeError("cannot reserve red01's vmid: no Compfile red01_vmid, no "
                           "recorded placement, and no scoring vmid to derive from")
    ip = red01_ip_for(comp_dir, placement)
    if not ip:
        ip, unchecked = select_red_ip(comp_dir, placement, engine_ip,
                                     comp_tags=ownership.tags)
        if not ip:
            raise RuntimeError(f"no free address in the red band for red01 "
                               f"(uncheckable: {unchecked})")
    template = template or _estate_ubuntu_template(node) or DEFAULT_TEMPLATE
    pub_path = Path(str(ssh_key) + ".pub")
    pub_key = pub_path.read_text(encoding="utf-8").strip() if pub_path.is_file() else ""
    if not pub_key:
        raise RuntimeError(f"SSH public key {pub_path} is missing or empty — red01 "
                           f"cannot be cloned without the key that reaches it")
    gw = config.active().engine.mgmt_gw or "10.0.0.1"
    if dry_run:
        return {"ok": True, "vmid": vmid, "ip": ip, "node": node, "dry_run": True}

    # The clone POST carries the comp marker and the full tag set lands on the next
    # config PUT: a crash between them still leaves a VM this teardown can claim.
    existing = _live(node, vmid, ownership)
    if existing is None:
        tpl = find_template(node, template)
        print(f"  red01      : cloning vmid {vmid} from template {template} (vmid {tpl})")
        upid = proxmox_api("POST", f"/nodes/{node}/qemu/{tpl}/clone",
                           data={"newid": vmid, "name": NAME, "full": 0,
                                 "description": clone_marker(ownership.comp)})["data"]
        wait_for_proxmox_task(node, upid)
    else:
        print(f"  red01      : adopting vmid {vmid} (this run's) for reconfigure")
    data = {"name": NAME, "onboot": 1, "agent": 1,
            "cores": RED01_CORES, "memory": RED01_MEMORY_MB, "balloon": 0,
            "net0": f"virtio,bridge={_mgmt_bridge(placement)}",
            "ipconfig0": f"ip={ip}/24,gw={gw}",
            "ciuser": RED_USER, "sshkeys": quote_sshkeys(pub_key),
            "tags": ";".join(sorted(ownership.tags)),
            "description": f"tlaloc red01 comp={ownership.comp} id={ownership.run_id}"}
    if red_bridge:
        data["net1"] = f"virtio,bridge={red_bridge}"
    _config(node, vmid, data)
    # Record before any guest work: a range that dies on the next step must
    # still leave a red01 the teardown can claim.
    record_identity(comp_dir, placement, vmid=vmid, ip=ip, node=node)
    start_vm(node, vmid)
    if not wait_for_guest_agent(node, vmid, timeout=420):
        raise RuntimeError(f"red01 vmid {vmid} started but its guest agent never answered")
    # cloud-init can restart qemu-guest-agent mid-upgrade, dropping the exec pid
    # under this wait; the wait is idempotent, so re-attach and ask again.
    for attempt in range(3):
        try:
            _exec(node, vmid, "timeout 300 cloud-init status --wait >/dev/null 2>&1; true", 330)
            break
        except RuntimeError as e:
            if "lost exec pid" not in str(e) or attempt == 2:
                raise
            wait_for_guest_agent(node, vmid, timeout=300)
    # Pin the network ourselves: cloud-init re-applying lost IPv4 entirely on a
    # kernel-upgrade reboot. Match the mgmt NIC by MAC — the default route can be a docker bridge's.
    cfg = proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/config")["data"]
    mac = _mac_from_net(cfg.get("net0", ""))
    ifaces = _exec(node, vmid, "ls /sys/class/net/ | grep -v lo").split()
    phys = [i for i in ifaces if not i.startswith(
        ("docker", "veth", "br-", "virbr", "cni", "flannel"))]
    iface = next((i for i in phys if _iface_mac(node, vmid, i) == mac), None) if mac else None
    iface = iface or _exec(node, vmid,
                           "ip -4 route show default | awk '{print $5; exit}'").strip()
    iface = iface if iface in phys else (phys[0] if phys else None)
    if not iface:
        raise RuntimeError("red01 reports no network interface")
    red_iface = next((i for i in phys if i != iface), None)
    if not red_iface:
        raise RuntimeError("red01 has one NIC but the red bridge needs a second — "
                           "the clone did not get net1 on the red segment")
    netplan = _netplan(iface, ip, gw, red_iface, mac,
                       _mac_from_net(cfg.get("net1", "")))
    _write(node, vmid, "/etc/netplan/51-tlaloc.yaml", netplan, "600")
    _write(node, vmid, "/etc/cloud/cloud.cfg.d/99-disable-network-config.cfg",
           "network: {config: disabled}\n", "644")
    _exec(node, vmid, "rm -f /etc/netplan/50-cloud-init.yaml; "
          "for i in $(seq 1 15); do netplan apply >/dev/null 2>&1; "
          f"ip -4 -brief addr show | grep -qF '{ip}' && exit 0; sleep 2; done; exit 1",
          120)

    install_red01_ingress(node, vmid, ip)

    # cloud-init's package_upgrade can leave ssh.socket stopped; restart via guest agent if needed.
    if not _wait_ssh(ssh_key, ip, timeout=90):
        _exec(node, vmid, "systemctl start ssh.socket 2>/dev/null || true; "
                          "systemctl start ssh 2>/dev/null || true")
        if not _wait_ssh(ssh_key, ip, timeout=180):
            raise RuntimeError(f"red01 vmid {vmid} never accepted SSH at {ip} — cloud-init's "
                               f"package_upgrade can leave ssh.socket stopped, and the agent "
                               f"could not start it")

    # Mythic's own deps are installed by Gaia, not here.
    _exec(node, vmid, _apt_prelude(), 1800)
    return {"ok": True, "vmid": vmid, "ip": ip, "node": node,
            "segment_ip": RED_SEGMENT_IP, "segment_subnet": RED_SEGMENT_SUBNET}


def _live(node, vmid, ownership):
    """True when vmid is already a VM this run owns; refuse an occupied foreign slot."""
    vms = proxmox_api("GET", f"/nodes/{node}/qemu")["data"]
    vm = next((v for v in vms if v["vmid"] == vmid), None)
    if vm is None:
        return None
    from infra.ownership import OWNED, ownership_verdict
    tags = proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/config")["data"].get("tags")
    verdict, _ = ownership_verdict(node, vmid, tags, ownership.tags)
    if verdict == OWNED:
        return vm
    raise RuntimeError(
        f"red01 vmid {vmid} is occupied by {vm.get('name') or '?'} and is not this run's "
        f"(tags {tags!r}) — a deploy never reconfigures or destroys another run's range. "
        f"Set red01_vmid in the Compfile, or reclaim the range with destroy-competition.py")


def _mgmt_bridge(placement):
    from multinode.placement_record import resolved_mgmt_bridge
    return resolved_mgmt_bridge(placement)


def _write(node, vmid, path, content, mode):
    blob = base64.b64encode(content.encode()).decode()
    _exec(node, vmid, f"echo '{blob}' | base64 -d > {path} && chmod {mode} {path}", 60)


def dnat_destinations(team_identifiers, callback_host="", platform="proxmox"):
    from common.utils import engine_team_gateway
    dsts = [engine_team_gateway(identifier, platform) for identifier in team_identifiers]
    if callback_host and callback_host not in dsts:
        dsts.append(callback_host)
    return dsts


FORWARD_CHAIN = "RANGE-RED-FWD"
DNAT_CHAIN = "RANGE-RED-DNAT"
SNAT_CHAIN = "RANGE-RED-SNAT"


def _callback_ports(callback_port, callback_ports):
    """Normalize one port (Mythic) or the Sliver transport map into DNAT specs."""
    if callback_ports:
        specs = []
        for name, value in (callback_ports or {}).items():
            if not isinstance(value, dict):
                continue
            specs.append({"name": name,
                          "gateway": int(value.get("gateway") or value.get("port")),
                          "server": int(value.get("server") or value.get("gateway")
                                        or value.get("port"))})
        return specs
    if callback_port:
        return [{"name": "c2", "gateway": int(callback_port),
                 "server": int(callback_port)}]
    return []


def firewall_script(*, team_identifiers, callback_port=None, callback_host="",
                    callback_ports=None, red_ip=RED_SEGMENT_IP,
                    red_subnet=RED_SEGMENT_SUBNET, platform="proxmox"):
    """Red-segment rules, rebuilt idempotently inside three of our own chains.

    A timer re-runs this every 30 s, so "is the rule already there?" must be answerable
    cheaply and correctly. The old version checked `PREROUTING | head -1` inside a loop over
    (dst, proto): only ONE rule can ever be first, so every other rule was deleted and
    re-inserted every 30 seconds, churning conntrack for live C2 callbacks. Flushing our own
    chains and re-populating them is atomic enough, never touches Docker's rules, and needs
    no positional indices.
    """
    def hook_chain(table, parent, chain, position=1):
        return [
            f"iptables -t {table} -N {chain} 2>/dev/null || true",
            f"iptables -t {table} -C {parent} -j {chain} 2>/dev/null || "
            f"iptables -t {table} -I {parent} {position} -j {chain}",
            f"iptables -t {table} -F {chain}",
        ]

    lines = ["#!/bin/bash", "# red segment: red keeps its source address end-to-end, blue can",
             "# firewall it, and scoring still sources from the team gateway. Re-asserted by a",
             "# 30s timer because Docker on the engine wipes iptables when its containers restart."]
    lines += hook_chain("filter", "FORWARD", FORWARD_CHAIN)
    lines += [
        f"iptables -A {FORWARD_CHAIN} -s {red_subnet} -d 192.168.0.0/16 -j ACCEPT",
        f"iptables -A {FORWARD_CHAIN} -d {red_subnet} -m conntrack "
        f"--ctstate RELATED,ESTABLISHED -j ACCEPT",
    ]
    specs = _callback_ports(callback_port, callback_ports)
    for spec in specs:
        for dst in dnat_destinations(team_identifiers, callback_host, platform):
            for proto in ("tcp", "udp"):
                # The exception is the DNAT'd team callback ONLY: without a source scope
                # any peer that can route to the red segment hit the C2 ports directly.
                lines.append(f"iptables -A {FORWARD_CHAIN} -p {proto} "
                             f"-s 192.168.0.0/16 -d {red_ip} "
                             f"--dport {spec['server']} -j ACCEPT")
    # The DROP goes last inside our chain: every ACCEPT above must match first.
    lines.append(f"iptables -A {FORWARD_CHAIN} -d {red_subnet} -j DROP")
    if specs:
        lines += hook_chain("nat", "PREROUTING", DNAT_CHAIN)
        lines += hook_chain("nat", "POSTROUTING", SNAT_CHAIN)
    for spec in specs:
        for dst in dnat_destinations(team_identifiers, callback_host, platform):
            for proto in ("tcp", "udp"):
                # A callback to the team gateway lands here and must reach red01, not Quotient.
                lines.append(f"iptables -t nat -A {DNAT_CHAIN} -p {proto} -d {dst} "
                             f"--dport {spec['gateway']} -j DNAT "
                             f"--to-destination {red_ip}:{spec['server']}")
                # On proxmox, exempt callbacks from team SNAT so replies return through conntrack;
                # on gcp, subnet traffic bypasses the engine so SNAT is required.
                if platform != "gcp":
                    lines.append(f"iptables -t nat -A {SNAT_CHAIN} -s 192.168.0.0/16 "
                                 f"-d {red_ip} -p {proto} --dport {spec['server']} -j ACCEPT")
    return "\n".join(lines) + "\n"


_RED_SERVICE = ("[Unit]\nDescription=red segment rules (red01)\nAfter=docker.service\n\n"
                "[Service]\nType=oneshot\nExecStart=/usr/local/sbin/range-red-firewall.sh\n")
_RED_TIMER = ("[Unit]\nDescription=Re-assert the red segment rules\n\n"
              "[Timer]\nOnBootSec=35\nOnUnitActiveSec=30\n\n[Install]\nWantedBy=timers.target\n")


def install_engine_rules(engine_ip, ssh_key, *, engine_user, team_identifiers,
                         callback_port=None, callback_host="", callback_ports=None,
                         platform="proxmox", runner=None, timeout=180):
    script = firewall_script(team_identifiers=team_identifiers,
                             callback_port=callback_port, callback_host=callback_host,
                             callback_ports=callback_ports, platform=platform)
    # Engine may be mid-reboot right after a restore point; wait for SSH.
    if not _wait_ssh(ssh_key, engine_ip, timeout=300, user=engine_user):
        raise RuntimeError(f"the engine at {engine_ip} never answered ssh for the red rules")
    units = {
        "/usr/local/sbin/range-red-firewall.sh": (script, "755"),
        "/etc/systemd/system/range-red-firewall.service": (_RED_SERVICE, "644"),
        "/etc/systemd/system/range-red-firewall.timer": (_RED_TIMER, "644"),
    }
    for path, (content, mode) in units.items():
        blob = base64.b64encode(content.encode()).decode()
        proc = _run(ssh_argv(ssh_key, engine_ip,
                             f"echo '{blob}' | sudo base64 -d | sudo tee {path} "
                             f">/dev/null && sudo chmod {mode} {path}",
                             timeout=timeout, user=engine_user), runner=runner)
        if getattr(proc, "returncode", 1) != 0:
            raise RuntimeError(f"installing {path} on the engine failed: "
                               f"{_tail(proc)}")
    proc = _run(ssh_argv(ssh_key, engine_ip,
                         "sudo systemctl daemon-reload && sudo systemctl enable "
                         "--now range-red-firewall.timer", timeout=timeout,
                         user=engine_user), runner=runner)
    if getattr(proc, "returncode", 1) != 0:
        raise RuntimeError(f"enabling the red firewall timer failed: {_tail(proc)}")
    return {"ok": True}


def remove_engine_rules(engine_ip, ssh_key, *, engine_user, runner=None, timeout=120):
    """Best effort: the engine survives a teams-only teardown, so its red rules must not outlive red01.

    Unhooking + flushing our own chains is enough — it needs no knowledge of the callback
    port or the team list, so a `--teams-only` teardown cannot leave orphaned rules behind.
    """
    unhook = ""
    for table, parent, chain in (("filter", "FORWARD", FORWARD_CHAIN),
                                 ("nat", "PREROUTING", DNAT_CHAIN),
                                 ("nat", "POSTROUTING", SNAT_CHAIN)):
        unhook += (f"while sudo iptables -t {table} -D {parent} -j {chain} 2>/dev/null; do :; done; "
                   f"sudo iptables -t {table} -F {chain} 2>/dev/null; "
                   f"sudo iptables -t {table} -X {chain} 2>/dev/null; ")
    proc = _run(ssh_argv(ssh_key, engine_ip, (
        "sudo systemctl disable --now range-red-firewall.timer 2>/dev/null; "
        "sudo rm -f /usr/local/sbin/range-red-firewall.sh "
        "/etc/systemd/system/range-red-firewall.service "
        "/etc/systemd/system/range-red-firewall.timer; "
        "sudo systemctl daemon-reload 2>/dev/null; "
        + unhook),
        timeout=timeout, user=engine_user), runner=runner)
    return {"ok": getattr(proc, "returncode", 1) == 0, "detail": _tail(proc)}


def _tail(proc, n=300):
    return (((getattr(proc, "stderr", "") or "") + (getattr(proc, "stdout", "") or ""))[-n:])


def destroy(comp_dir, *, ownership, node=None, vmid=None, engine_ip=None, ssh_key=None,
            engine_user=None, runner=None):
    """Destroyed through the ownership guard: a recycled vmid or another run's red01 is refused, not deleted."""
    recorded = recorded_identity(comp_dir)
    node = node or recorded.get("node") or config.active().proxmox.node
    vmid = vmid or recorded.get("vmid")
    removed = {"vm": False, "rules": False}
    if engine_ip and ssh_key and engine_user:
        removed["rules"] = remove_engine_rules(
            engine_ip, ssh_key, engine_user=engine_user, runner=runner).get("ok", False)
    if not vmid:
        raise RuntimeError("red01's vmid is not recorded for this competition — cannot "
                           "prove what to destroy")
    destroy_vm_if_exists(node, int(vmid), expect_tags=ownership.tags)
    removed["vm"] = True
    from estate import state
    document = state.EstateState.load(comp_dir)
    (document.data.get("placement") or {}).pop("red01", None)
    # The `red` section is the single-node identity record: leaving it behind made
    # recorded_identity() keep answering with the destroyed VM.
    document.data.pop("red", None)
    document.save()
    return removed


def name_for(comp_name, run_id):
    return f"tlaloc-red01 comp={comp_name} id={run_id}"
