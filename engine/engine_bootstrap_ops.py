"""Scoring-engine bootstrap: Quotient clone/install, firewall + healthcheck, .env push."""

import base64
import re
import shlex
import time

from common.constants import RED_SEGMENT_SUBNET
from engine.engine_cmd_ops import (
    _retry_over_flaky_uplink,
    _run_engine_cmd,
    push_engine_secret,
    start_quotient,
)
from engine.engine_health_ops import gcp_docker_egress_pair, install_range_healthcheck
from estate import config


def _clone_quotient_cmd(quotient_ref):
# A 40-hex commit can't be `git clone --branch`ed, so it goes through fetch + checkout.
    url = "https://github.com/dbaseqp/Quotient.git"
    ref = (quotient_ref or "").strip()
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return (
            f"sudo mkdir -p /opt/quotient && cd /opt/quotient && "
            f"sudo git init -q && sudo git remote add origin {url} && "
            f"sudo git fetch --depth 1 origin {shlex.quote(ref)} && "
            f"sudo git checkout -q FETCH_HEAD && "
            f"sudo git submodule update --init --recursive"
        )
    if ref:
        return (f"sudo mkdir -p /opt/quotient && "
                f"sudo git clone --depth 1 --branch {shlex.quote(ref)} "
                f"--recurse-submodules {url} /opt/quotient "
                f"2>/dev/null || (cd /opt/quotient && sudo git submodule update --init --recursive)")
    return (f"sudo mkdir -p /opt/quotient && "
            f"sudo git clone --depth 1 --recurse-submodules {url} /opt/quotient "
            f"2>/dev/null || (cd /opt/quotient && sudo git submodule update --init --recursive)")


# Upstream is unpushable, so every clone gets the inject-detail fix re-applied here. The
# anchors are exact strings: a miss fails the build loudly rather than ship the bug.
_QUOTIENT_INJECTS_PY = r'''
import pathlib, sys
path = pathlib.Path(sys.argv[1])
legacy = "descPara.textContent = inject.Description"
fixed = (
    "const _tzDoc = new DOMParser().parseFromString(marked.parse(inject.Description), 'text/html'); "
    "_tzDoc.querySelectorAll('script,iframe,object,embed,link,meta,style').forEach(e => e.remove()); "
    "_tzDoc.querySelectorAll('*').forEach(e => [...e.attributes].forEach(a => "
    "(/^on/i.test(a.name) || (/^(href|src|xlink:href|formaction)$/i.test(a.name) && "
    "/^\\s*(javascript|data|vbscript):/i.test(a.value))) && e.removeAttribute(a.name))); "
    "descPara.replaceChildren(..._tzDoc.body.childNodes)"
)
dup = "from.textContent = inject.Title"
if not path.is_file():
    sys.exit(f"injects.html not found at {path}")
src = path.read_text(encoding="utf-8")
new = src.replace(legacy, fixed, 1) if legacy in src else src
new = "\n".join(line for line in new.split("\n") if line.strip() != dup)
if fixed not in new or dup in new:
    sys.exit(f"injects.html patch did not apply at {path} — anchor text changed upstream")
if new != src:
    path.write_text(new, encoding="utf-8")
    print("Quotient inject detail page patched (sanitized markdown + single title)")
else:
    print("Quotient inject detail page already patched — verified")
'''


def _patch_quotient_injects_cmd():
    blob = base64.b64encode(_QUOTIENT_INJECTS_PY.encode()).decode()
    return (f"echo '{blob}' | base64 -d | sudo python3 - "
            f"/opt/quotient/static/templates/pages/injects.html")


def bootstrap_scoring_engine(ctx, postgres_password, redis_password, quotient_ref=None):
    # Grow the root to the disk we sized before the packages/Docker/Quotient build.
    from guests.root_disk_ops import grow_root_command
    from common.utils import ctx_platform, dns_fix_cmd
    _run_engine_cmd(ctx, grow_root_command(), check=False, timeout=120,
                    step="grow engine root filesystem")
    # Override baked-in 8.8.8.8 resolver so apt/git work on networks that filter public DNS.
    _run_engine_cmd(ctx, dns_fix_cmd(ctx_platform(ctx)), timeout=60, step="fix engine DNS")
    # A flapping uplink makes apt give up inside one connection timeout; retries turn a blip
    # into a slower step instead of a dead deploy (same symptom as the compose build).
    _run_engine_cmd(ctx, "printf 'Acquire::Retries \"5\";\\nAcquire::http::Timeout \"30\";"
                         "\\nAcquire::https::Timeout \"30\";\\n' | "
                         "sudo tee /etc/apt/apt.conf.d/99flaky-uplink >/dev/null",
                    timeout=30, step="apt retry policy")
    _retry_over_flaky_uplink(ctx, (
        # unattended-upgrades holds the dpkg/archives locks past Lock::Timeout and re-fires
        # mid-upgrade; stopping the units alone let apt-daily-upgrade spawn apt-get between
        # the stop and our upgrade. So mask the units, kill their cgroups, poll until every
        # lock is free, then upgrade before install.
        "sudo systemctl mask --now unattended-upgrades.service apt-daily.service "
        "apt-daily-upgrade.service apt-daily.timer apt-daily-upgrade.timer 2>/dev/null; "
        "sudo systemctl kill --kill-whom=all unattended-upgrades.service "
        "apt-daily.service apt-daily-upgrade.service 2>/dev/null; "
        "for i in $(seq 1 60); do "
        "  if ! sudo fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock "
        "/var/cache/apt/archives/lock >/dev/null 2>&1 "
        "&& ! pgrep -x 'apt|apt-get|dpkg|unattended-upgr' >/dev/null; then break; fi; "
        "  sudo killall -9 apt-get apt dpkg unattended-upgrade 2>/dev/null; sleep 3; "
        "done; "
        "sudo rm -f /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/cache/apt/archives/lock 2>/dev/null; "
        "sudo dpkg --configure -a 2>/dev/null; "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 -f install -y 2>/dev/null; "
        # Retry apt on transient connection resets mid-download.
        "ok=0; for i in 1 2 3; do "
        "  if sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 update && "
        "     sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 upgrade -y && "
        "     sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y --fix-missing "
        # python3-paramiko is what the remote nakon deploy imports; baked in so a deploy
        # never pip-installs into the engine's system python.
        "       docker.io git curl python3-pip python3-paramiko apt-cacher-ng; "
        "  then ok=1; break; fi; sleep 15; "
        "done; test \"$ok\" = 1"
    ), timeout=1800, step="install engine packages")

    # apt-cacher-ng defaults to port 3142 on all interfaces; the boxes' gateway is the
    # engine's team-NIC address, so no listener change is needed.
    print("  Enabling apt-cacher-ng (package mirror cache for team boxes)...")
    _run_engine_cmd(ctx, (
        "printf 'PassThroughPattern: ^(bugs\\\\.debian\\\\.org|changelogs\\\\.ubuntu\\\\.com):443$\\n' "
        "| sudo tee /etc/apt-cacher-ng/zz_tezcatlipoca.conf >/dev/null && "
        "sudo systemctl enable --now apt-cacher-ng && "
        "sudo systemctl restart apt-cacher-ng && "
        "ss -ltn | grep -q ':3142 ' && echo '    apt-cacher-ng listening on 3142' "
        "|| echo '    WARNING: apt-cacher-ng not listening on 3142 yet'"
    ), check=False, timeout=60, step="enable apt-cacher-ng")

    print("  Installing Docker Compose v2 plugin...")
    # Write key with curl -o (not piped into tee) so a mid-download reset fails instead of leaving an empty key.
    _retry_over_flaky_uplink(ctx, (
        "set -e; "
        # Skip if already present in the template to avoid unnecessary CDN fetches.
        "if sudo docker compose version >/dev/null 2>&1 && command -v growpart >/dev/null 2>&1; then "
        "  echo '  docker compose v2 already present'; exit 0; "
        "fi; "
        # Prefer the distro archive package over Docker's CDN, which resets intermittently.
        "if sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y "
        "--fix-missing docker-compose-v2 >/dev/null 2>&1 && "
        "   sudo docker compose version >/dev/null 2>&1; then "
        "  echo '  docker compose v2 from the archive'; exit 0; "
        "fi; "
        "sudo install -m 0755 -d /etc/apt/keyrings; "
        "for i in 1 2 3; do "
        "  sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc && break; "
        "  sleep 5; "
        "done; "
        "sudo test -s /etc/apt/keyrings/docker.asc && "
        "sudo chmod a+r /etc/apt/keyrings/docker.asc && "
        "echo \"deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] "
        "https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo \"$VERSION_CODENAME\") stable\" "
        "| sudo tee /etc/apt/sources.list.d/docker.list > /dev/null && "
        # cloud-guest-utils provides growpart so the root fs expands into the 40 GB engine disk.
        # qemu-guest-agent belongs here too: a stock cloud image does not ship it, and baking it
        # into a hand-built base template is the alternative (infra/base_images.py).
        "sudo apt-get update && sudo apt-get install -y docker-compose-plugin cloud-guest-utils "
        "qemu-guest-agent"
    ), timeout=600, step="install docker compose v2 plugin")

    print("  Starting Docker (installed by the engine template)...")
    _run_engine_cmd(ctx, (
        "sudo systemctl start docker && sudo systemctl enable docker && sleep 2 && sudo docker version"
    ), timeout=30, step="start docker")

    print(f"  Cloning Quotient ({quotient_ref or 'default branch'})...")
    _retry_over_flaky_uplink(ctx, _clone_quotient_cmd(quotient_ref), timeout=600,
                             step="clone Quotient")

    _run_engine_cmd(ctx, _patch_quotient_injects_cmd(), timeout=30,
                    step="patch Quotient inject page")

    realized = _run_engine_cmd(ctx, "git -C /opt/quotient rev-parse HEAD 2>/dev/null || true",
                               check=False, timeout=10, capture=True, step="read Quotient HEAD")
    quotient_head = (realized.stdout or "").strip()

    push_quotient_env(ctx, postgres_password, redis_password)

    print("  Building Quotient Docker images...")
    # Retry over flaky uplinks; only the first attempt passes --no-cache so retries reuse finished layers.
    _retry_over_flaky_uplink(ctx, "cd /opt/quotient && sudo docker compose build",
                             step="compose build", timeout=1800, first_flags=" --no-cache")

    print("  Starting Quotient Docker containers...")
    start_quotient(ctx)

    _install_firewall_and_healthcheck(ctx)
    return {"quotient_head": quotient_head, "quotient_ref": quotient_ref or ""}


def _engine_mgmt_cidr(ctx):
    ip = ((ctx or {}).get("scoring_engine_ip")
          or config.active().engine.mgmt_ip or "")
    return ip.rsplit(".", 1)[0] + ".0/24" if "." in ip else "10.0.0.0/24"


def range_firewall_rules(ctx=None):
    """The engine's forwarding/ingress policy, one shell text used both immediately and by the timer.

    Four classes of leak are closed here, all asserted again by the healthcheck: team-to-team
    (existing), team-to-management/tailnet forwarding, blue-to-red (the red segment is an island
    too, and the red-segment rules' own timer must not be its only drop), and source spoofing (a
    team box sourcing the red segment). Ingress is a dedicated chain so Docker's own INPUT rules
    stay intact.
    """
    mgmt = _engine_mgmt_cidr(ctx)
    return (
        "iptables -P FORWARD ACCEPT\n"
        "iptables -C FORWARD -s 192.168.0.0/16 -d 192.168.0.0/16 -j DROP 2>/dev/null || "
        "iptables -I FORWARD 1 -s 192.168.0.0/16 -d 192.168.0.0/16 -j DROP\n"
        # The flat management L2 holds co-tenant infrastructure; team traffic must not reach it.
        "iptables -C FORWARD -s 192.168.0.0/16 -d 10.0.0.0/8 -j DROP 2>/dev/null || "
        "iptables -I FORWARD 1 -s 192.168.0.0/16 -d 10.0.0.0/8 -j DROP\n"
        "iptables -C FORWARD -s 192.168.0.0/16 -d 100.64.0.0/10 -j DROP 2>/dev/null || "
        "iptables -I FORWARD 1 -s 192.168.0.0/16 -d 100.64.0.0/10 -j DROP\n"
        # Blue -> red is dropped here as well as in the red chain: that chain is rebuilt
        # by red01's own 30s timer, and a dead/absent red timer must not reopen it.
        f"iptables -C FORWARD -s 192.168.0.0/16 -d {RED_SEGMENT_SUBNET} -j DROP 2>/dev/null || "
        f"iptables -I FORWARD 1 -s 192.168.0.0/16 -d {RED_SEGMENT_SUBNET} -j DROP\n"
        # A team box must not source the red segment: the kernel's loose rp_filter=2 allows it.
        "iptables -C FORWARD -m rpfilter --strict --invert -j DROP 2>/dev/null || "
        "iptables -I FORWARD 1 -m rpfilter --strict --invert -j DROP\n"
        "iptables -N RANGE-IN 2>/dev/null || true\n"
        "iptables -F RANGE-IN\n"
        "iptables -C INPUT -j RANGE-IN 2>/dev/null || iptables -I INPUT 1 -j RANGE-IN\n"
        "iptables -A RANGE-IN -i lo -j ACCEPT\n"
        "iptables -A RANGE-IN -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT\n"
        "iptables -A RANGE-IN -p icmp -j ACCEPT\n"
        f"iptables -A RANGE-IN -s {mgmt} -p tcp --dport 22 -j ACCEPT\n"
        f"iptables -A RANGE-IN -s {mgmt} -p tcp --dport 80 -j ACCEPT\n"
        "iptables -A RANGE-IN -s 192.168.0.0/16 -p tcp --dport 80 -j ACCEPT\n"
        "iptables -A RANGE-IN -s 192.168.0.0/16 -p tcp --dport 3142 -j ACCEPT\n"
        "iptables -A RANGE-IN -s 100.64.0.0/10 -p tcp --dport 80 -j ACCEPT\n"
        "iptables -A RANGE-IN -j DROP\n"
        "iptables -t nat -C POSTROUTING -s 192.168.0.0/16 ! -d 192.168.0.0/16 -j MASQUERADE 2>/dev/null || "
        "iptables -t nat -A POSTROUTING -s 192.168.0.0/16 ! -d 192.168.0.0/16 -j MASQUERADE\n"
    )


def _install_firewall_and_healthcheck(ctx):
    # gcp: the fabric drops egress whose source the NIC does not own, so Quotient's
    # containerized checks need their team-bound egress masked as the engine (live
    # gcp-acc21: every SMTP check timed out with :25 reachable from the engine host).
    gcp_egress = gcp_docker_egress_pair((ctx or {}).get("platform") or "proxmox")
    print("  Restoring network forwarding rules after Docker start...")
    acng_guard = (
        "if id -u apt-cacher-ng >/dev/null 2>&1; then "
        "for cidr in 127.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16; do "
        "iptables -C OUTPUT -m owner --uid-owner apt-cacher-ng -d \"$cidr\" -j REJECT 2>/dev/null || "
        "iptables -A OUTPUT -m owner --uid-owner apt-cacher-ng -d \"$cidr\" -j REJECT; "
        "done; fi"
    )
    ipv6_guard = (
        "sysctl -w net.ipv6.conf.all.forwarding=0 >/dev/null 2>&1 || true; "
        "ip6tables -P FORWARD DROP 2>/dev/null || true"
    )
    immediate_script = (
        "#!/bin/bash\nset -u\n"
        + range_firewall_rules(ctx)
        + f"{ipv6_guard}\n{acng_guard}\n"
        + (gcp_egress + "\n" if gcp_egress else "")
    )
    immediate_b64 = base64.b64encode(immediate_script.encode()).decode()
    _run_engine_cmd(ctx, (
            f"echo '{immediate_b64}' | base64 -d | sudo bash && "
            # MaxSessions 64 for the operator's ControlMaster multiplexing: every per-box
            # ProxyCommand shares one engine connection and the default 10 throttles it.
            "sudo sed -i -e 's/^#*AllowTcpForwarding.*/AllowTcpForwarding yes/' "
            "-e 's/^#*MaxSessions.*/MaxSessions 64/' "
            "-e 's/^#*MaxStartups.*/MaxStartups 30:30:100/' /etc/ssh/sshd_config && "
            "sudo systemctl reload sshd 2>/dev/null || true"
    ), timeout=15, step="restore forwarding rules")
    print("  Forwarding rules restored")

    print("  Installing range-firewall systemd unit + timer (keeps team NAT + isolation durable)...")
    firewall_script = (
        "#!/bin/bash\nset -u\n"
        + range_firewall_rules(ctx)
        + f"{ipv6_guard}\n{acng_guard}\n"
        + (gcp_egress + "\n" if gcp_egress else "")
    )
    firewall_service = (
        "[Unit]\n"
        "Description=Re-assert team NAT/forwarding + team-to-team isolation (Docker wipes it on restart)\n"
        "After=docker.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "ExecStart=/usr/local/sbin/range-firewall.sh\n"
    )
    firewall_timer = (
        "[Unit]\n"
        "Description=Periodically re-assert team NAT/forwarding + team-to-team isolation\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=30\n"
        "OnUnitActiveSec=30\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    firewall_script_b64 = base64.b64encode(firewall_script.encode()).decode()
    firewall_service_b64 = base64.b64encode(firewall_service.encode()).decode()
    firewall_timer_b64 = base64.b64encode(firewall_timer.encode()).decode()
    _run_engine_cmd(ctx, (
        f"echo '{firewall_script_b64}' | base64 -d | sudo tee /usr/local/sbin/range-firewall.sh > /dev/null && "
        "sudo chmod +x /usr/local/sbin/range-firewall.sh && "
        f"echo '{firewall_service_b64}' | base64 -d | sudo tee /etc/systemd/system/range-firewall.service > /dev/null && "
        f"echo '{firewall_timer_b64}' | base64 -d | sudo tee /etc/systemd/system/range-firewall.timer > /dev/null && "
        "sudo systemctl daemon-reload && sudo systemctl enable --now range-firewall.timer"
    ), timeout=30, step="install range-firewall unit+timer")
    print("  range-firewall.timer enabled (re-asserts NAT + isolation every 30s)")

    install_range_healthcheck(ctx)


def push_quotient_env(ctx, postgres_password, redis_password):
# Must precede compose up: the fresh postgres volume initializes with the credentials in this file.
    print("  Writing Quotient .env...")
    quotient_env = (
        f"POSTGRES_PASSWORD={postgres_password}\n"
        "POSTGRES_USER=engineuser\n"
        "POSTGRES_HOST=db\n"
        "POSTGRES_DB=engine\n"
        f"REDIS_PASSWORD={redis_password}\n"
    )
    # stdin, not the ssh argv: any same-uid process can read /proc/<pid>/cmdline.
    push_engine_secret(ctx, "/opt/quotient/.env", quotient_env,
                       step="write Quotient .env", timeout=10)
