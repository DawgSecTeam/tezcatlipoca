"""AD forest promotion and domain-join orchestration."""

import base64
import contextlib
import json
import shlex
import time
from pathlib import Path

from common.constants import WINDOWS_ADMIN_USER
from nakonops.nakon_run_ops import _run_single_nakon_config
from infra.guest_exec import (guest_agent_exec_root, guest_agent_exec_windows, wait_for_guest_agent,)
from common.targets import box_index, vm_id_for
from common.windows_ops import (
    dns_repoint_windows_box,
    is_windows_template,
    ssh_windows,
    wait_for_adws,
    wait_for_dc_dns,
    wait_for_windows_sshd,
)
from common.ssh_ops import ssh_via_gateway
from common.timing import timed
from common.utils import PRINT_LOCK, compfile_value, ps_quote, run_concurrent
from estate import config


JOIN_ATTEMPTS = 3
JOIN_RETRY_WAIT = 60


def team_domain(comp_dir, identifier):
# Compfile knobs domain_prefix/domain_suffix ('mira-{team}.corp.sus'); default team<identifier>.local.
    prefix = compfile_value(Path(comp_dir) / "Compfile", "domain_prefix", "team")
    suffix = compfile_value(Path(comp_dir) / "Compfile", "domain_suffix", ".local")
    return f"{prefix}{identifier}{suffix}"


def _realm_probe_cmd(domain):
# The whole grep pattern is quoted as one word: a quote, space or ';' in the domain must stay
# inside the regex, not become shell command text (Compfile values are competition-authored).
    pattern = shlex.quote(f"domain-name: *{domain}")
    return f"realm list 2>/dev/null | grep -qi {pattern} && echo JOINED || echo NOT"


def _is_alpine_template(template):
    return "alpine" in (template or "").lower()


def _alpine_probe_cmd():
# Alpine has no realmd/sssd package in the stable repositories; the join is Samba's
# net ads join and its test is root-only (the machine secrets live in /var/lib/samba/private).
    return ("if [ \"$(id -u)\" -eq 0 ]; then net ads testjoin >/dev/null 2>&1; "
            "else sudo -n net ads testjoin >/dev/null 2>&1; fi "
            "&& echo JOINED || echo NOT")


def _alpine_join_script(domain, dc_ip, admin_user, admin_pass, box_hostname, member_ip):
    realm = domain.upper()
    workgroup = realm.split(".", 1)[0][:15]
    box_hostname = shlex.quote(str(box_hostname or ""))
    dc_ip = shlex.quote(str(dc_ip))
    member_ip = shlex.quote(str(member_ip))
    admin_user = shlex.quote(str(admin_user))
    password_b64 = base64.b64encode(str(admin_pass).encode()).decode()
    krb5 = f"""[libdefaults]
    default_realm = {realm}
    dns_lookup_realm = false
    dns_lookup_kdc = true
[realms]
    {realm} = {{
        kdc = {dc_ip}
    }}
[domain_realm]
    .{domain} = {realm}
    {domain} = {realm}
"""
    smb = f"""[global]
    workgroup = {workgroup}
    realm = {realm}
    security = ads
    dns proxy = no
    kerberos method = secrets and keytab
"""
    return f"""#!/bin/sh
set -eu
umask 077
apk add --no-cache krb5 samba-common samba-common-tools samba-client >/dev/null
HOST=$(hostname -s 2>/dev/null || hostname)
if [ -n {box_hostname} ] && {{ [ "$HOST" = "localhost" ] || [ "$HOST" = "localhost.localdomain" ] || [ -z "$HOST" ]; }}; then
    printf '%s\n' {box_hostname} > /etc/hostname
    hostname {box_hostname}
    HOST={box_hostname}
fi
mkdir -p /etc/samba /var/lib/samba/private /var/cache/samba /var/log/samba /var/run/samba
if ! grep -qx "nameserver {dc_ip}" /etc/resolv.conf 2>/dev/null; then
    tmp=$(mktemp)
    printf 'nameserver %s\n' {dc_ip} > "$tmp"
    [ -f /etc/resolv.conf ] && cat /etc/resolv.conf >> "$tmp" || true
    cat "$tmp" > /etc/resolv.conf
    rm -f "$tmp"
fi
if ! grep -qw "$HOST" /etc/hosts 2>/dev/null; then
    printf '%s %s.%s %s\n' {member_ip} "$HOST" {shlex.quote(domain)} "$HOST" >> /etc/hosts
fi
cat > /etc/krb5.conf <<'TZKRB'
{krb5}TZKRB
cat > /etc/samba/smb.conf <<'TZSMB'
{smb}TZSMB
PASS_FILE=/run/tz-ad-join.$$
trap 'rm -f "$PASS_FILE"' EXIT
printf '%s' '{password_b64}' | base64 -d > "$PASS_FILE"
chmod 600 "$PASS_FILE"
PASSWD_FILE="$PASS_FILE" net ads join -U {admin_user} --no-dns-updates >/tmp/tz-ad-join.out 2>&1 || {{
    rc=$?
    cat /tmp/tz-ad-join.out >&2
    rm -f /tmp/tz-ad-join.out
    exit "$rc"
}}
rm -f /tmp/tz-ad-join.out
net ads testjoin >/dev/null 2>&1
"""


def _join_alpine_member(engine_ctx, member_ip, domain, dc_ip, admin_user, admin_pass,
                        box_hostname, box_user, timeout=900):
    script = _alpine_join_script(domain, dc_ip, admin_user, admin_pass,
                                 box_hostname, member_ip)
    result = ssh_via_gateway(
        engine_ctx, member_ip, f"sudo sh -c {shlex.quote(script)}",
        timeout=timeout, user=box_user)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:240]
        raise RuntimeError(f"Alpine AD join failed (rc={result.returncode}): {detail}")


def _disable_complexity_script(domain):
# PowerShell single-quoted literal (ps_quote doubles the quote): a double-quoted form would
# expand $() / backticks out of a competition-authored domain.
    return (f"Set-ADDefaultDomainPasswordPolicy -Identity {ps_quote(domain)} "
            "-ComplexityEnabled $false")


def _dc_promoted(node, dc_vmid, domain, marker_present, *, engine_ctx=None, box_ip=None,
                 box_user=None):
    script = "$cs = Get-WmiObject Win32_ComputerSystem; \"$($cs.DomainRole)|$($cs.Domain)\""
    try:
        # gcp has no PVE guest agent — the deploy key over sshd is the box's channel there.
        if engine_ctx is not None:
            r = ssh_windows(engine_ctx, box_ip, script, user=box_user, timeout=60)
            rc, out = r.returncode, r.stdout
        else:
            rc, out, _ = guest_agent_exec_windows(node, dc_vmid, script, timeout=60)
        role, _, dom = (out or "").strip().partition("|")
        promoted = rc == 0 and role.isdigit() and int(role) >= 4 and dom.lower() == domain.lower()
        if marker_present and not promoted:
            print(f"      (stale ADDS marker for {domain} ignored — the DC is not promoted)")
        return promoted
    except Exception as e:
        print(f"      (DC promotion probe failed: {e} — trusting the local marker)")
        return marker_present


def _probe_joined(node, member_box, member_vmid, domain, *, member_ip=None, engine_ctx=None,
                  box_user=None):
# Live membership probe via the guest agent; joins are not idempotent, so resumes skip joined members.
    if is_windows_template(member_box["template"]):
        script = ("(Get-WmiObject Win32_ComputerSystem).PartOfDomain; "
                  "(Get-WmiObject Win32_ComputerSystem).Domain")
        try:
            if engine_ctx is not None:
                r = ssh_windows(engine_ctx, member_ip, script, user=box_user, timeout=60)
                rc, out = r.returncode, r.stdout
            else:
                rc, out, _ = guest_agent_exec_windows(node, member_vmid, script, timeout=60)
            lines = [l.strip() for l in (out or "").splitlines() if l.strip()]
            return len(lines) >= 1 and lines[0].lower() == "true" \
                and len(lines) >= 2 and lines[1].lower() == domain.lower()
        except Exception as e:
            print(f"      (membership probe failed, will attempt join: {e})")
            return False
    probe = (_alpine_probe_cmd() if _is_alpine_template(member_box.get("template"))
             else _realm_probe_cmd(domain))
    if (engine_ctx or {}).get("platform") != "gcp":
        try:
            rc, out, _ = guest_agent_exec_root(
                node, member_vmid, probe, timeout=60)
            if "JOINED" in (out or ""):
                return True
        except Exception as e:
            print(f"      (membership probe via agent failed, trying SSH: {e})")
    # SELinux confines qemu-guest-agent on RHEL-family images (Rocky 9: no realm on PATH,
    # systemd D-Bus denied), so the agent's "NOT" is not evidence of a failed join.
    if member_ip and engine_ctx:
        try:
            r = ssh_via_gateway(
                engine_ctx, member_ip, probe, timeout=60,
                user=box_user or "ubuntu")
            return "JOINED" in (r.stdout or "")
        except Exception as e:
            print(f"      (membership probe failed over SSH too: {e})")
    return False


def password_trips_ad_complexity(username, password, full_name=""):
# AD's default complexity rejects a password containing the account name or any 3+ char token of
# the display name (the CDE packet's `Red123!` for `Red`).
    low = password.lower()
    tokens = [username] + [t for t in full_name.replace(",", " ").split()]
    return any(len(t) >= 3 and t.lower() in low for t in tokens)


def deploy_domain_configs(teams, boxes, comp_dir, nakon_config_path, key, scoring_user,
                          scoring_ip, box_password, promote_dc=True, force_member_join=False,
                          engine_ctx=None):
# force_member_join bypasses the members' "already joined" self-report: a reset DC re-promoted a
# fresh AD database, so a member's trust is unknown to the new DC.
# engine_ctx is the running engine's connection dict: on gcp it is the ONLY channel to a box
# (there is no PVE guest agent), so every guest-agent call below has an ssh form.
    roles_path = comp_dir / "domain_roles.json"
    if not roles_path.exists():
        return
    roles = json.loads(roles_path.read_text())
    if not roles:
        return
    gcp = (engine_ctx or {}).get("platform") == "gcp"
    box_user = (engine_ctx or {}).get("box_username") or "ubuntu"

    def _box_ready(ip, timeout):
        # sshd answering through the engine is the gcp readiness proof (post-promotion and
        # post-join reboots both leave a box that accepts the hop long before ADWS answers).
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if ssh_windows(engine_ctx, ip, "exit 0", user=box_user,
                               timeout=30).returncode == 0:
                    return True
            except Exception:
                pass
            time.sleep(15)
        return False

    # Each team may live on its own host: the guest-agent channel is node-scoped, so every
    # per-box call resolves the box's own node (the frozen roster knows it).
    from common.targets import target_nodes
    default_node = config.active().proxmox.node
    box_nodes = target_nodes(comp_dir)
    all_machines = {m["name"]: m for m in json.loads(nakon_config_path.read_text())["machines"]}
    dc_box = next((b for b in boxes if roles.get(b["name"]) == "dc"), None)
    member_boxes = [b for b in boxes if roles.get(b["name"]) == "member"]
    if dc_box is None:
        print("  WARNING: domain_roles.json has no 'dc' box — skipping domain configuration.")
        return
    packet_accounts = []
    accounts_path = comp_dir / "domain_accounts.json"
    if accounts_path.exists():
        try:
            packet_accounts = json.loads(accounts_path.read_text()).get("accounts") or []
        except (OSError, ValueError) as e:
            print(f"  WARNING: could not read domain_accounts.json ({e}) — no packet AD "
                  "accounts will be planted")

    def _deploy_team_domains(item):
        team_key, team = item
        node = box_nodes.get((team_key, dc_box["name"])) or default_node
        identifier = team["identifier"]
        domain = team_domain(comp_dir, identifier)
        dc_machine_name = f"{dc_box['name']}-team{identifier}"
        dc_machine = all_machines.get(dc_machine_name)
        if dc_machine is None:
            with PRINT_LOCK:
                print(f"  WARNING: {team_key}: machine {dc_machine_name} not in nakon config — "
                      f"skipping domain setup for this team")
            return
        dc_vmid = vm_id_for(identifier, box_index(boxes, dc_box["name"]))
        dc_ip = dc_machine["ip"]

        if not promote_dc:
            with PRINT_LOCK:
                print(f"  [{team_key}] DC {dc_box['name']} left as-is — (re)joining member "
                      f"box(es) to existing {domain}...")
        else:
            if _dc_promoted(node, dc_vmid, domain,
                            (comp_dir / f".nakon-domain-{team_key}-adds.json").exists(),
                            engine_ctx=engine_ctx if gcp else None, box_ip=dc_ip,
                            box_user=box_user):
                with PRINT_LOCK:
                    print(f"  [{team_key}] DC {dc_box['name']} already serves {domain} — "
                          f"skipping promotion (resume)")
            else:
                with PRINT_LOCK:
                    print(f"  [{team_key}] Promoting {dc_box['name']} ({dc_ip}) to a new AD "
                          f"forest ({domain})...")
                with timed(comp_dir, 7, "domain_adds", team_key):
                    adds_cfg = [{"name": "ADDS", "vars": {"domain": domain, "dsrm_password": box_password}}]
                    try:
                        _run_single_nakon_config(
                            dc_machine, adds_cfg, key, scoring_user, scoring_ip,
                            comp_dir, tag=f"{team_key}-adds",
                        )
                    except RuntimeError:
                        # Install-WindowsFeature AD-Domain-Services returns SuccessRestartNeeded
                        # when the box has a pending reboot, leaving ADDSDeployment unloaded until
                        # after a restart. Reboot once and retry the promotion.
                        with PRINT_LOCK:
                            print(f"    [{team_key}] ADDS failed (likely pending reboot for "
                                  f"AD-Domain-Services) — rebooting {dc_box['name']} and retrying once...")
                        if gcp:
                            with contextlib.suppress(Exception):
                                ssh_windows(engine_ctx, dc_ip, "Restart-Computer -Force",
                                            user=box_user, timeout=30)
                            time.sleep(30)
                            _box_ready(dc_ip, 600)
                        else:
                            with contextlib.suppress(Exception):
                                guest_agent_exec_windows(node, dc_vmid, "Restart-Computer -Force", timeout=30)
                            time.sleep(30)
                            wait_for_guest_agent(node, dc_vmid, timeout=600)
                            wait_for_windows_sshd(node, dc_vmid, timeout=180)
                        _run_single_nakon_config(
                            dc_machine, adds_cfg, key, scoring_user, scoring_ip,
                            comp_dir, tag=f"{team_key}-adds-retry",
                        )
                with PRINT_LOCK:
                    print(f"    Waiting for {dc_box['name']} to reboot and come back (AD DS "
                          f"promotion is slow — budgeting up to 20 min)...")
                if gcp:
                    # GCP has no PVE guest agent; wait for SSH with the deploy key instead.
                    if not _box_ready(dc_ip, 1200):
                        with PRINT_LOCK:
                            print(f"  WARNING: {dc_box['name']} never answered SSH after ADDS — "
                                  f"skipping the rest of {team_key}'s domain setup")
                        return
                    domain_sid = wait_for_adws(node, dc_vmid, engine_ctx=engine_ctx,
                                               box_ip=dc_ip, box_user=box_user)
                else:
                    if not wait_for_guest_agent(node, dc_vmid, timeout=1200):
                        with PRINT_LOCK:
                            print(f"  WARNING: {dc_box['name']} guest agent never came back after "
                                  f"ADDS — skipping the rest of {team_key}'s domain setup")
                        return
                    wait_for_windows_sshd(node, dc_vmid, timeout=180)
                    domain_sid = wait_for_adws(node, dc_vmid)
                with PRINT_LOCK:
                    if domain_sid:
                        print(f"  [{team_key}] {domain} is up (DomainSID {domain_sid})")
                    else:
                        print(f"  WARNING: [{team_key}] AD Web Services never answered on "
                              f"{dc_box['name']} — AD-flavored plants will likely fail")

            # Keyed on their OWN marker: a resume finding the domain up would otherwise skip these.
            if (comp_dir / f".nakon-domain-{team_key}-ad-misconfigs.json").exists():
                with PRINT_LOCK:
                    print(f"  [{team_key}] AD misconfigs already planted (resume marker)")
            else:
                with PRINT_LOCK:
                    print(f"  [{team_key}] Planting AD-flavored misconfigs on {dc_box['name']}...")
                _run_single_nakon_config(
                    dc_machine,
                    [
                        {"name": "Add User Account", "vars": {
                            "username": "svc-support", "password": box_password,
                            "full_name": "IT Support", "domain_address": domain,
                        }},
                        {"name": "Elevate User Account", "vars": {"username": "svc-support"}},
                        {"name": "Disable System Firewall"},
                        {"name": "Removing all auditing"},
                    ],
                    key, scoring_user, scoring_ip, comp_dir, tag=f"{team_key}-ad-misconfigs",
                    strict=False,
                )

            if packet_accounts:
                if (comp_dir / f".nakon-domain-{team_key}-ad-accounts.json").exists():
                    with PRINT_LOCK:
                        print(f"  [{team_key}] packet AD accounts already planted (resume marker)")
                else:
                    if any(password_trips_ad_complexity(
                            a["username"], a["password"], a.get("full_name") or "")
                            for a in packet_accounts):
                        # The packet publishes these passwords, so the policy yields, not the passwords.
                        with PRINT_LOCK:
                            print(f"  [{team_key}] packet passwords break AD complexity — "
                                  f"disabling ComplexityEnabled on {domain}")
                        script = _disable_complexity_script(domain)
                        if gcp:
                            ssh_windows(engine_ctx, dc_ip, script, user=box_user, timeout=120)
                        else:
                            guest_agent_exec_windows(node, dc_vmid, script, timeout=120)
                    pins = []
                    for acct in packet_accounts:
                        pins.append({"name": "Add User Account", "vars": {
                            "username": acct["username"], "password": acct["password"],
                            "full_name": acct.get("full_name") or acct["username"],
                            "domain_address": domain,
                        }})
                        if acct.get("admin"):
                            pins.append({"name": "Elevate User Account",
                                         "vars": {"username": acct["username"]}})
                    with PRINT_LOCK:
                        print(f"  [{team_key}] Planting {len(packet_accounts)} packet AD "
                              f"account(s) on {dc_box['name']}...")
                    _run_single_nakon_config(
                        dc_machine, pins,
                        key, scoring_user, scoring_ip, comp_dir,
                        tag=f"{team_key}-ad-accounts", strict=False)

        if member_boxes:
            with PRINT_LOCK:
                print(f"  [{team_key}] Waiting for {dc_box['name']}'s DNS to serve {domain}...")
            if not wait_for_dc_dns(node, dc_vmid, domain, dc_ip,
                                   engine_ctx=engine_ctx if gcp else None,
                                   box_ip=dc_ip, box_user=box_user):
                with PRINT_LOCK:
                    print(f"  WARNING: {dc_box['name']} DNS never served SRV records for {domain} "
                          f"— member joins may fail")

        for member_box in member_boxes:
            member_machine_name = f"{member_box['name']}-team{identifier}"
            member_machine = all_machines.get(member_machine_name)
            if member_machine is None:
                with PRINT_LOCK:
                    print(f"  WARNING: {team_key}: machine {member_machine_name} not in nakon "
                          f"config — skipping")
                continue
            member_vmid = vm_id_for(identifier, box_index(boxes, member_box["name"]))
            member_ip = member_machine["ip"]
            member_node = box_nodes.get((team_key, member_box["name"])) or default_node

            if is_windows_template(member_box["template"]):
                if _probe_joined(member_node, member_box, member_vmid, domain,
                                 member_ip=member_ip,
                                 engine_ctx=engine_ctx if gcp else None,
                                 box_user=box_user) and not force_member_join:
                    with PRINT_LOCK:
                        print(f"  [{team_key}] {member_box['name']} already joined to {domain} — "
                              f"skipping join (resume)")
                    continue
                with PRINT_LOCK:
                    print(f"  [{team_key}] Repointing {member_box['name']}'s DNS at "
                          f"{dc_box['name']} ({dc_ip}) so it can find the domain...")
                dns_repoint_windows_box(member_node, member_vmid, dc_ip,
                                        engine_ctx=engine_ctx if gcp else None,
                                        box_ip=member_ip, box_user=box_user)

                with PRINT_LOCK:
                    print(f"  [{team_key}] Joining {member_box['name']} to {domain}...")
                # A DC that just answered DNS can still refuse a join, and a failed join looks good.
                for attempt in range(1, JOIN_ATTEMPTS + 1):
                    try:
                        with timed(comp_dir, 7, "domain_join", f"{team_key}/{member_box['name']}"):
                            _run_single_nakon_config(
                                member_machine,
                                [{"name": "Domain Join", "vars": {
                                    "domain": domain, "admin_user": WINDOWS_ADMIN_USER,
                                    "admin_pass": box_password,
                                }}],
                                key, scoring_user, scoring_ip, comp_dir,
                                tag=f"{team_key}-{member_box['name']}-join",
                                strict=False,
                            )
                    except Exception as e:
                        with PRINT_LOCK:
                            print(f"  WARNING: [{team_key}] {member_box['name']} Domain Join failed "
                                  f"— continuing ({str(e)[:160]})")
                    with PRINT_LOCK:
                        print(f"    Waiting for {member_box['name']} to reboot and come back "
                              f"(domain join)...")
                    time.sleep(30)  # Add-Computer -Restart: let the reboot begin first
                    if gcp:
                        came_back = _box_ready(member_ip, 900)
                    else:
                        came_back = wait_for_guest_agent(member_node, member_vmid, timeout=900)
                    if not came_back:
                        with PRINT_LOCK:
                            print(f"  WARNING: {member_box['name']} never came back after "
                                  f"Domain Join")
                        break
                    if not gcp:
                        wait_for_windows_sshd(member_node, member_vmid, timeout=180)
                    if _probe_joined(member_node, member_box, member_vmid, domain,
                                     member_ip=member_ip,
                                     engine_ctx=engine_ctx if gcp else None,
                                     box_user=box_user):
                        break
                    if attempt < JOIN_ATTEMPTS:
                        with PRINT_LOCK:
                            print(f"  [{team_key}] {member_box['name']} not joined to {domain} "
                                  f"after attempt {attempt} — retrying in {JOIN_RETRY_WAIT}s")
                        time.sleep(JOIN_RETRY_WAIT)
                else:
                    with PRINT_LOCK:
                        print(f"  WARNING: [{team_key}] {member_box['name']} NOT joined to "
                              f"{domain} after {JOIN_ATTEMPTS} attempts")
            else:
                # The deploy's own engine dict when it has one (the gcp key/user live there),
                # else the proxmox shape this branch grew up with.
                linux_ctx = dict(engine_ctx or {"ssh_key_path": str(config.ssh_key_path()),
                                                "vm_username": scoring_user,
                                                "scoring_engine_ip": scoring_ip})
                if gcp:
                    linux_ctx["platform"] = "gcp"
                linux_user = member_machine.get("user") or "ubuntu"
                # Cloud-init images ship `dns = none` in NetworkManager, so pin the DC in resolv.conf before joining.
                pin = (f"sudo sh -c 'grep -qx \"nameserver {dc_ip}\" /etc/resolv.conf || "
                       f"sed -i \"1i nameserver {dc_ip}\" /etc/resolv.conf'")
                try:
                    r = ssh_via_gateway(linux_ctx, member_ip, pin, timeout=60, user=linux_user)
                    if r.returncode != 0:
                        with PRINT_LOCK:
                            print(f"  WARNING: [{team_key}] could not pin {member_box['name']}'s "
                                  f"resolver at {dc_ip}: "
                                  f"{(r.stderr or r.stdout or '').strip()[:160]}")
                except Exception as e:
                    with PRINT_LOCK:
                        print(f"  WARNING: [{team_key}] could not pin {member_box['name']}'s "
                              f"resolver at {dc_ip}: {str(e)[:160]}")
                if _probe_joined(member_node, member_box, member_vmid, domain, member_ip=member_ip,
                                 engine_ctx=linux_ctx,
                                 box_user=linux_user) and not force_member_join:
                    with PRINT_LOCK:
                        print(f"  [{team_key}] Linux member {member_box['name']} already joined to "
                              f"{domain} — skipping join (resume)")
                    continue
                alpine = _is_alpine_template(member_box.get("template"))
                with PRINT_LOCK:
                    print(f"  [{team_key}] Joining Linux member {member_box['name']} ({member_ip}) "
                          f"to {domain} via {'Samba (apk)' if alpine else 'realmd/sssd'}...")
                for attempt in range(1, JOIN_ATTEMPTS + 1):
                    try:
                        with timed(comp_dir, 7, "domain_join", f"{team_key}/{member_box['name']}"):
                            if alpine:
                                _join_alpine_member(
                                    linux_ctx, member_ip, domain, dc_ip,
                                    WINDOWS_ADMIN_USER, box_password,
                                    member_box["name"], linux_user)
                            else:
                                _run_single_nakon_config(
                                    member_machine,
                                    [{"name": "domain-join", "vars": {
                                        "DOMAIN": domain,
                                        "DC_IP": dc_ip,
                                        "DOMAIN_ADMIN_USER": WINDOWS_ADMIN_USER,
                                        "DOMAIN_ADMIN_PASS": box_password,
                                        "BOX_HOSTNAME": member_box["name"],
                                    }}],
                                    key, scoring_user, scoring_ip, comp_dir,
                                    tag=f"{team_key}-{member_box['name']}-join",
                                    strict=False,
                                )
                    except Exception as e:
                        with PRINT_LOCK:
                            print(f"  WARNING: [{team_key}] {member_box['name']} domain-join failed "
                                  f"— continuing ({str(e)[:160]})")
                    if _probe_joined(member_node, member_box, member_vmid, domain, member_ip=member_ip,
                                     engine_ctx=linux_ctx, box_user=linux_user):
                        break
                    if attempt < JOIN_ATTEMPTS:
                        with PRINT_LOCK:
                            print(f"  [{team_key}] {member_box['name']} not joined to {domain} "
                                  f"after attempt {attempt} — retrying in {JOIN_RETRY_WAIT}s")
                        time.sleep(JOIN_RETRY_WAIT)
                else:
                    with PRINT_LOCK:
                        print(f"  WARNING: [{team_key}] {member_box['name']} NOT joined to "
                              f"{domain} after {JOIN_ATTEMPTS} attempts")

    results = run_concurrent(list(teams.items()), _deploy_team_domains, max_workers=4)
    # run_concurrent never raises; a chain that blew up mid-flight would only surface as a verify FAIL.
    failures = [(item[0], r) for item, r in zip(list(teams.items()), results)
                if isinstance(r, Exception)]
    for team_key, exc in failures:
        with PRINT_LOCK:
            print(f"  ERROR: [{team_key}] domain chain failed: {str(exc)[:300]}")
    if failures:
        raise SystemExit(
            f"  ERROR: {len(failures)} team domain chain(s) failed (above). Resume with "
            f"--from-phase 7 — completed promotions are detected and skipped, the "
            f"remaining misconfigs/accounts/joins re-run per team.")
