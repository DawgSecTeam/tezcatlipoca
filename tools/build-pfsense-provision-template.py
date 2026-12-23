#!/usr/bin/env python3
"""Build the pfsense-provision template from stock pfsense 956 (subcommands: clone, edit, shot, seal, agent-clone, agent-install, agent-seal)."""

import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os

if not os.environ.get("TEZ_TEST_OFFLINE"):
    load_dotenv(".env")

from infra.client import proxmox_api, wait_for_proxmox_task  # noqa: E402
from estate import config
from tools import build_ssh  # noqa: E402

SOURCE_VMID = 956
NEWID = int((config.active().knobs.pfsense_provision_vmid or 957))
NAME = "pfsense-provision"
BOOTSTRAP_LAN = build_ssh.CONTRACT_IP
PUBKEY_FILE = Path("proxmox.pub")

_KEYS = {".": "dot", "/": "slash", "-": "minus", "_": "shift-minus", ",": "comma",
         "=": "equal", " ": "spc", ":": "shift-semicolon", "@": "shift-2",
         "|": "shift-backslash", "<": "shift-comma", ">": "shift-dot", "'": "apostrophe",
         '"': "shift-apostrophe", "+": "shift-equal", ";": "semicolon", "&": "shift-7"}


def _monitor(vmid, command):
    return proxmox_api("POST", f"/nodes/{node()}/qemu/{vmid}/monitor", data={"command": command})


def console_screenshot(vmid, out_path):
    from infra.console import vnc_screenshot
    return vnc_screenshot(config.require("proxmox.endpoint").rstrip("/"),
                          config.require("proxmox.api_token"), node(), vmid, out_path)


def node():
    return config.active().proxmox.node


def type_line(text, inter_key_s=0.04, vmid=NEWID):
    for ch in text:
        if ch.isdigit() or "a" <= ch <= "z":
            key = ch
        elif "A" <= ch <= "Z":
            key = f"shift-{ch.lower()}"
        elif ch in _KEYS:
            key = _KEYS[ch]
        else:
            raise ValueError(f"no sendkey mapping for {ch!r}")
        _monitor(vmid, f"sendkey {key}")
        time.sleep(inter_key_s)
    _monitor(vmid, "sendkey ret")
    time.sleep(0.5)


def clone():
    n = node()
    up = proxmox_api("POST", f"/nodes/{n}/qemu/{SOURCE_VMID}/clone", data={
        "newid": NEWID, "name": NAME, "full": 1,
        "description": "pfsense-provision: stock pfsense + SSH/LAN/serial (build-pfsense-provision-template.py)"})
    wait_for_proxmox_task(n, up["data"])
    proxmox_api("POST", f"/nodes/{n}/qemu/{NEWID}/status/start")
    print(f"cloned {SOURCE_VMID} -> {NEWID}, started; wait ~90s for the menu")


def edit():
    import base64
    key_b64 = base64.b64encode(PUBKEY_FILE.read_bytes().strip() + b"\n").decode()
    cfg = "/cf/conf/config.xml"
    addr = build_ssh.guest_ip(build_ssh.options())
    lan = (f"<lan><enable></enable><if>vtnet1</if><ipaddr>{addr}</ipaddr>"
           f"<subnet>24</subnet></lan>")
    type_line("")
    time.sleep(1)
    type_line("8")
    time.sleep(3)
    type_line(f"sed -i .bak -e 's,<ssh></ssh>,<ssh><enable>enabled</enable></ssh>,' {cfg}")
    type_line(f"sed -i '' -e 's,</wan>,</wan>{lan},' {cfg}")
    type_line(f"sed -i '' -e 's,<name>admin</name>,<name>admin</name>"
              f"<authorizedkeys>{key_b64}</authorizedkeys>,' {cfg}")
    type_line(f"sed -i '' -e 's,<system>,<system><enableserial></enableserial>,' {cfg}")
    type_line(f"rm -f /tmp/config.cache; grep -c -e enableserial -e authorizedkeys -e {addr} {cfg}")
    print("typed; check with `shot`")


def _restore_contract(vmid=NEWID):
    addr = build_ssh.options().bootstrap_ip
    type_line("8", vmid=vmid)
    type_line(f"sed -i '' -e 's,<ipaddr>{addr}</ipaddr>,"
              f"<ipaddr>{BOOTSTRAP_LAN}</ipaddr>,' /cf/conf/config.xml", vmid=vmid)
    type_line(f"rm -f /tmp/config.cache; grep -c '<ipaddr>{BOOTSTRAP_LAN}</ipaddr>' "
              "/cf/conf/config.xml", vmid=vmid)


def _wait_stopped(n, vmid, what="VM"):
    deadline = time.time() + 200
    while time.time() < deadline:
        if proxmox_api("GET", f"/nodes/{n}/qemu/{vmid}/status/current")["data"]["status"] == "stopped":
            return
        time.sleep(5)
    raise SystemExit(f"{what} did not power off")


def seal():
    n = node()
    if build_ssh.options().mode == "direct":
        _restore_contract()
    type_line("halt -p")
    _wait_stopped(n, NEWID)
    proxmox_api("PUT", f"/nodes/{n}/qemu/{NEWID}/config", data={"serial0": "socket", "tags": "template"})
    proxmox_api("POST", f"/nodes/{n}/qemu/{NEWID}/template")
    print(f"{NEWID} sealed as a template")


FW_ADMIN = "admin"
QGA_VMID = int((config.active().knobs.pfsense_qga_vmid or 958))
QGA_WORK_NAME = "pfsense-provision-qga"
QGA_BACKUP_NAME = "pfsense-provision-agentless-bak"
QGA_BRIDGE = config.active().knobs.qga_bridge
QGA_GUEST_STAGE = "/root/qga-stage"
QGA_BOOT_BUDGET_S = 420
QGA_PKG_BRANCH = config.active().knobs.qga_pkg_branch
QGA_STAGE_DIR = Path(config.active().knobs.qga_stage_dir)
FREEBSD_PKG_BASE = "https://pkg.freebsd.org"


def node_host():
    return config.require("proxmox.endpoint").split("//")[1].split(":")[0]


def _guest_argv(cmd):
    return build_ssh.guest_argv(build_ssh.options(), node=node_host(),
                                key=Path("proxmox").resolve(), user=FW_ADMIN, command=cmd)


def _guest_ssh(cmd, timeout=90):
    return subprocess.run(_guest_argv(cmd), capture_output=True, text=True, timeout=timeout)


QGA_SHELLCMD = "/usr/local/etc/rc.d/qemu-guest-agent start"


def agent_clone():
    n = node()
    up = proxmox_api("POST", f"/nodes/{n}/qemu/{NEWID}/clone", data={
        "newid": QGA_VMID, "name": QGA_WORK_NAME, "full": 1,
        "description": "pfsense-provision + qemu-guest-agent (build-pfsense-provision-template.py)"})
    wait_for_proxmox_task(n, up["data"])
    # agent=1 must exist BEFORE the first boot: it adds the virtio-serial channel the daemon (and the REST ping verify) need; net0/net1 both on the bridge (vtnet1 = template LAN 192.168.1.1, vtnet0 factory WAN is inert)
    proxmox_api("PUT", f"/nodes/{n}/qemu/{QGA_VMID}/config", data={
        "agent": 1,
        "net0": f"virtio,bridge={QGA_BRIDGE}",
        "net1": f"virtio,bridge={QGA_BRIDGE}"})
    proxmox_api("POST", f"/nodes/{n}/qemu/{QGA_VMID}/status/start")
    print(f"cloned {NEWID} (pfsense-provision) -> {QGA_VMID} (agent=1, net0/net1 on "
          f"{QGA_BRIDGE}), started")
    opts = build_ssh.options()
    if opts.mode == "direct":
        print(f"direct: moving the clone's LAN to {opts.bootstrap_ip} at the console")
        time.sleep(90)
        type_line("", vmid=QGA_VMID)
        type_line("8", vmid=QGA_VMID)
        type_line(f"sed -i '' -e 's,<ipaddr>{BOOTSTRAP_LAN}</ipaddr>,"
                  f"<ipaddr>{opts.bootstrap_ip}</ipaddr>,' /cf/conf/config.xml",
                  vmid=QGA_VMID)
        type_line(f"rm -f /tmp/config.cache; grep -c '<ipaddr>{opts.bootstrap_ip}</ipaddr>' "
                  "/cf/conf/config.xml", vmid=QGA_VMID)
        type_line("reboot", vmid=QGA_VMID)


def _wait_guest_ssh():
    opts = build_ssh.options()
    print(f"waiting for the guest's template SSH on {build_ssh.guest_ip(opts)} "
          f"({opts.mode} transport)")
    deadline = time.time() + QGA_BOOT_BUDGET_S
    while True:
        try:
            if _guest_ssh("echo ok", timeout=30).returncode == 0:
                return
        except subprocess.TimeoutExpired:
            pass
        if time.time() >= deadline:
            raise SystemExit(f"guest SSH never answered on {build_ssh.guest_ip(opts)} within "
                             f"{QGA_BOOT_BUDGET_S}s — is the scratch VM running with "
                             f"net1 on {QGA_BRIDGE} and the {opts.mode} transport in place?")
        time.sleep(10)


def _catalog_entries(path, names):
    found = {}
    with Path(path).open() as fh:
        for line in fh:
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj.get("name") in names:
                found[obj["name"]] = obj
    return found


def _resolve_packages(branch, want="qemu-guest-agent"):
    QGA_STAGE_DIR.mkdir(parents=True, exist_ok=True)
    meta = QGA_STAGE_DIR / "packagesite.pkg"
    if not meta.exists():
        subprocess.run(["curl", "-sSLf", "--globoff", "-o", str(meta),
                        f"{FREEBSD_PKG_BASE}/{branch}/latest/packagesite.pkg"], check=True)
    yaml = QGA_STAGE_DIR / "packagesite.yaml"
    if not yaml.exists():
        subprocess.run(["tar", "-xf", str(meta), "-C", str(QGA_STAGE_DIR)], check=True)

    objs, todo = {}, {want}
    while todo:
        found = _catalog_entries(yaml, todo)
        missing = todo - set(found)
        if missing:
            raise SystemExit(f"packagesite has no entry for: {sorted(missing)} (branch {branch})")
        todo = {dep for o in found.values() for dep in (o.get("deps") or {}) if dep not in objs}
        objs.update(found)

    order, done = [], set()
    while len(order) < len(objs):
        progressed = False
        for name, obj in objs.items():
            if name in done:
                continue
            if all(d in done for d in (obj.get("deps") or {})):
                order.append(name)
                done.add(name)
                progressed = True
        if not progressed:
            raise SystemExit(f"dependency cycle in the closure of {want}")
    return [(name, objs[name]["path"]) for name in order]


def _agent_ping(node_name, budget_s=60):
    deadline = time.time() + budget_s
    while True:
        try:
            proxmox_api("POST", f"/nodes/{node_name}/qemu/{QGA_VMID}/agent/ping")
            return True
        except Exception:                                # noqa: BLE001 - not ready yet
            if time.time() >= deadline:
                return False
            time.sleep(5)


def _install_script(packages):
    lines = ["#!/bin/sh", "set -u",
             # pfSense's 14-CURRENT kernel reports an older __FreeBSD_version than the packages were built on; the 14 ABI is stable and the agent ping below is the functional proof
             "export ASSUME_ALWAYS_YES=yes IGNORE_OSVERSION=yes",
             f"cd {QGA_GUEST_STAGE}", "FAIL=0",
             "installed() { pkg info -e \"$1\" >/dev/null 2>&1; }",
             "install_one() { name=\"$1\"; file=\"$2\"; "
             "if installed \"$name\"; then echo \"SKIP $name\"; "
             "else echo \"ADD $name ($file)\"; pkg add \"./$file\" || "
             "{ echo \"ADDFAIL $name\"; FAIL=1; }; fi; }"]
    for name, fname in packages:
        lines.append(f"install_one {shlex.quote(name)} {shlex.quote(fname)}")
    lines += ["[ \"$FAIL\" = 0 ] || { echo INSTALL_FAILED; exit 3; }",
              "installed qemu-guest-agent || exit 3",
              "ldd /usr/local/bin/qemu-ga 2>/dev/null | grep -q 'not found' "
              "&& { echo MISSING_LIBS; exit 4; }",
              "port=$(ls /dev/vtcon 2>/dev/null | grep org.qemu.guest_agent | head -1)",
              "[ -z \"$port\" ] && port=$(ls /dev/vtcon 2>/dev/null | head -1)",
              "[ -n \"$port\" ] || { echo NO_VTCON; exit 5; }",
              "printf 'qemu_guest_agent_enable=\"YES\"\\n' > /etc/rc.conf.local",
              "printf 'qemu_guest_agent_flags=\"-d -v -p /dev/vtcon/%s\"\\n' \"$port\" >> /etc/rc.conf.local",
              "if ! grep -q afterbootupshellcmd /cf/conf/config.xml; then "
              f"sed -i '' -e 's,<system>,<system><afterbootupshellcmd>{QGA_SHELLCMD}"
              "</afterbootupshellcmd>,' /cf/conf/config.xml; fi",
              "rm -f /tmp/config.cache",
              "echo '--- rc.conf.local:'; cat /etc/rc.conf.local",
              "grep -o '<afterbootupshellcmd>.*</afterbootupshellcmd>' /cf/conf/config.xml"]
    return "\n".join(lines) + "\n"


def _safe_guest_name(fname):
    import re
    return re.sub(r"~2\$[A-Za-z0-9]+\.pkg$", ".pkg", fname)


def agent_install():
    n = node()
    opts = build_ssh.options()
    with build_ssh.aliased(opts, node=node_host(), bridge=QGA_BRIDGE,
                           key=Path("proxmox").resolve()):
        _wait_guest_ssh()
        abi = _guest_ssh("pkg config abi").stdout.strip()
        if not abi.startswith("FreeBSD:"):
            raise SystemExit(f"guest 'pkg config abi' gave {abi!r} — is this really the "
                             "pfsense-provision clone?")
        branch = QGA_PKG_BRANCH or abi
        if QGA_PKG_BRANCH and QGA_PKG_BRANCH != abi:
            raise SystemExit(f"TEZ_QGA_PKG_BRANCH={QGA_PKG_BRANCH} != guest ABI {abi} — "
                             "a mismatched-ABI package can break the appliance; align them")
        print(f"guest ABI {abi}; resolving the dependency closure from {branch}")
        packages = _resolve_packages(branch)
        fnames = []
        for name, relpath in packages:
            fname = relpath.split("/")[-1]
            dest = QGA_STAGE_DIR / fname
            if not dest.exists():
                subprocess.run(["curl", "-sSLf", "--globoff", "-o", str(dest),
                                f"{FREEBSD_PKG_BASE}/{branch}/latest/{relpath}"], check=True)
            fnames.append(fname)
            print(f"  staged {name}: {fname} ({dest.stat().st_size} bytes)")

        _guest_ssh(f"rm -rf {QGA_GUEST_STAGE} && mkdir -p {QGA_GUEST_STAGE}")
        guest_names = [_safe_guest_name(f) for f in fnames]
        script = _install_script(list(zip([n for n, _ in packages], guest_names)))
        (QGA_STAGE_DIR / "install.sh").write_text(script)
        for fname, guest_fname in list(zip(fnames, guest_names)):
            with open(QGA_STAGE_DIR / fname, "rb") as fh:
                subprocess.run(_guest_argv(f"cat > {QGA_GUEST_STAGE}/{guest_fname}"), stdin=fh, check=True)
        with open(QGA_STAGE_DIR / "install.sh", "rb") as fh:
            subprocess.run(_guest_argv(f"cat > {QGA_GUEST_STAGE}/install.sh"), stdin=fh, check=True)

        print("installing (pkg add in dependency order, then rc.conf.local)")
        r = _guest_ssh(f"sh {QGA_GUEST_STAGE}/install.sh", timeout=600)
        print(r.stdout.strip())
        if r.returncode != 0:
            raise SystemExit(f"install failed rc={r.returncode}: {(r.stderr or '').strip()[:300]}")
        _guest_ssh(f"rm -rf {QGA_GUEST_STAGE}")

        print("rebooting the guest — rc.conf.local must start the agent at boot")
        try:
            _guest_ssh("nohup sh -c 'sleep 2; /sbin/reboot' >/dev/null 2>&1 &", timeout=15)
        except subprocess.TimeoutExpired:
            pass
        if not _agent_ping(n, budget_s=QGA_BOOT_BUDGET_S):
            raise SystemExit("the guest agent never answered REST /agent/ping after the "
                             "reboot — check `qm terminal` (rc.conf.local flags, vtcon port)")
        _wait_guest_ssh()
        r = _guest_ssh("pgrep -x qemu-ga >/dev/null && echo QGA_PROCESS_UP")
        if "QGA_PROCESS_UP" not in (r.stdout or ""):
            raise SystemExit("REST ping answered but no qemu-ga process found in the guest")
        print(f"qemu-guest-agent live after reboot — REST ping + process both verified")


def _vm_status(n, vmid):
    return proxmox_api("GET", f"/nodes/{n}/qemu/{vmid}/status/current")["data"]["status"]


def _halt_and_wait(n):
    for attempt in range(5):
        if _vm_status(n, QGA_VMID) == "stopped":
            return
        try:
            _guest_ssh("halt -p", timeout=30)
        except Exception:                            # noqa: BLE001 - session drop is fine
            pass
        for _ in range(12):
            time.sleep(5)
            if _vm_status(n, QGA_VMID) == "stopped":
                return
    raise SystemExit(f"vmid {QGA_VMID} did not power off after 5 halt attempts")


def agent_seal():
    n = node()
    opts = build_ssh.options()
    if opts.mode == "direct":
        _restore_contract(QGA_VMID)
        type_line("halt -p", vmid=QGA_VMID)
        _wait_stopped(n, QGA_VMID)
    else:
        with build_ssh.aliased(opts, node=node_host(), bridge=QGA_BRIDGE,
                               key=Path("proxmox").resolve()):
            _halt_and_wait(n)
    # Name is the resolution contract (deploy resolves templates by NAME); vmid is convention. Swap names so pfsense-provision points at the retrofit,
    # keep the old provisioning template as a stopgap rollback — NEWID (957), NOT SOURCE_VMID: the rollback must keep SSH + the deploy key.
    for vmid, name in ((NEWID, QGA_BACKUP_NAME), (QGA_VMID, NAME)):
        proxmox_api("PUT", f"/nodes/{n}/qemu/{vmid}/config", data={"name": name})
    proxmox_api("PUT", f"/nodes/{n}/qemu/{QGA_VMID}/config", data={"tags": "template"})
    up = proxmox_api("POST", f"/nodes/{n}/qemu/{QGA_VMID}/template")
    wait_for_proxmox_task(n, up["data"])
    cfg = proxmox_api("GET", f"/nodes/{n}/qemu/{QGA_VMID}/config")["data"]
    if not any("base-" in str(v) for k, v in cfg.items() if k.startswith(("ide", "scsi", "sata", "virtio"))):
        raise SystemExit("conversion did not produce base- volumes — linked clones would fail")
    print(f"{QGA_VMID} sealed as template 'pfsense-provision' (qemu-guest-agent inside); "
          f"rollback = vmid {NEWID} '{QGA_BACKUP_NAME}' (swap the names back, destroy {QGA_VMID})")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "shot":
        print(console_screenshot(NEWID, sys.argv[2]))
    elif cmd in ("clone", "edit", "seal"):
        globals()[cmd]()
    elif cmd in ("agent-clone", "agent-install", "agent-seal"):
        globals()[cmd.replace("-", "_")]()
    else:
        raise SystemExit(__doc__)
