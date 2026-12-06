"""Guest-side engine configuration and the cold boot that makes its NICs appear."""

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
            # Box probes and gateway calls log in as this account. Without it they fall back to
            # "ubuntu", which a Fedora or Windows-derived box does not have — the box then reads
            # "unreachable" while it is up and fine (live: cde-2026 web01, run-9bff5c99).
            "box_username": box_username,
            # The readiness probe picks its channel by platform: gcp has no guest agent and
            # probes a Windows box over the ssh its startup script installs.
            "platform": flat.get("platform") or "proxmox"}

# Hard-stop settle between stop and start: long enough for the VM to be fully down.
COLD_BOOT_SETTLE_S = 15
# Readiness probe's tail settle before nakon dials the boxes.
READY_SETTLE_S = 30


def cold_boot(node, vmid):
    """Hard-stop then start: only a cold boot triggers the PCI rescan that reveals newly added VirtIO NICs."""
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
    """Static routes to each satellite's team subnets, plus the oneshot unit that re-asserts them after an engine reboot."""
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
    """PVE numbers NICs from PCI slot 0x13 (ens19+); GCE's udev names nic0.. as ens4+."""
    import providers
    return providers.resolve(platform or providers.PROXMOX).engine_nic_name(index)


def _team_route(identifier, platform="proxmox"):
    """GCE subnets have no L2: peers' ARP goes unanswered and a connected /24 never
    delivers. The GCP stanza leases its .2 as a /32 and routes the team subnet via the
    gateway, so engine->box rides the fabric like every other GCE flow.

    `on-link: true` is load-bearing: with a /32 address the gateway is not in any connected
    route, and networkd refuses a gateway it cannot reach — the route never installs, the
    link never reaches "configured", and every boot hung in systemd-networkd-wait-online
    (live 2026-11-29, scrim-one-gcp engine and red01).
    """
    return [] if platform == "proxmox" else [
        f"      routes:",
        f"        - to: 192.168.{identifier}.0/24",
        f"          via: 192.168.{identifier}.1",
        f"          on-link: true",
    ]


def _iface(name, mac, platform="proxmox"):
    """Pin the interface by MAC when the MAC is known.

    `ens<N>` is positional and only holds while every NIC sits on PCI bus 0 (slots 0x12-0x1f,
    `net0..net13`). Past that udev names the interface something else and every address in
    this file lands on nothing — a silent loss of engine→team routing on a big range.
    On gcp the API exposes no MAC at all: the CREATE order is the udev order (ens4+), so
    the name pin is the deterministic one.
    """
    lines = [f"    {name}:"]
    if mac:
        lines += [f'      match:\n        macaddress: "{mac}"', f"      set-name: {name}"]
    return lines


def netplan_yaml(team_identifiers, transit_identifiers=(), red_segment=None, macs=(),
                 platform="proxmox"):
    """The engine's team-interface netplan; addresses follow create_engine's NIC order (mgmt, teams, transit, then red_segment)."""
    from common.utils import engine_team_gateway
    macs = list(macs or ())
    lines = ["network:", "  version: 2", "  ethernets:"]

    def mac(index):
        return macs[index] if index < len(macs) else ""

    # The image's netplan (1.1.2) ignores this key when generating networkd configs, so the
    # real guard against the extra NICs gating the boot is the RequiredForOnline drop-in
    # configure_engine_network writes; it stays because it is the documented intent and newer
    # netplan versions honour it.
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
    """Address the engine's team bridges and enable forwarding over SSH; with neither teams nor a red segment there is no interface to write (an empty ethernets map is a netplan error)."""
    if team_identifiers or red_segment:
        _run(ctx, "sudo tee /etc/netplan/60-team-ifaces.yaml << 'EOF'\n"
                  + netplan_yaml(team_identifiers, transit_identifiers, red_segment, macs,
                                 platform=platform)
                  + "\nEOF")
        # netplan refuses a world-readable file.
        _run(ctx, "sudo chmod 600 /etc/netplan/60-team-ifaces.yaml")
        _run(ctx, "sudo netplan apply")
        if platform != "proxmox":
            # netplan 1.1.2 (the Ubuntu GCE image) does not map `optional: true` to a networkd
            # setting, so every interface this file configures stays REQUIRED for
            # systemd-networkd-wait-online. The image guards its own wildcard interface with a
            # [Link] RequiredForOnline=no drop-in; the deploy's extra NICs need the same, or a
            # stop/start (every prepared restore point) waits on them forever.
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
