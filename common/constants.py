import re

from pathlib import Path

# Resume and redeploy refuse state from any other version: the phase numbering is part of what the value means.
PIPELINE_VERSION = 3

MAX_BOXES_PER_TEAM = 10

MAX_TEAMS = 154

SCORING_ENGINE_VMID = 1000

# A foreign engine has held .250 on the shared L2; the gate refuses it unverifiable unless the operator pinned TEZ_ENGINE_MGMT_IP.
DEFAULT_ENGINE_MGMT_IP = "10.0.0.250"
DEFAULT_ENGINE_MGMT_GW = "10.0.0.1"

# Auto-select only when EVERY running guest answers the agent; an incomplete scan keeps the default and preflight refuses it — never select from a guess.
ENGINE_MGMT_BAND = ("10.0.0.251", "10.0.0.254")

SNAP_BASE = "tz-base"
SNAP_READY = "tz-ready"

PER_MACHINE_NAKON_BUDGET = 2400

SLOW_SERVICES = ("splunk", "roundcube")

PIN_CHECK_OVERRIDES = ("display", "port", "path", "scheme", "status", "credlist")

DISRUPTIVE_CONFIGS = {"resolv-conf-null-dns", "apt-sources-empty", "apt-hold-all-packages", "dpkg-broken-hold-state"}

# domain_ops injects these per team at phase 6; a bare plant would run dcpromo without the identity vars.
DOMAIN_INFRA_CONFIGS = {"ADDS", "Domain Join", "domain-join"}

# Re-asserted post-clone, before the domain pass: member joins authenticate over SSH.
PREDOMAIN_STAGE_CONFIGS = {
    "ssh-empty-passwords", "ssh-max-auth-retries-high", "ssh-password-auth",
    "ssh-root-login", "ssh-x11-forwarding", "sshd-config-weak",
    "sshd-force-sftp-broken-chroot", "ssh-backdoor-listener-2222",
    "airship-webapp",
}
FINAL_STAGE_CONFIGS = DISRUPTIVE_CONFIGS | {
    "systemd-system-masked",
    "hosts-redirect-linux",
    "ad-color-fleet-win",
    "ad-dns-localhost",
    "guest-enabled-win",
    "Elevate Guest Account",
    "weak-password-policy-win",
}
DOMAIN_DEPENDENT_CONFIG_PREFIXES = ("ad-",)
DOMAIN_DEPENDENT_CONFIGS = {
    "gpo-persistence-win",
    "gpp-cpassword-win",
    "ldap-signing-off-win",
}


def is_domain_dependent(name):
    return (name.startswith(DOMAIN_DEPENDENT_CONFIG_PREFIXES)
            or name in DOMAIN_DEPENDENT_CONFIGS)


# Account writers keep running through the phase-7 red seed and reset these modes — plant after the last one.
ACCOUNT_FILE_MODE_CONFIGS = {
    "bad-perms-userConfig",
    "passwd-world-readable",
    "writable-etc-group",
    "writable-sudoers",
}

POST_CLONE_CONFIGS = (PREDOMAIN_STAGE_CONFIGS | FINAL_STAGE_CONFIGS
                      | ACCOUNT_FILE_MODE_CONFIGS)

REQUIRED_VARS = {
    "hosts-redirect-linux": {"IP": "ip", "HOSTS": "literal"},
    "sudoers-rule": {"DROPIN_NAME": "literal", "RULE": "literal"},
    "airship-webapp": {"DB_USER": "literal", "DB_PASS": "literal",
                       "DB_HOST": "ip:polus"},
    "raw-socket-beacon": {"SERVICE_NAME": "literal"},
    "desktop-autostart": {"DEST": "literal", "EXEC": "literal"},
}
KNOWN_BROKEN_CONFIGS = {
    "mailenable-cleartext-mail-win":
        "Planted cleartext-mail finding never lands: `choco install mailenable` is a "
        "wrong package id (no such package in the community feed), so nothing installs and "
        "only the firewall rule is created.",
    "MSSQL":
        "Planted MSSQL service never comes up: the payload runs `Install-Module SqlServer` "
        "without bootstrapping the NuGet provider (Install-Module aborts with \"NuGet "
        "provider is required to interact with NuGet-based repositories\"), then "
        "`Invoke-Sqlcmd -ServerInstance \"YourServerName\"` against an unparameterized "
        "placeholder — the step exits rc=1 in ~23s on a fresh random selection, aborting "
        "phase 4.",
}

JUMP_VMID_OFFSET_LOW = 130

ENGINE_TEMPLATE_VMID_OFFSET = 140
ENGINE_TEMPLATE_NAME = "engine-template"

GOLDEN_VMID_OFFSET = 150

# A 60G Windows clone measured >30 min on HDD-ZFS; the 1800s default aborted a healthy clone.
GOLDEN_CLONE_TIMEOUT = 5400
GOLDEN_IP_BASE = 240
GOLDEN_TAG = "tezcatlipoca-golden"

# .1/.10 repeat every range; on a shared L2 another range's engine answers for them — hence a per-run bridge.
RED_SEGMENT_SUBNET = "10.200.0.0/24"
RED_SEGMENT_GW = "10.200.0.1"
RED_SEGMENT_IP = "10.200.0.10"


def red_bridge_name(run_id):
    hex_id = "".join(c for c in str(run_id or "").lower().removeprefix("run-")
                     if c in "0123456789abcdef")[:8]
    return f"vmbrR{hex_id}"


def comp_slug(comp_name):
    return re.sub(r"[^a-z0-9-]+", "-", str(comp_name).lower()).strip("-")


def comp_tag(comp_name):
    """The ownership tag every destruction guard compares against."""
    return f"comp-{comp_slug(comp_name)}"

def ownership_tags(comp_name, run_id=None, *extra):
    # Every destruction guard requires this full set; a missing run tag means another run's VM — refuse.
    tags = {"tezcatlipoca", comp_tag(comp_name)}
    if run_id:
        tags.add(run_id)
    return tags | set(extra)

WINDOWS_ADMIN_USER = "Administrator"

NAKON_DIR = Path("vendor/nakon")

SSH_KEEPALIVE = ("-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4")
