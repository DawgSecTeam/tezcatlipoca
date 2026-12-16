"""Post-plant service fixups (mysql/postfix/dovecot/...) and credlist re-ensure."""

import base64
import json
import re

from typing import Callable, NamedTuple
from infra.guest_exec import guest_agent_exec_detached, guest_agent_exec_root
from common.ssh_ops import ssh_via_gateway
from common.utils import PRINT_LOCK, run_concurrent
from estate import config


class _ServiceFixup(NamedTuple):
# One conditional block of the service-hardening script. `triggers` are the catalog config
# names that select it; the aliasing reproduces the pre-refactor if-chain's deliberate drift.

    name: str
    triggers: tuple[str, ...]
    lines: tuple[str, ...] = ()
    build: Callable[[dict[str, str]], list[str]] | None = None


def _sql_escape(value):
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def _chpasswd_line(username, password):
    pw = str(password)
    if "'" not in pw and "\n" not in pw and "\r" not in pw:
        return f"echo '{username}:{pw}' | sudo chpasswd"
    b64 = base64.b64encode(f"{username}:{pw}\n".encode()).decode()
    return f"echo '{b64}' | base64 -d | sudo chpasswd"


def _credlist_account_lines(creds):
# One generator, two call sites (prologue + postfix); the duplicate pair that stays in the
# emitted lines is part of the captured golden.
    lines = []
    for username, password in creds.items():
        lines.append(f"sudo useradd -m -s /bin/bash {username} 2>/dev/null || true")
        lines.append(_chpasswd_line(username, password))
    return lines


def _mysql_fixup(creds):
# Credlist order matters twice: the account lines, and which account gets WITH GRANT OPTION.
    lines = [
        "# MySQL/MariaDB: bind to 0.0.0.0",
        "# Try all possible config file locations",
        "for cnf in /etc/mysql/mysql.conf.d/50-server.cnf /etc/mysql/mariadb.conf.d/50-server.cnf /etc/mysql/my.cnf /etc/my.cnf.d/mariadb-server.cnf; do",
        '  if [ -f "$cnf" ]; then',
        "    sudo sed -i 's/^bind-address.*/bind-address = 0.0.0.0/' \"$cnf\"",
        "  fi",
        "done",
        "sudo systemctl restart mysql 2>/dev/null || sudo systemctl restart mariadb 2>/dev/null || true",
        "sleep 2",
        "# Create MySQL users from credlist",
        "cat > /tmp/setup_mysql.sql << 'SQLEOF'",
    ]
    for idx, (username, password) in enumerate(creds.items()):
        esc_user, esc_pw = _sql_escape(username), _sql_escape(password)
        lines.append(f"CREATE USER IF NOT EXISTS '{esc_user}'@'%' IDENTIFIED BY '{esc_pw}';")
        grant = "GRANT ALL PRIVILEGES ON *.* TO '{}'@'%' WITH GRANT OPTION;" if idx == 0 \
            else "GRANT ALL PRIVILEGES ON *.* TO '{}'@'%';"
        lines.append(grant.format(esc_user))
    lines.extend([
        "FLUSH PRIVILEGES;",
        "SQLEOF",
        "chmod 600 /tmp/setup_mysql.sql",
        "sudo mysql < /tmp/setup_mysql.sql || true",
        "rm -f /tmp/setup_mysql.sql",
        "",
    ])
    return lines


def _postfix_fixup(creds):
    lines = [
        "# Postfix: ensure it listens on all interfaces",
        "sudo postconf -e 'inet_interfaces = all' 2>/dev/null || true",
        "sudo postconf -e 'inet_protocols = ipv4' 2>/dev/null || true",
        "# Ensure smtpd listener exists (non-interactive install may leave master.cf empty).",
        "sudo postconf -M 'smtp/inet=smtp inet n - y - - smtpd' 2>/dev/null || true",
        "sudo systemctl restart postfix 2>/dev/null || true",
        "sleep 1",
        "# Create mail users matching credlist for SMTP checks",
    ]
    lines.extend(_credlist_account_lines(creds))
    lines.append("")
    return lines


def _dovecot_fixup(creds):
    lines = [
        "# Dovecot: enable plaintext auth, create mail dirs",
        "sudo sed -i 's/^#*disable_plaintext_auth.*/disable_plaintext_auth = no/' /etc/dovecot/conf.d/10-auth.conf 2>/dev/null || true",
        "sudo dovecot --version 2>/dev/null | grep -qE '^(2\\.[4-9]|[3-9]\\.)' && "
        # 2.4 makes this fatal while ssl is required ("has no effect with ssl=required"),
        # and the distro default there is ssl=required — the lone cleartext line left
        # dovecot dead and port 143 closed on both mail boxes (run-e1d455bf-run19's gate).
        "sudo bash -c \"printf 'auth_allow_cleartext = yes\\nssl = no\\n' > "
        "/etc/dovecot/conf.d/99-allow-plaintext.conf\" || true",
    ]
    for username, _password in creds.items():
        lines.append(f"sudo mkdir -p /home/{username}/mail")
        lines.append(f"sudo chmod 700 /home/{username}/mail")
        lines.append(f"sudo chown {username}:{username} /home/{username}/mail 2>/dev/null || true")
    lines.extend([
        "sudo systemctl restart dovecot 2>/dev/null || true",
        "sleep 1",
        "",
    ])
    return lines


# Keyed by canonical group name. SERVICE_FIXUP_ORDER is the emission order and is OUTPUT: a
# box pinned `bind` gets the named.conf block before the bind9 options block. Never merge the two.
SERVICE_FIXUPS: dict[str, _ServiceFixup] = {
    "apache": _ServiceFixup("apache", ("apache", "httpd"), lines=(
        # The dnf/yum branches install+start but never touch distro defaults: fedora httpd
        # serves an empty docroot and named listens on 127.0.0.1 behind systemd-resolved.
        "if [ -d /var/www/html ] && [ ! -f /var/www/html/index.html ]; then "
        "echo '<html><body>tz</body></html>' | sudo tee /var/www/html/index.html >/dev/null; fi || true",
        # Emitted, not a Python comment: this line is part of the generated script.
        "# httpd resolves its (unset) ServerName against DNS at boot and can hang "
        "when the resolver isn't up yet (pfsense-ad fedora member); localhost "
        "short-circuits that on every later boot",
        "if [ -d /etc/httpd/conf.d ] && [ ! -f /etc/httpd/conf.d/00-tzc-servername.conf ]; then "
        "echo 'ServerName localhost' | sudo tee /etc/httpd/conf.d/00-tzc-servername.conf >/dev/null; "
        "sudo systemctl restart httpd 2>/dev/null || true; fi || true",
        "",
    )),
    "bind_named_conf": _ServiceFixup("bind_named_conf", ("bind",), lines=(
        "if [ -f /etc/named.conf ]; then "
        "sudo sed -i 's/listen-on port 53 { 127.0.0.1; };/listen-on port 53 { any; };/' /etc/named.conf; "
        "sudo sed -i 's/allow-query\\(.*\\) { localhost; };/allow-query\\1 { any; };/' /etc/named.conf; "
        "sudo mkdir -p /etc/systemd/resolved.conf.d; "
        "printf '[Resolve]\\nDNSStubListener=no\\n' | sudo tee /etc/systemd/resolved.conf.d/no-stub.conf >/dev/null; "
        "sudo systemctl restart systemd-resolved 2>/dev/null || true; "
        "sudo systemctl restart named 2>/dev/null || true; fi || true",
        "",
    )),
    "mysql": _ServiceFixup("mysql", ("mysql", "mariadb"), build=_mysql_fixup),
    "postfix": _ServiceFixup("postfix", ("postfix", "smtp"), build=_postfix_fixup),
    "nginx": _ServiceFixup("nginx", ("nginx", "http", "web"), lines=(
        "# Nginx: ensure it starts and listens on port 80",
        "sudo systemctl restart nginx 2>/dev/null || true",
        "sleep 1",
        "",
    )),
    "vsftpd": _ServiceFixup("vsftpd", ("vsftpd", "ftp"), lines=(
        "# Vsftpd: ensure anonymous is off, local users can login",
        "sudo sed -i 's/^#*anonymous_enable.*/anonymous_enable=NO/' /etc/vsftpd.conf 2>/dev/null || true",
        "sudo sed -i 's/^#*local_enable.*/local_enable=YES/' /etc/vsftpd.conf 2>/dev/null || true",
        "sudo sed -i 's/^#*write_enable.*/write_enable=YES/' /etc/vsftpd.conf 2>/dev/null || true",
        "sudo systemctl restart vsftpd 2>/dev/null || true",
        "sleep 1",
        "",
    )),
    "dovecot": _ServiceFixup("dovecot", ("dovecot", "imap"), build=_dovecot_fixup),
    "bind9": _ServiceFixup("bind9", ("bind", "named", "dns"), lines=(
        "# Bind9: allow queries from anywhere",
        # The plant declares zone "localhost" in named.conf.local and Ubuntu's default-zones
        # already declares it, so named refuses to start on the duplicate; the stripped copy is the fix.
        "sudo python3 -c \"import re; p='/etc/bind/named.conf.local'; \""
        "\"s=open(p).read(); \""
        "\"open(p,'w').write(re.sub(r'zone \\\"localhost\\\" \\{[^}]*\\};\\\\n?', '', s))\""
        " 2>/dev/null || true",
        "cat > /tmp/named.conf.options << 'BIND9EOF'",
        "options {",
        '  directory "/var/cache/bind";',
        "  recursion yes;",
        "  allow-query { any; };",
        "  forwarders { 8.8.8.8; 1.1.1.1; };",
        "};",
        "BIND9EOF",
        "sudo cp /tmp/named.conf.options /etc/bind/named.conf.options",
        "if [ ! -f /etc/bind/named.conf.default-zones ]; then",
        "  cat > /tmp/named.conf.default-zones << 'BZEOF'",
        'zone "." {',
        "  type hint;",
        '  file "/usr/share/dns/root.hints";',
        "};",
        'zone "localhost" {',
        "  type master;",
        '  file "/etc/bind/db.local";',
        "};",
        'zone "127.in-addr.arpa" {',
        "  type master;",
        '  file "/etc/bind/db.127";',
        "};",
        "BZEOF",
        "  sudo cp /tmp/named.conf.default-zones /etc/bind/named.conf.default-zones",
        "fi",
        "if [ ! -f /etc/bind/db.local ]; then",
        "  cat > /tmp/db.local << 'DLEOF'",
        '$TTL 86400',
        '@   IN  SOA ns1.localhost. root.localhost. (',
        '        2026071201',
        '        3600',
        '        1800',
        '        604800',
        '        86400 )',
        '    IN  NS  ns1.localhost.',
        'ns1 IN  A   127.0.0.1',
        '@   IN  A   127.0.0.1',
        "DLEOF",
        "  sudo cp /tmp/db.local /etc/bind/db.local",
        "fi",
        "sudo systemctl restart bind9 2>/dev/null || true",
        "sleep 1",
        "",
    )),
    "telnet": _ServiceFixup("telnet", ("telnet-service", "telnet"), lines=(
        "# Telnet: enable disabled inetd entry and restart.",
        "sudo update-inetd --enable telnet 2>/dev/null || true",
        "sudo systemctl restart inetutils-inetd 2>/dev/null || true",
        "sleep 1",
        "",
    )),
    "splunk": _ServiceFixup("splunk", ("splunk",), lines=(
        "# Splunk: Nakon only creates user, need something on port 8000",
        "sudo apt-get install -y lighttpd 2>/dev/null || true",
        "sudo sed -i 's/server.port.*/server.port = 8000/' /etc/lighttpd/lighttpd.conf 2>/dev/null || true",
        "sudo systemctl enable lighttpd 2>/dev/null || true",
        "# restart, not start: lighttpd may already be running on :80 from the",
        "# plant — start is a no-op on an active unit and the port move never lands",
        "sudo systemctl restart lighttpd 2>/dev/null || true",
        "sleep 1",
        "",
    )),
}

# Emission order, preserved from the pre-refactor if-chain (output depends on it).
SERVICE_FIXUP_ORDER: tuple[str, ...] = (
    "apache", "bind_named_conf", "mysql", "postfix", "nginx",
    "vsftpd", "dovecot", "bind9", "telnet", "splunk",
)


def service_fixup_script(services, creds):
# PURE by design so tests compare it byte for byte against a golden captured from the
# pre-refactor code — the script runs on live boxes. Block order comes from SERVICE_FIXUP_ORDER.
    names = [s if isinstance(s, str) else s.get("name") for s in services]

    lines = ["#!/bin/bash", "set -e", ""]

    lines.append(f"# Credlist OS accounts ({'/'.join(creds)}) for all auth-based service checks")
    lines.extend(_credlist_account_lines(creds))
    lines.append("")

    lines.extend([
        "# Un-wedge sshd if a burst of ssh-* misconfig restarts tripped the start-limit",
        "sudo systemctl reset-failed ssh 2>/dev/null || true",
        "sudo systemctl is-active --quiet ssh || sudo systemctl start ssh 2>/dev/null || true",
        "",
        "# The boxes apt through the engine's proxy at the gateway; a wedged proxy there costs",
        "# every pin its package, silently. Skip the proxy when it does not answer — as a drop-in",
        "# config, because every install below runs under sudo, where a shell function is ignored.",
        "TZ_PROXY=$(grep -rhoE 'http://[0-9.]+:[0-9]+' /etc/apt/apt.conf.d/* /etc/apt/apt.conf 2>/dev/null | head -1)",
        "TZ_PROXY=${TZ_PROXY#http://}",
        'if [ -n "$TZ_PROXY" ] && ! timeout 4 bash -c "echo > /dev/tcp/${TZ_PROXY%:*}/${TZ_PROXY##*:}" 2>/dev/null; then',
        '  echo "PIN-WARN apt proxy $TZ_PROXY does not answer — installing direct"',
        "  printf 'Acquire::http::Proxy \"false\";\\nAcquire::https::Proxy \"false\";\\n' | sudo tee /etc/apt/apt.conf.d/99-range-no-proxy >/dev/null",
        "fi",
        "",
    ])

    for name in SERVICE_FIXUP_ORDER:
        fixup = SERVICE_FIXUPS[name]
        if not any(trigger in names for trigger in fixup.triggers):
            continue
        lines.extend(fixup.lines if fixup.build is None else fixup.build(creds))

    lines.extend([
        "# Ensure all installed services are running",
        "for svc in mysql mariadb postfix nginx vsftpd dovecot bind9 lighttpd apache2 splunk splunkd; do",
        "  if systemctl list-unit-files \"$svc.service\" &>/dev/null; then",
        "    sudo systemctl start $svc 2>/dev/null || true",
        "  fi",
        "done",
        "# A stopped service is not the only way a pin reads DOWN: the auth-based checks need",
        "# the credlist accounts to exist in the service AND the service to accept them.",
        "sudo systemctl reset-failed 2>/dev/null || true",
        "# Drop the proxy override: later steps (and blue) expect the range's proxy to be in force.",
        "sudo rm -f /etc/apt/apt.conf.d/99-range-no-proxy",
    ])

    # Prove each scored pin has a listener: the installs above end in `|| true` (a box may
    # lack the package, or the engine's apt proxy may be wedged), and a pin that never comes
    # up otherwise stays invisible until an event refuses to start.
    for service in services:
        if not isinstance(service, dict) or not service.get("port"):
            continue
        port = int(service["port"])
        lines.extend([
            f"if ! ss -lnt 2>/dev/null | awk '{{print $4}}' | grep -qE '[:.]{port}$'; then",
            f'  echo "PIN-DOWN {service.get("name")}:{port}"',
            "fi",
            "",
        ])

    return "\n".join(lines)


def fix_services_on_boxes(comp_dir, targets, ctx, box_creds):
    default_node = config.active().proxmox.node
    print("  Hardening services on all team boxes...")
    box_services = json.loads((comp_dir / "box_services.json").read_text())

    # Script construction is pure string building and stays serial; per-box execution runs concurrently.
    scripts = [(t, service_fixup_script(box_services.get(t["box_name"], []), box_creds))
               for t in targets]

    def _exec(item):
        t, script_content = item
        ip = t["ip"]
        script_b64 = base64.b64encode(script_content.encode()).decode()

        deploy_cmd = (
            f"echo '{script_b64}' | base64 -d > /tmp/harden.sh && "
            "chmod 600 /tmp/harden.sh && "
            "bash /tmp/harden.sh; rc=$?; rm -f /tmp/harden.sh; exit $rc"
        )

        try:
            result = ssh_via_gateway(ctx, ip, deploy_cmd, timeout=60,
                                      user=ctx.get("box_username", "ubuntu"))
            if result.returncode != 0:
                if (ctx or {}).get("platform") == "gcp":
                    # No guest-agent channel on gcp (the PVE dial can only fail):
                    # the SSH retry IS the fallback — the first dial races the
                    # post-snapshot reboot of the box.
                    retry = ssh_via_gateway(ctx, ip, deploy_cmd, timeout=120,
                                             user=ctx.get("box_username", "ubuntu"))
                    with PRINT_LOCK:
                        if retry.returncode == 0:
                            print(f"    Services hardened on {ip} (ssh retried)")
                        else:
                            print(f"    Service hardening still failing on {ip}: "
                                  f"{retry.stderr.strip()[:200]}")
                    return
                with PRINT_LOCK:
                    print(f"    Service hardening warning on {ip}: {result.stderr.strip()[:200]}")
                    print(f"    Retrying {ip} via guest agent (as root, no sudo needed)...")
                vmid = t["vmid"]
                root_script = re.sub(r"\bsudo ", "", script_content)
                try:
                    # Detached: this script restarts several services and can outlive the
                    # agent channel's 120s budget; the guest-side log is the evidence.
                    res = guest_agent_exec_detached(
                        t.get("node") or default_node, vmid, root_script,
                        f"/tmp/tz-harden-{vmid}.log", timeout=900)
                    if res.rc == 0:
                        with PRINT_LOCK:
                            print(f"    Services hardened on {ip} (via guest agent)")
                    else:
                        with PRINT_LOCK:
                            print(f"    Service hardening still failing on {ip} via guest agent: "
                                  f"rc={res.rc} {res.log[-200:].strip()}")
                except Exception as e:
                    with PRINT_LOCK:
                        print(f"    Guest-agent fallback failed for {ip} (vmid {vmid}): {e}")
            else:
                down = [line.split(" ", 1)[1] for line in (result.stdout or "").splitlines()
                        if line.startswith("PIN-DOWN ")]
                with PRINT_LOCK:
                    print(f"    Services hardened on {ip}")
                    if down:
                        print(f"    Services NOT listening on {ip}: {', '.join(down)} "
                              f"(the plant cannot install what the box's apt proxy cannot "
                              f"fetch — a down pin here is a range that will refuse to start)")
        except Exception as e:
            with PRINT_LOCK:
                print(f"    Service hardening error on {ip}: {e}")

    run_concurrent(scripts, _exec)


def mysql_credlist_reensure_script(cred_items):
# Tolerates the post-plant client/server TLS mismatch (final-stage flags disable server TLS
# while the stock client insists on it) — hence the --skip-ssl fallbacks.
    lines = ["#!/bin/bash", "set -e", ""]
    lines.append("cat > /tmp/tz-credlist.sql << 'SQLEOF'")
    for username, password in cred_items:
        esc_user, esc_pw = _sql_escape(username), _sql_escape(password)
        lines.append(f"CREATE USER IF NOT EXISTS '{esc_user}'@'%' IDENTIFIED BY '{esc_pw}';")
        lines.append(f"GRANT ALL PRIVILEGES ON *.* TO '{esc_user}'@'%';")
    lines.append("FLUSH PRIVILEGES;")
    lines.append("SQLEOF")
    lines.append("chmod 600 /tmp/tz-credlist.sql")
    lines.append("sudo mysql < /tmp/tz-credlist.sql 2>/dev/null "
                 "|| sudo mariadb < /tmp/tz-credlist.sql 2>/dev/null "
                 "|| sudo mysql --skip-ssl < /tmp/tz-credlist.sql 2>/dev/null "
                 "|| sudo mariadb --skip-ssl < /tmp/tz-credlist.sql")
    lines.append("rm -f /tmp/tz-credlist.sql")
    return "\n".join(lines)


def reensure_mysql_credlist_users(comp_dir, targets, ctx, box_creds):
# The mysql final-stage plants rebuild the auth tables and drop the pre-plant credlist accounts.
    cred_items = list(box_creds.items())
    box_services = json.loads((comp_dir / "box_services.json").read_text())

    jobs = []
    for t in targets:
        services = [s if isinstance(s, str) else s.get("name")
                    for s in box_services.get(t["box_name"], [])]
        if any(s in ("mysql", "mariadb") for s in services):
            jobs.append((t, mysql_credlist_reensure_script(cred_items)))
    if not jobs:
        return
    default_node = config.active().proxmox.node
    with PRINT_LOCK:
        print("  Re-ensuring credlist SQL users on mysql-pinned box(es) "
              f"({', '.join(t['box_name'] for t, _ in jobs)})...")

    def _exec(item):
        t, script_content = item
        script_b64 = base64.b64encode(script_content.encode()).decode()
        deploy_cmd = (
            f"echo '{script_b64}' | base64 -d > /tmp/tz-mysql-credlist.sh && "
            "chmod 600 /tmp/tz-mysql-credlist.sh && "
            "bash /tmp/tz-mysql-credlist.sh; rc=$?; rm -f /tmp/tz-mysql-credlist.sh; exit $rc"
        )
        try:
            result = ssh_via_gateway(ctx, t["ip"], deploy_cmd, timeout=60,
                                     user=ctx.get("box_username", "ubuntu"))
            if result.returncode != 0:
                raise RuntimeError(f"rc={result.returncode}: {result.stderr.strip()[:160]}")
            with PRINT_LOCK:
                print(f"    Credlist SQL users ensured on {t['ip']}")
        except Exception as e:
            if (ctx or {}).get("platform") == "gcp":
                retry = ssh_via_gateway(ctx, t["ip"], deploy_cmd, timeout=120,
                                        user=ctx.get("box_username", "ubuntu"))
                with PRINT_LOCK:
                    if retry.returncode == 0:
                        print(f"    Credlist SQL users ensured on {t['ip']} (ssh retried)")
                    else:
                        print(f"    Credlist SQL re-ensure still failing on {t['ip']}: "
                              f"rc={retry.returncode} {retry.stderr.strip()[:160]}")
                return
            root_script = re.sub(r"\bsudo ", "", script_content)
            try:
                rc, _out, err = guest_agent_exec_root(t.get("node") or default_node,
                                                     t["vmid"], root_script, timeout=120)
                with PRINT_LOCK:
                    if rc == 0:
                        print(f"    Credlist SQL users ensured on {t['ip']} (via guest agent)")
                    else:
                        print(f"    Credlist SQL re-ensure still failing on {t['ip']} via "
                              f"guest agent: rc={rc} {err.strip()[:160]}")
            except Exception as agent_error:
                with PRINT_LOCK:
                    print(f"    Credlist SQL re-ensure error on {t['ip']}: {e} / "
                          f"guest-agent fallback: {agent_error}")

    run_concurrent(jobs, _exec)
