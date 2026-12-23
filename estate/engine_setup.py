import time

from common.ssh_ops import ssh_on_gateway, wait_for_ssh
from infra.client import proxmox_api, wait_for_proxmox_task


def engine_ctx(comp_dir):
    from common.utils import load_users_config
    from estate import config, state
    flat = state.load_flat(comp_dir)
    box_username, _credlist = load_users_config(comp_dir)
    return {"scoring_engine_ip": flat.get("engine_mgmt_ip") or "",
            "ssh_key_path": str(config.ssh_key_path()),
            "vm_username": config.active().engine.username,
            # Box probes/gateway calls use this account (non-Ubuntu boxes don't have "ubuntu").
            "box_username": box_username,
            # The readiness probe picks its channel by platform: gcp has no guest agent, so a Windows box is probed over the ssh its startup script installs.
            "platform": flat.get("platform") or "proxmox"}

COLD_BOOT_SETTLE_S = 15
READY_SETTLE_S = 30


def cold_boot(node, vmid):
    # Only a cold boot triggers the PCI rescan that reveals newly added VirtIO NICs.
    upid = proxmox_api("POST", f"/nodes/{node}/qemu/{vmid}/status/stop")["data"]
    wait_for_proxmox_task(node, upid)
    time.sleep(COLD_BOOT_SETTLE_S)
    upid = proxmox_api("POST", f"/nodes/{node}/qemu/{vmid}/status/start")["data"]
    wait_for_proxmox_task(node, upid)


def wait_engine_ready(ctx, timeout=300, settle=READY_SETTLE_S):
    if not wait_for_ssh(ctx["ssh_key_path"], ctx["vm_username"], ctx["scoring_engine_ip"],
                        timeout=timeout):
        raise RuntimeError(f"scoring engine {ctx['scoring_engine_ip']} never accepted SSH")
    time.sleep(settle)


def satellite_route_commands(routes):
    commands = [f"ip route replace {r['subnet']} via {r['via']} || true" for r in routes]
    script_lines = ["#!/bin/sh", *commands]
    commands_quoted = " ".join(f"'{line}'" for line in script_lines)
    unit = " ".join(f"'{line}'" for line in (
        "[Unit]",
        "Description=Tezcatlipoca satellite team routes",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "ExecStart=/usr/local/sbin/satellite-routes.sh",
        "RemainAfterExit=yes",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
    ))
    return [
        f"printf '%s\\n' {commands_quoted} | sudo tee /usr/local/sbin/satellite-routes.sh > /dev/null",
        "sudo chmod +x /usr/local/sbin/satellite-routes.sh",
        f"printf '%s\\n' {unit} | sudo tee /etc/systemd/system/satellite-routes.service > /dev/null",
        "sudo systemctl daemon-reload",
        "sudo systemctl enable --now satellite-routes.service",
    ]


def _iface_name(index, platform="proxmox"):
    import providers
    return providers.resolve(platform or providers.PROXMOX).engine_nic_name(index)


def _team_route(identifier, platform="proxmox"):
    return [] if platform == "proxmox" else [
        f"      routes:",
        f"        - to: 192.168.{identifier}.0/24",
        f"          via: 192.168.{identifier}.1",
        f"          on-link: true",
    ]


def _iface(name, mac, platform="proxmox"):
    # Pin by MAC when known: ens<N> is positional and silently misroutes past PCI bus 0 (slots 0x12-0x1f); on GCE there is no MAC, so create order (ens4+) is the pin.
    lines = [f"    {name}:"]
    if mac:
        lines += [f'      match:\n        macaddress: "{mac}"', f"      set-name: {name}"]
    return lines


def netplan_yaml(team_identifiers, transit_identifiers=(), red_segment=None, macs=(),
                 platform="proxmox"):
    from common.utils import engine_team_gateway
    macs = list(macs or ())
    lines = ["network:", "  version: 2", "  ethernets:"]

    def mac(index):
        return macs[index] if index < len(macs) else ""

    # netplan 1.1.2 ignores optional: true when generating networkd configs; the real boot guard is the RequiredForOnline drop-in below — this stays as documented intent for newer netplan.
    optional = ["      optional: true"] if platform == "gcp" else []

    def _iface_opt(index):
        return _iface(_iface_name(index, platform), mac(index), platform) + optional

    index = 0
    for identifier in team_identifiers:
        lines += _iface_opt(index)
        lines.append(f'      addresses: ["{engine_team_gateway(identifier, platform)}'
                     f'{"/24" if platform == "proxmox" else "/32"}"]')
        lines += _team_route(identifier, platform)
        index += 1
    for identifier in transit_identifiers:
        lines += _iface_opt(index)
        lines.append(f'      addresses: ["172.31.{identifier}.1/30"]')
        index += 1
    if red_segment:
        lines += _iface_opt(index)
        lines.append(f'      addresses: ["{red_segment["gw"]}'
                     f'{"/24" if platform == "proxmox" else "/32"}"]')
        if platform != "proxmox":
            lines.append(f'      routes:')
            lines.append(f'        - to: {red_segment["subnet"]}')
            lines.append(f'          via: 10.200.0.1')
            lines.append(f'          on-link: true')
    return "\n".join(lines)


def configure_engine_network(ctx, team_identifiers, transit_identifiers=(), satellite_routes=(),
                             red_segment=None, macs=(), platform="proxmox"):
    # With neither teams nor a red segment there is no interface to write: an empty ethernets map is a netplan error.
    if team_identifiers or red_segment:
        _run(ctx, "sudo tee /etc/netplan/60-team-ifaces.yaml << 'EOF'\n"
                  + netplan_yaml(team_identifiers, transit_identifiers, red_segment, macs,
                                 platform=platform)
                  + "\nEOF")
        # netplan refuses a world-readable file.
        _run(ctx, "sudo chmod 600 /etc/netplan/60-team-ifaces.yaml")
        _run(ctx, "sudo netplan apply")
        if platform != "proxmox":
            # netplan 1.1.2 does not map optional: true to a networkd setting, so these NICs stay REQUIRED for networkd-wait-online; without this drop-in a stop/start (every prepared restore) waits on them forever.
            count = (len(team_identifiers) + len(transit_identifiers)
                     + (1 if red_segment else 0))
            for index in range(count):
                iface = _iface_name(index, platform)
                unit = f"/etc/systemd/network/10-netplan-{iface}.network.d/override.conf"
                _run(ctx, f"sudo mkdir -p $(dirname {unit}) && "
                          f"printf '[Link]\\nRequiredForOnline=no\\n' | sudo tee {unit} >/dev/null")
    _run(ctx, "printf 'net.ipv4.ip_forward=1\\nnet.ipv4.conf.all.rp_filter=2\\n"
              "net.ipv4.conf.default.rp_filter=2\\nnet.ipv6.conf.all.forwarding=0\\n"
              "net.ipv6.conf.default.forwarding=0\\n' | sudo tee /etc/sysctl.d/99-range-forward.conf")
    _run(ctx, "sudo sysctl -p /etc/sysctl.d/99-range-forward.conf")
    if satellite_routes:
        for command in satellite_route_commands(satellite_routes):
            _run(ctx, command)


def _run(ctx, command):
    result = ssh_on_gateway(ctx, command, timeout=120)
    if result.returncode != 0:
        raise RuntimeError(f"engine setup command failed (rc={result.returncode}): {command}\n"
                           f"{(result.stderr or '').strip()[:400]}")
