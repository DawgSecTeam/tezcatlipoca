"""Per-satellite jump/router VM: build, configure, verify."""

import base64
import secrets
import shlex
import subprocess
import time

from common.constants import (DEFAULT_ENGINE_MGMT_GW, RED_SEGMENT_IP, ownership_tags)
from net.jump_rules import (APT_CACHER_PORT, JUMP_TAGS_EXTRA, jump_rules, jump_sysctl_script,  # noqa: F401
                        red_segment_from_env)
from infra.guest_exec import wait_for_guest_agent
from infra.client import cluster_vms_for, proxmox_api, wait_for_proxmox_task
from infra.lifecycle import start_vm, vm_status
from infra.ownership import (clone_marker, destroy_vm_if_exists, gc_orphan_volumes,
                             marker_in_description)
from common.ssh_ops import DEFAULT_KNOWN_HOSTS, pin_host_key
from common.utils import PRINT_LOCK, run_concurrent
from multinode.placement_record import resolved_mgmt_bridge
from estate import config



def find_jump_template(node, hint=""):
    hint = hint or "alpine"
    matches = {}
    for vm in cluster_vms_for(node):
        if vm.get("node") != node or vm.get("template") != 1 or vm.get("status") != "stopped":
            continue
        tags = {t.strip() for t in str(vm.get("tags") or "").replace(";", ",").split(",") if t.strip()}
        if "template" in tags and hint in str(vm.get("name") or "").lower():
            matches[vm["name"]] = vm["vmid"]
    if not matches:
        raise SystemExit(
            f"  ERROR: no stopped template matching '{hint}' on node '{node}' — the jump "
            f"VM clone needs one. Available templates there: "
            f"{sorted(n for n in _node_template_names(node)) or '(none)'}. Build one "
            "(docs/usage-people.md) or set jump_template in nodes.json.")
    return matches


def _node_template_names(node):
    out = []
    for vm in cluster_vms_for(node):
        if vm.get("node") != node or vm.get("template") != 1:
            continue
        tags = {t.strip() for t in str(vm.get("tags") or "").replace(";", ",").split(",") if t.strip()}
        if "template" in tags:
            out.append(vm.get("name"))
    return out


def _jump_ssh(ip, user, key_path, cmd, timeout=60):
    # Deploy host and jump share the mgmt LAN, so no engine hop is needed.
    return subprocess.run(
        ["ssh", "-i", key_path,
         "-o", "StrictHostKeyChecking=accept-new",
         "-o", f"UserKnownHostsFile={DEFAULT_KNOWN_HOSTS}",
         "-o", "ConnectTimeout=10",
         f"{user}@{ip}", cmd],
        capture_output=True, text=True, timeout=timeout)


def wait_jump_ready(node, vmid, ip, user, key_path, expected_key, timeout=900):
    # A fresh clone carries the template's build key and is shadow-locked, so key-matching
    # alone passes on stale state. Cold clones ~10 min.
    from infra.guest_exec import guest_agent_exec_root
    key_body = expected_key.split()[1] if len(expected_key.split()) > 1 else expected_key
    probe = (f"cloud-init status 2>/dev/null | grep -q done && "
             f"grep -qF '{key_body}' /home/sysadmin/.ssh/authorized_keys && "
             "! grep -q '^sysadmin:!' /etc/shadow && echo READY")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            rc, out, _ = guest_agent_exec_root(node, vmid, probe, timeout=30, shell="sh")
            if rc == 0 and "READY" in out:
                break
        except Exception:
            pass
        time.sleep(10)
    else:
        return False
    # The fresh clone's host key is new at this IP; read it over the guest-agent channel and pin
    # it before the first SSH, so accept-new is not a blind first-trust gamble on the shared LAN.
    try:
        rc, host_key, _ = guest_agent_exec_root(
            node, vmid, "cat /etc/ssh/ssh_host_ed25519_key.pub", timeout=30, shell="sh")
        if rc == 0 and (host_key or "").strip().startswith("ssh-"):
            pin_host_key(ip, host_key.strip())
    except Exception:
        pass
    ssh_deadline = time.time() + 120
    while time.time() < ssh_deadline:
        try:
            r = _jump_ssh(ip, user, key_path, "echo ok", timeout=20)
            if r.returncode == 0 and "ok" in r.stdout:
                return True
        except (subprocess.SubprocessError, OSError):
            pass
        time.sleep(5)
    return False


JUMP_REASSERT = "/usr/local/sbin/range-jump-firewall.sh"
JUMP_PERIODIC = "/etc/periodic/1min/range-jump-firewall"


def jump_reassert_script(rules):
    """Root-run re-assert: the rules are baked in, so a lost rules.v4 cannot un-firewall.

    Installed on every jump: a reboot or a flaky apt used to leave kernel FORWARD ACCEPT
    with nothing to heal it until a verify-time probe happened to notice (F-080).
    """
    return ("#!/bin/sh\n"
            "set -u\n"
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
            "export PATH\n"
            f"printf '%s' {shlex.quote(rules)} | iptables-restore || exit 1\n"
            "printf 'net.ipv4.ip_forward=1\\nnet.ipv4.conf.all.rp_filter=2\\n"
            "net.ipv4.conf.default.rp_filter=2\\n' > /etc/sysctl.d/99-jump.conf\n"
            "sysctl -p /etc/sysctl.d/99-jump.conf > /dev/null\n")


def jump_reassert_units():
    """Debian: systemd oneshot + 30 s timer, the engine's range-firewall pattern."""
    service = ("[Unit]\n"
               "Description=Re-assert satellite-jump forwarding/NAT (a reboot or apt drop it)\n"
               "\n"
               "[Service]\n"
               "Type=oneshot\n"
               f"ExecStart={JUMP_REASSERT}\n")
    timer = ("[Unit]\n"
             "Description=Periodically re-assert satellite-jump forwarding/NAT\n"
             "\n"
             "[Timer]\n"
             "OnBootSec=30\n"
             "OnUnitActiveSec=30\n"
             "\n"
             "[Install]\n"
             "WantedBy=timers.target\n")
    return service, timer


def _write_remote_file(path, content, mode="755"):
    b64 = base64.b64encode(content.encode()).decode()
    return f"printf '%s' '{b64}' | base64 -d | sudo tee {path} > /dev/null && sudo chmod {mode} {path}"


def _install_jump_reassert(rules):
    """Write the re-assert script plus its scheduler on this jump (Debian or Alpine)."""
    script = jump_reassert_script(rules)
    service, timer = jump_reassert_units()
    return [
        _write_remote_file(JUMP_REASSERT, script, mode="755"),
        _write_remote_file("/etc/systemd/system/range-jump-firewall.service", service, mode="644"),
        _write_remote_file("/etc/systemd/system/range-jump-firewall.timer", timer, mode="644"),
        "sudo systemctl daemon-reload",
        "sudo systemctl enable --now range-jump-firewall.timer",
    ]


def _install_jump_periodic(rules):
    """Alpine: busybox crond's 1-minute periodic script (no systemd on the jump)."""
    return [
        "sudo mkdir -p /etc/periodic/1min",
        _write_remote_file(JUMP_PERIODIC, jump_reassert_script(rules), mode="755"),
        "sudo rc-update show default | grep -qw crond || sudo rc-update add crond default",
        "sudo rc-service crond status >/dev/null 2>&1 || sudo rc-service crond start",
    ]


def configure_jump(ip, user, key_path, team_identifiers, engine_mgmt_ip,
                   red_segment="", callback_port=None, callback_ports=None):
    rules = jump_rules(team_identifiers, engine_mgmt_ip, red_segment=red_segment,
                       callback_port=callback_port, red_ip=RED_SEGMENT_IP,
                       callback_ports=callback_ports)
    quoted = shlex.quote(rules)
    probe = _jump_ssh(ip, user, key_path,
                      "command -v apk >/dev/null 2>&1 && echo alpine || echo debian",
                      timeout=30)
    alpine = "alpine" in (probe.stdout or "")
    if alpine:
        # Alpine's iptables OpenRC ignores rules.v4: apply live, then rc-service save persists.
        cmds = [
            "command -v iptables-restore >/dev/null || sudo apk add --no-cache iptables",
            f"printf '%s' {quoted} | sudo tee /etc/iptables/rules.v4 > /dev/null",
            "sudo iptables-restore < /etc/iptables/rules.v4",
            "sudo rc-service iptables save",
            "sudo rc-update show default | grep -qw iptables || sudo rc-update add iptables default",
            jump_sysctl_script(),
            *_install_jump_periodic(rules),
        ]
    else:
        # Debian: SSH non-login PATH lacks /usr/sbin; static-ip cloud-init may leave no resolver.
        path = "export PATH=$PATH:/usr/sbin:/sbin; "
        resolver = ("printf 'nameserver 10.0.0.1\\nnameserver 1.1.1.1\\n' | "
                    "sudo tee /etc/resolv.conf > /dev/null")
        cmds = [
            resolver,
            path + "command -v iptables-restore >/dev/null || "
            "sudo DEBIAN_FRONTEND=noninteractive sudo apt-get install -y -qq iptables",
            path + "sudo mkdir -p /etc/iptables && "
            f"printf '%s' {quoted} | sudo tee /etc/iptables/rules.v4 > /dev/null",
            path + "sudo iptables-restore < /etc/iptables/rules.v4",
            path + "sudo DEBIAN_FRONTEND=noninteractive sudo apt-get install -y -qq "
            "iptables-persistent",
            path + "sudo systemctl enable --now netfilter-persistent",
            path + "sudo iptables-restore < /etc/iptables/rules.v4",
            path + jump_sysctl_script(),
            *[path + cmd for cmd in _install_jump_reassert(rules)],
        ]
    for cmd in cmds:
        r = _jump_ssh(ip, user, key_path, cmd, timeout=180)
        if r.returncode != 0:
            raise RuntimeError(
                f"jump configuration step failed on {ip}: {cmd.split(';')[0][:60]}... "
                f"rc={r.returncode}: {(r.stderr or r.stdout).strip()[:200]}")


def _log(*args, **kwargs):
    with PRINT_LOCK:
        print(*args, **kwargs)


def build_jump_vms(placement, engine_vmid, ctx, comp_name, engine_mgmt_ip,
                   engine_mgmt_gw=DEFAULT_ENGINE_MGMT_GW, engine_node_name=None,
                   run_id=None, red_segment="", callback_port=None, callback_ports=None):
    # Bounded at 4: each worker is a full clone onto a datastore.
    from multinode.placement_record import record_of
    sats = list(placement["satellites"])

    def _one(sat):
        rec = record_of(placement, sat["name"])
        vmid = sat["jump_vmid"]
        with PRINT_LOCK:
            print(f"  Jump VM for satellite '{sat['name']}' (slot {sat['slot']}, "
                  f"vmid {vmid}, mgmt {sat['jump_mgmt_ip']})...")
        team_ids = sorted({placement["team_identifiers"][k] for k in sat["teams"]}, key=int)
        _build_one(rec, sat, vmid, team_ids, ctx, comp_name, engine_mgmt_ip, engine_mgmt_gw,
                   run_id=run_id, red_segment=red_segment,
                   mgmt_bridge=resolved_mgmt_bridge(placement),
                   callback_port=callback_port, callback_ports=callback_ports)

    results = run_concurrent(sats, _one, max_workers=4)
    # run_concurrent captures exceptions per slot; one dead satellite aborts the deploy.
    for sat, r in zip(sats, results):
        if isinstance(r, Exception):
            raise r
    return {sat["name"]: sat["jump_vmid"] for sat in sats}


def _build_one(rec, sat, vmid, team_ids, ctx, comp_name, engine_mgmt_ip, engine_mgmt_gw,
               run_id=None, red_segment="", mgmt_bridge="vmbr0", callback_port=None,
               callback_ports=None):
    node = rec.node
    ownership = ownership_tags(comp_name, run_id, JUMP_TAGS_EXTRA)
    vm_name = f"jump-{comp_name}-{sat['slot']}"

    reuse = False
    try:
        cfg0 = proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/config")["data"]
        reuse = (marker_in_description(cfg0.get("description"), comp_name)
                 and vm_status(node, vmid) == "running")
    except Exception:
        reuse = False

    if reuse:
        _log("    jump VM already running from a previous attempt — reconfiguring in place")
        # This run's teardown guards must recognize a jump adopted from an earlier attempt.
        from infra.ownership import retag_ownership
        try:
            retag_ownership(node, vmid, ownership)
        except Exception as e:
            _log(f"    WARNING: could not re-tag jump vmid {vmid}: {str(e)[:120]}")
    else:
        templates = find_jump_template(node, rec.jump_template)
        if len(templates) > 1:
            _log(f"    WARNING: multiple jump-template candidates on {node}: "
                  f"{sorted(templates)} — using '{sorted(templates)[0]}'")
        src = templates[sorted(templates)[0]]

        destroy_vm_if_exists(node, vmid, expect_tags=ownership)
        gc_orphan_volumes(node, vmid)
        data = {"newid": vmid, "name": vm_name, "full": 1,
                "description": clone_marker(comp_name)}
        if rec.datastore:
            # Without `storage` a full clone lands on the source template's pool.
            data["storage"] = rec.datastore
        upid = proxmox_api("POST", f"/nodes/{node}/qemu/{src}/clone", data=data)["data"]
        wait_for_proxmox_task(node, upid)

        nics = {"net0": f"virtio,bridge={rec.mgmt_bridge or mgmt_bridge}"}
        for i, t in enumerate(team_ids):
            nics[f"net{i + 1}"] = f"virtio,bridge=vmbr{t}"
        cfg = {
            **nics,
            "tags": ";".join(sorted(ownership)),
            "ciuser": ctx.get("vm_username", "sysadmin"),
            "sshkeys": ctx["ssh_public_key_quoted"],
            "ipconfig0": f"ip={sat['jump_mgmt_ip']}/24,gw={engine_mgmt_gw}",
            # Alpine adduser shadow-locks; cloud-init unlocks only when a password is set.
            "cipassword": secrets.token_urlsafe(12),
        }
        for i, t in enumerate(team_ids):
            cfg[f"ipconfig{i + 1}"] = f"ip=192.168.{t}.1/24"
        # Template cicustom user-data overrides generated ciuser/sshkeys; strip before first boot.
        try:
            proxmox_api("PUT", f"/nodes/{node}/qemu/{vmid}/config", data={"delete": "cicustom"})
        except Exception as e:
            _log(f"    cicustom strip on {vmid} failed (template may not carry one): "
                  f"{str(e)[:100]}")
        proxmox_api("PUT", f"/nodes/{node}/qemu/{vmid}/config", data=cfg)

        # First start can outlive start_vm's budget on a busy host — tolerate a timed-out-but-running start.
        try:
            start_vm(node, vmid, timeout=300)
        except RuntimeError:
            if vm_status(node, vmid) != "running":
                raise
            _log("    start task outlived its wait — VM is running anyway")
        if not wait_for_guest_agent(node, vmid, timeout=180):
            _log("    WARNING: jump agent not answering (cloud-init may still be running)")
    user = ctx.get("vm_username", "sysadmin")
    if not wait_jump_ready(node, vmid, sat["jump_mgmt_ip"], user, ctx["ssh_key_path"],
                           config.active().ssh.public_key):
        raise RuntimeError(f"jump {vm_name} on '{node}' never came up on SSH at "
                           f"{sat['jump_mgmt_ip']} — check its console")
    configure_jump(sat["jump_mgmt_ip"], user, ctx["ssh_key_path"], team_ids, engine_mgmt_ip,
                   red_segment=red_segment, callback_port=callback_port,
                   callback_ports=callback_ports)
    _log(f"    jump-{comp_name}-{sat['slot']} configured and forwarding "
          f"(teams {', '.join(team_ids)})")


def destroy_jump_vms(placement, comp_tags):
    from multinode.placement_record import record_of
    for sat in placement.get("satellites", []):
        rec = record_of(placement, sat["name"])
        try:
            destroy_vm_if_exists(rec.node, sat["jump_vmid"], expect_tags=comp_tags | {JUMP_TAGS_EXTRA})
        except RuntimeError as e:
            print(f"    WARNING: jump vmid {sat['jump_vmid']} on '{rec.node}': {e}")

__all__ = [
    "APT_CACHER_PORT",
    "JUMP_TAGS_EXTRA",
    "build_jump_vms",
    "configure_jump",
    "destroy_jump_vms",
    "find_jump_template",
    "jump_rules",
    "jump_sysctl_script",
    "red_segment_from_env",
    "wait_jump_ready",
]
