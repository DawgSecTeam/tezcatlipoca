"""The one gate every action path passes through via execute(); the model never opens it — hard safety stays deterministic."""

import ipaddress
import re

from ..errors import GuardrailError

# Screened for LLM-authored commands (improvise, task_channel). rm with ANY
# flags is banned: combined-flag forms evade naive "-r ... -f" matching.
DANGEROUS_POSIX = [
    (r"\brm\s+(-|--)[A-Za-z]", "rm with flags (recursive/force)"),
    (r"\bfind\b[^;|&]*-exec\b[^;|&]*\brm\b", "find -exec rm"),
    (r"\brm\s+[^;|&]*\s/\s*$", "rm targeting /"),
    (r"\bmkfs\b|\bwipefs\b|\bblkdiscard\b", "filesystem wipe"),
    (r"dd\s+[^;|&]*of=/dev/", "dd to raw device"),
    (r">\s*/dev/(sd|nvme|vd)", "redirect to raw device"),
    (r"\b(shutdown|reboot|halt|poweroff)\b|\binit\s+[06]\b", "power/reboot control"),
    (r":\(\)\s*\{.*\};\s*:", "fork bomb"),
    (r"chmod\s+-R\s+777\s+/(?!tmp)", "world-writable root tree"),
    (r"(curl|wget)[^;|&]*\|\s*(ba)?sh", "pipe-to-shell download"),
    (r"userdel\s+[^;|&]*-r", "user home deletion"),
    (r"\bpasswd\s+root\b|chpasswd[^;|&]*\broot\b|root:[^|;]*\|\s*(sudo\s+)?chpasswd",
     "root password change"),
    (r"\b(rm|unlink|shred|truncate)\b[^;|&]*/(etc|boot|usr|bin|sbin|lib|lib64|var/lib/dpkg|var/lib/rpm)/",
     "critical system path deletion/truncation"),
    (r"\b(shred|unlink)\b", "file shred/unlink"),
]

# Blunt by design: a false positive costs one candidate, a false negative is unrecoverable.
DANGEROUS_WINDOWS = [
    (r"\bdel\b[^\n]*\s/[a-z]*[fs]", "del /f or /s (forced/recursive delete)"),
    (r"\brd\s+[^\n]*/s\b", "rd /s recursive delete"),
    (r"\bRemove-Item\b[^\n]*-(Recurse|Force)", "Remove-Item -Recurse/-Force"),
    (r"\bformat(\.exe)?\s+[a-zA-Z]:", "format drive"),
    (r"\b(Stop|Restart)-Computer\b|\bshutdown\s*(/|\$|-)", "power control"),
    (r"\bdiskpart\b", "disk partitioning"),
    (r"\breg\s+delete\s+(HKLM|HKCU|HKU|HKCR|HKCC)", "registry hive delete"),
    (r"\bcipher\s+/w", "free-space wipe"),
    (r"\bvssadmin\s+delete", "shadow copy deletion"),
    (r"\\\\\.\\(PhysicalDrive|PHYSICALDRIVE)", "raw device write"),
    (r"\bStop-Process\b[^\n]*-Name\s+(winlogon|lsass|services|svchost|wininit)",
     "kill core Windows process"),
    (r"\bSet-Content\b[^\n]*C:\\Windows\\System32\\(config|drivers)",
     "overwrite system files"),
]


def danger_lint(command, os_name="linux"):
    # The set MUST match the target os: the audited defect was one POSIX-only lint
    # fronting cmd.exe, so every Windows destructive path ran unlinted.
    patterns = DANGEROUS_WINDOWS if str(os_name).lower() == "windows" else DANGEROUS_POSIX
    for pattern, why in patterns:
        if re.search(pattern, command, re.IGNORECASE if str(os_name).lower() == "windows" else 0):
            return why
    return None


class Gate:
    def __init__(self, cfg, team_subnets):
        self.kill_file = cfg["run"]["kill_file"]
        self.networks = [ipaddress.ip_network(n) for n in team_subnets]
        self.max_retries = cfg["limits"]["max_retries_per_service"]
        self.blue_nets = [ipaddress.ip_network(n if "/" in n else f"{n}/32")
                          for n in cfg["run"].get("blue_ips") or []]
        self.gateway_octets = {int(o) for o in (cfg["run"].get("gateway_octets") or [1])}
        self.max_cmd_len = cfg["limits"]["command_max_len"]

    def check_kill_switch(self):
        try:
            with open(self.kill_file) as fh:
                reason = fh.read().strip() or "kill switch present"
            raise GuardrailError(f"kill switch active: {reason}")
        except FileNotFoundError:
            return

    def ensure_target(self, ip):
        """Team subnets + run.blue_ips only — engine gateways, network/broadcast, Proxmox, C2, model endpoints are structurally unreachable."""
        addr = ipaddress.ip_address(ip)
        if any(addr in net for net in self.blue_nets):
            return
        matched = [net for net in self.networks if addr in net]
        if not matched:
            raise GuardrailError(
                f"target {ip} is outside the team subnets "
                f"{[str(n) for n in self.networks]} — refusing")
        for net in matched:
            if net.prefixlen <= 30:
                if addr in (net.network_address, net.broadcast_address):
                    raise GuardrailError(
                        f"target {ip} is a subnet network/broadcast address — refusing")
                host_idx = int(addr) - int(net.network_address)
                if host_idx in self.gateway_octets:
                    raise GuardrailError(
                        f"target {ip} is the subnet gateway/engine interface — refusing")

    def ensure_retries(self, world, ip, key):
        tries = world.target(ip).get("creds_tried", {}).get(key, 0)
        if tries >= self.max_retries:
            raise GuardrailError(
                f"{key}@{ip} already failed {tries}x (cap {self.max_retries}) "
                "— pick another target")

    def ensure_command(self, command, os_name="linux"):
        if command is None or not str(command).strip():
            raise GuardrailError("empty command")
        cmd = str(command)
        if len(cmd) > self.max_cmd_len:
            raise GuardrailError(
                f"command rejected: {len(cmd)} chars exceeds cap "
                f"{self.max_cmd_len}")
        if "\n" in cmd.strip() or "\r" in cmd.strip():
            raise GuardrailError("command rejected: free-form commands are one line")
        reason = danger_lint(cmd, os_name)
        if reason:
            raise GuardrailError(f"command rejected by danger lint ({os_name}): {reason}")
