"""Sliver C2 on the competition's C2 box — server install, operator profile, listeners and the transport port map the engine DNATs."""

import base64
import contextlib
import fcntl
import os
import re
import socket
import subprocess
from pathlib import Path

from common.utils import compfile_value, record_degradation

SLIVER_VERSION = "v1.7.8"
SLIVER_REPO = "https://github.com/BishopFox/sliver"
SERVER_NAME = "sliver-server_linux-amd64"
INSTALL_DIR = "/opt/sliver"
SERVER_BIN = f"{INSTALL_DIR}/sliver-server"
OPERATOR_CONFIG = "/etc/tlaloc/sliver.cfg"
DAEMON_PORT = 31337
# Sliver's Go importer is not re-entrant across concurrent Generate calls on one
# server, so parallel payload compilation uses additional build-only servers,
# each with its own HOME (separate .sliver data/source tree) and gRPC port.
BUILD_DAEMON_PORT_BASE = 31338
MAX_BUILD_SERVERS = 3
DEFAULT_BUILD_SERVERS = 1
# v1.7.8 has no QUIC transport; these are all of them.
TRANSPORTS = ("mtls", "http", "https", "dns", "wg", "named-pipe", "tcp-pivot")
# gateway port -> server port. DNS is the odd one: the implant resolver is
# pinned at 53, so the gateway takes 53 and the server keeps 5353.
PORTS = {
    "mtls": {"gateway": 8888, "server": 8888, "proto": "tcp"},
    "http": {"gateway": 8080, "server": 8080, "proto": "tcp"},
    "https": {"gateway": 8443, "server": 8443, "proto": "tcp"},
    "dns": {"gateway": 53, "server": 5353, "proto": "udp"},
    "wg": {"gateway": 51820, "server": 51820, "proto": "udp"},
}
DEFAULT_DNS_DOMAIN = "c2.sliver.range"
INSTALL_TIMEOUT = 2400
SHORT_TIMEOUT = 300


def sliver_enabled(comp_dir):
    raw = compfile_value(Path(comp_dir) / "Compfile", "red.c2") or ""
    engine = (compfile_value(Path(comp_dir) / "Compfile", "red.c2_engine")
              or "sliver").strip().lower()
    return engine == "sliver" and str(raw).strip().lower() not in (
        "off", "false", "0", "no", "mythic")


def c2_box_for(comp_dir, default_ip=None):
    raw = compfile_value(Path(comp_dir) / "Compfile", "red.c2_ip", "") or ""
    return str(raw).strip() or default_ip


def transport_ports():
    return {name: dict(value) for name, value in PORTS.items()}


def dns_domain_for(comp_dir, comp_id=None):
    raw = compfile_value(Path(comp_dir) / "Compfile", "red.c2_dns_domain", "") or ""
    if str(raw).strip():
        return str(raw).strip().strip(".").lower() + "."
    name = comp_id or Path(comp_dir).resolve().name
    safe = re.sub(r"[^a-z0-9-]", "-", str(name).lower()).strip("-") or "range"
    return f"c2.{safe}.range."


def c2_plan(comp_dir, *, red_ip=None, comp_id=None):
    comp_id = comp_id or Path(comp_dir).resolve().name
    box = c2_box_for(comp_dir, default_ip=red_ip)
    ports = transport_ports()
    return {"box": box, "operation": comp_id,
            "domain": dns_domain_for(comp_dir, comp_id),
            "ports": ports, "daemon_port": DAEMON_PORT}


def build_server_count(comp_dir):
    """Extra build-only Sliver servers beside the main C2 server.

    The main server owns the listeners and callbacks; these only run Generate, so
    each gets its own HOME/port and never binds the transport ports."""
    raw = compfile_value(Path(comp_dir) / "Compfile", "red.c2_build_servers", "")
    try:
        count = int(str(raw).strip()) if str(raw).strip() else DEFAULT_BUILD_SERVERS
    except ValueError:
        count = DEFAULT_BUILD_SERVERS
    return max(0, min(MAX_BUILD_SERVERS, count))


def build_server_specs(comp_dir, box_ip=None):
    return [{"index": i,
             "port": BUILD_DAEMON_PORT_BASE + i,
             "home": f"/root/.sliver-build-{i + 1}",
             "operator_config": f"/etc/tlaloc/sliver-build-{i + 1}.cfg",
             "unit": f"sliver-build-{i + 1}.service"}
            for i in range(build_server_count(comp_dir))]


def build_servers_block(box_ip, specs):
    return [{"port": spec["port"],
             "operator_config": spec["operator_config"],
             "base_url": f"https://{box_ip}:{spec['port']}"}
            for spec in specs]


def _build_unit(box_ip, spec):
    return f"""[Unit]
Description=Sliver C2 build server {spec['index'] + 1}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=HOME={spec['home']}
WorkingDirectory=/opt/sliver
ExecStart=/opt/sliver/sliver-server daemon --lhost {box_ip} --lport {spec['port']}
Restart=always
RestartSec=5
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
"""


def sliver_c2_block(comp_dir, *, server, operation, domain, ports,
                    spread=None, callback_wait=None, build_servers=None,
                    gateway_octet=None):
    block = {"engine": "sliver", "enabled": True, "operation": operation,
             "base_url": f"https://{server}:{DAEMON_PORT}",
             "operator_config": OPERATOR_CONFIG, "dns_domain": domain,
             "transports": ports}
    if gateway_octet:
        # Implants dial the engine's team-side address; it is .1 on proxmox and .2 where the
        # fabric owns .1 (gcp), where a .1 callback went to the VPC gateway and every
        # implant's check-in was lost (live 2026-11-29, scrim-one-gcp).
        block["gateway_octet"] = str(gateway_octet)
    if build_servers:
        block["build_servers"] = list(build_servers)
    if spread:
        block["implant_spread"] = spread
    if callback_wait:
        block["callback_wait_sec"] = int(callback_wait)
    return block


def _run(ssh_key, box_ip, script, *, runner=None, timeout=SHORT_TIMEOUT):
    blob = base64.b64encode(script.encode()).decode()
    argv = ["ssh", "-i", str(ssh_key), "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=15",
            f"sysadmin@{box_ip}", f"echo {blob} | base64 -d | sudo -n bash"]
    runner = runner or _default_runner
    return runner(argv, timeout=timeout)


def install_script(box_ip, specs=(), bind_ip=None):
    url = f"{SLIVER_REPO}/releases/download/{SLIVER_VERSION}/{SERVER_NAME}"
    units, ports = ["sliver.service"], [DAEMON_PORT]
    extras = ""
    for spec in specs:
        units.append(spec["unit"])
        ports.append(spec["port"])
        extras += (f"mkdir -p {spec['home']}\n"
                   f"chmod 700 {spec['home']}\n"
                   f"HOME={spec['home']} {SERVER_BIN} unpack --force >/dev/null\n"
                   f"cat > /etc/systemd/system/{spec['unit']} <<'EOF'\n"
                   f"{_build_unit(bind_ip or box_ip, spec)}EOF\n")
    wait = "".join(
        f"for _ in $(seq 1 300); do ss -ltn | grep -q ':{port} ' && break; sleep 2; done\n"
        f"ss -ltn | grep -q ':{port} ' || {{ journalctl -u {unit} -n 30 --no-pager >&2 || true; exit 1; }}\n"
        for unit, port in zip(units, ports))
    return f"""set -e
mkdir -p {INSTALL_DIR} /etc/tlaloc
# Build scratch from a killed c2-prep survives and makes the next Generate fail
# with "rename import dir: target exists"; the Go build cache is elsewhere.
rm -rf /root/.sliver/slivers
if [ ! -x {SERVER_BIN} ]; then
  curl -fsSL --retry 3 --retry-delay 5 -o {SERVER_BIN}.tmp {url}
  chmod 755 {SERVER_BIN}.tmp
  mv {SERVER_BIN}.tmp {SERVER_BIN}
fi
# Unpack the Go/garble assets before the first Generate: a fresh daemon that
# answers the port but has not unpacked yet rejects windows/amd64 as an
# "invalid compiler target" (live 2026-11-12, parallel prep).
{SERVER_BIN} unpack --force >/dev/null
cat > /etc/systemd/system/sliver.service <<'EOF'
[Unit]
Description=Sliver C2 server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/sliver
ExecStart=/opt/sliver/sliver-server daemon --lhost {bind_ip or box_ip} --lport {DAEMON_PORT}
Restart=always
RestartSec=5
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF
{extras}systemctl daemon-reload
systemctl enable sliver.service
{_boot_off(units[1:])}systemctl restart {" ".join(units)}
{wait}exit 0
"""


def _boot_off(units):
    """Build servers run on demand, never at boot: they share the main server's database, so
    one enabled at boot restores the transport listeners beside it and wins the ports."""
    if not units:
        return ""
    return ("systemctl disable " + " ".join(units) + " >/dev/null 2>&1 || true\n")


def build_servers_script(box_ip, specs, bind_ip=None):
    """Start build-only servers beside an already-running main daemon."""
    if not specs:
        return "true"
    units = [spec["unit"] for spec in specs]
    ports = [spec["port"] for spec in specs]
    writes = "".join(
        f"mkdir -p {spec['home']}\nchmod 700 {spec['home']}\n"
        f"HOME={spec['home']} {SERVER_BIN} unpack --force >/dev/null\n"
        f"cat > /etc/systemd/system/{spec['unit']} <<'EOF'\n"
        f"{_build_unit(bind_ip or box_ip, spec)}EOF\n" for spec in specs)
    wait = "".join(
        f"for _ in $(seq 1 300); do ss -ltn | grep -q ':{port} ' && break; sleep 2; done\n"
        f"ss -ltn | grep -q ':{port} ' || {{ journalctl -u {unit} -n 30 --no-pager >&2 || true; exit 1; }}\n"
        for unit, port in zip(units, ports))
    return (f"set -e\n{writes}systemctl daemon-reload\n"
            f"{_boot_off(units)}systemctl restart {' '.join(units)}\n"
            f"{wait}exit 0\n")


def operator_script(box_ip, specs=(), dial_ip=None):
    # The operator profile is created ON the box, so its --lhost must be reachable from
    # there (loopback behind NAT), not the public address an external operator would use.
    dial_ip = dial_ip or box_ip
    extra = ""
    for spec in specs:
        extra += (f"rm -f {spec['operator_config']}\n"
                  f"HOME={spec['home']} {SERVER_BIN} operator "
                  f"--name tlaloc-build-{spec['index'] + 1} --lhost {dial_ip} "
                  f"--lport {spec['port']} --permissions all "
                  f"--save {spec['operator_config']} >/dev/null\n"
                  f"chmod 600 {spec['operator_config']}\n"
                  f"test -s {spec['operator_config']}\n")
    return f"""set -e
rm -f {OPERATOR_CONFIG}
{SERVER_BIN} operator --name tlaloc --lhost {dial_ip} --lport {DAEMON_PORT} \
  --permissions all --save {OPERATOR_CONFIG} >/dev/null
chmod 600 {OPERATOR_CONFIG}
test -s {OPERATOR_CONFIG}
{extra}"""


def build_operator_script(box_ip, spec, dial_ip=None):
    dial_ip = dial_ip or box_ip
    return f"""set -e
rm -f {spec['operator_config']}
HOME={spec['home']} {SERVER_BIN} operator --name tlaloc-build-{spec['index'] + 1} \
  --lhost {dial_ip} --lport {spec['port']} --permissions all \
  --save {spec['operator_config']} >/dev/null
chmod 600 {spec['operator_config']}
test -s {spec['operator_config']}
"""


def prepare_sliver(comp_dir, *, box_ip, ssh_user, ssh_key, runner=None,
                   plan=None, log=print, bind_ip=None):
    # `bind_ip` set means the address is NAT'd (gcp): daemons bind wildcard and everything
    # that dials FROM THE BOX uses loopback instead of the public address.
    dial = "127.0.0.1" if bind_ip else None
    comp_dir = Path(comp_dir)
    runner = runner or _default_runner
    plan = plan or c2_plan(comp_dir, red_ip=box_ip)
    specs = build_server_specs(comp_dir, box_ip)
    result = {"ok": False, "box": str(box_ip), "engine": "sliver",
              "version": SLIVER_VERSION, "reached": [], "degradations": [],
              "c2": None, "environment": {"sshd": True, "sliver": False},
              "server": SERVER_BIN, "operator_config": OPERATOR_CONFIG,
              "build_servers": build_servers_block(box_ip, specs),
              "ports": plan["ports"], "domain": plan["domain"]}
    if not box_ip:
        result["degradations"].append("no C2 box: red.c2_ip unset and red01 unknown")
        return result

    with sliver_lock(box_ip):
        running = sliver_running(ssh_key, box_ip, runner=runner)
        if running:
            # A scrim's stage_red calls phase 7 again on a live range: restarting
            # the daemon would kill every checked-in implant. Build-only servers
            # carry no implants, so they may be (re)started beside it.
            result["reached"].append("install (already running)")
            result["install_output"] = "skipped: daemon answers on 31337"
            if specs:
                proc = _run(ssh_key, box_ip, build_servers_script(box_ip, specs, bind_ip),
                            runner=runner, timeout=INSTALL_TIMEOUT)
                result["reached"].append("build servers")
                result["build_servers_output"] = _tail(proc, 800)
                if getattr(proc, "returncode", 1) != 0:
                    result["degradations"].append(
                        f"sliver build servers: {_tail(proc)}")
                    return result
        else:
            proc = _run(ssh_key, box_ip, install_script(box_ip, specs, bind_ip), runner=runner,
                        timeout=INSTALL_TIMEOUT)
            result["reached"].append("install")
            result["install_output"] = _tail(proc, 1200)
            if getattr(proc, "returncode", 1) != 0:
                result["degradations"].append(f"sliver server install: {_tail(proc)}")
                return result

        # A NAT'd box's profile may exist from an earlier attempt that baked the public
        # address into it; that address is undialable from the box, so regenerate instead of
        # trusting presence (live 2026-11-29, scrim-one-gcp: "operator (present)" then
        # "tcp handshaker shutdown" on 104.197.76.67:31337).
        main_present = dial is None and _remote_ok(ssh_key, box_ip,
                                                   f"test -s {OPERATOR_CONFIG}", runner=runner)
        if running and main_present:
            result["reached"].append("operator (present)")
            result["operator_output"] = "skipped: operator profile exists"
            for spec in specs:
                if _remote_ok(ssh_key, box_ip,
                              f"test -s {spec['operator_config']}", runner=runner):
                    continue
                proc = _run(ssh_key, box_ip, build_operator_script(box_ip, spec, dial),
                            runner=runner, timeout=SHORT_TIMEOUT)
                result["reached"].append(f"build operator {spec['index'] + 1}")
                if getattr(proc, "returncode", 1) != 0:
                    result["degradations"].append(
                        f"sliver build operator {spec['index'] + 1}: {_tail(proc)}")
                    return result
        else:
            proc = _run(ssh_key, box_ip, operator_script(box_ip, specs, dial), runner=runner,
                        timeout=SHORT_TIMEOUT)
            result["reached"].append("operator")
            result["operator_output"] = _tail(proc, 600)
            if getattr(proc, "returncode", 1) != 0:
                result["degradations"].append(f"sliver operator config: {_tail(proc)}")
                return result

    spread = compfile_value(comp_dir / "Compfile", "red.c2_implant_spread", "") or ""
    wait = compfile_value(comp_dir / "Compfile", "red.c2_callback_wait_sec", "") or ""
    # The config's base_url is DIALED by tlaloc ON the box: a NAT'd public address is not
    # reachable from the box itself (gcp has no hairpin), so a wildcard-bind deployment
    # dials loopback there while external operators keep the public address.
    result["c2"] = sliver_c2_block(comp_dir, server=dial or box_ip,
                                   operation=plan["operation"],
                                   domain=plan["domain"], ports=plan["ports"],
                                   spread=str(spread).strip() or None,
                                   callback_wait=str(wait).strip() or None,
                                   build_servers=result["build_servers"],
                                   gateway_octet="2" if bind_ip else None)
    result["environment"] = {"sshd": True, "sliver": True}
    result["ok"] = not result["degradations"]
    if log:
        log(f"  sliver      : {'ok' if result['ok'] else 'DEGRADED'} on {box_ip} "
            f"— reached {', '.join(result['reached']) or 'nothing'}, "
            f"transport ports {', '.join(str(p['gateway']) for p in plan['ports'].values())}, "
            f"build servers {len(specs)}")
    return result


def apply_c2_to_config(config_path, c2_block):
    """The deploy renders the config first and pushes later, so the C2 step must merge into that same file."""
    import yaml
    path = Path(config_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    section = data.setdefault("c2", {})
    if not isinstance(section, dict):
        section = {}
        data["c2"] = section
    section.update(c2_block or {})
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def sliver_running(ssh_key, box_ip, *, runner=None):
    """Check over SSH so a management-network ACL cannot make a live daemon look absent."""
    return _remote_ok(ssh_key, box_ip, "ss -ltn | grep -q ':31337 '", runner=runner)


def _remote_ok(ssh_key, box_ip, command, *, runner=None):
    proc = _run(ssh_key, box_ip, command, runner=runner, timeout=SHORT_TIMEOUT)
    return getattr(proc, "returncode", 1) == 0


def sliver_answering(box_ip, timeout=3):
    try:
        with socket.create_connection((str(box_ip), DAEMON_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def sliver_lock_path(box_ip):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(box_ip))
    return Path.home() / ".tezcatlipoca" / "locks" / f"sliver-{safe}.lock"


@contextlib.contextmanager
def sliver_lock(box_ip):
    """Serialize one C2 box's install/configure sequence across processes."""
    path = sliver_lock_path(box_ip)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield path
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def degrade(result, where):
    for item in result.get("degradations") or []:
        record_degradation(f"sliver_{where}", str(item)[:400])


def _tail(proc, n=300):
    return ((getattr(proc, "stdout", "") or "")
            + (getattr(proc, "stderr", "") or ""))[-n:]


def _default_runner(argv, **kwargs):
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    if "env" not in kwargs:
        kwargs["env"] = {k: v for k, v in os.environ.items()
                         if k not in _STRIPPED_ENV}
    return subprocess.run(argv, **kwargs)


# Sliver is third-party: never leak the Proxmox token or dashboard bearers into it
_STRIPPED_ENV = ("TEZ_PROXMOX_API_TOKEN", "TEZ_OPS_TOKEN", "TEZ_DASHBOARD_TOKENS")
