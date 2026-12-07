"""GCP Windows bootstrap: startup-script metadata and marker-stability wait."""

import base64
import re
import subprocess

from common.constants import WINDOWS_ADMIN_USER

# The windows bootstrap marker must hold this long before the box is called done:
# the script writes it immediately before a pending-features reboot, so one sighting
# can race the shutdown.
BOOTSTRAP_STABLE_S = 60

_SAFE_PW_RE = re.compile(r"^[A-Za-z0-9._+=:@%/-]+$")


def _chpasswd_cmd(username, password):
    if _SAFE_PW_RE.fullmatch(str(password)):
        return f"echo '{username}:{password}' | sudo chpasswd"
    b64 = base64.b64encode(f"{username}:{password}\n".encode()).decode()
    return f"echo '{b64}' | base64 -d | sudo chpasswd"


def windows_startup_script(features, admin_password):
    # The gcp Windows boot channel: the GCE guest environment runs
    # windows-startup-script-ps1 as SYSTEM at EVERY boot, so the script must be
    # idempotent and marker-guarded the way a resume is.
    feature_block = ""
    reboot_line = ""
    if features:
        feature_list = ", ".join(f"'{f}'" for f in features)
        feature_block = f"""
$featureOk = $false
for ($attempt = 0; $attempt -lt 3 -and -not $featureOk; $attempt++) {{
  try {{
    $installed = Install-WindowsFeature -Name @({feature_list}) -IncludeManagementTools -ErrorAction Stop
    $featureOk = $true
    if ($installed.RestartNeeded -eq 'Yes') {{ $reboot = $true }}
  }} catch {{
    if ($_.Exception.Message -notmatch '0x80070020|being used by another process') {{ throw }}
    Start-Sleep -Seconds 20
  }}
}}
if (-not $featureOk) {{ throw 'Install-WindowsFeature failed after 3 attempts' }}"""
        reboot_line = "if ($reboot) { Restart-Computer -Force; exit 0 }\n"
    if _SAFE_PW_RE.fullmatch(str(admin_password)):
        pw_preamble = ""
        pw_single = f"'{admin_password}'"
        pw_double = f'"{admin_password}"'
    else:
        pw_b64 = base64.b64encode(str(admin_password).encode("utf-8")).decode()
        pw_preamble = f"$tzAdminPw = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{pw_b64}'))\n"
        pw_single = "$tzAdminPw"
        pw_double = "$tzAdminPw"
    return f"""
$ErrorActionPreference = 'Stop'
{pw_preamble}$marker = 'C:\\ProgramData\\tezcatlipoca\\bootstrap.done'
try {{
  $sshKeys = $null
  for ($i = 0; $i -lt 3 -and -not $sshKeys; $i++) {{
    try {{
      $sshKeys = Invoke-RestMethod -Headers @{{ 'Metadata-Flavor' = 'Google' }} -Uri 'http://metadata.google.internal/computeMetadata/v1/instance/attributes/ssh-keys'
    }} catch {{
      Start-Sleep -Seconds 5
    }}
  }}
  if (-not $sshKeys) {{ throw 'ssh-keys metadata unavailable — the box would have no deploy key' }}
  $sshDir = 'C:\\\\ProgramData\\\\ssh'
  New-Item -ItemType Directory -Force -Path $sshDir | Out-Null
  $authorized = Join-Path $sshDir 'administrators_authorized_keys'
  If (-not (Test-Path $authorized)) {{ New-Item -ItemType File -Path $authorized | Out-Null }}
  foreach ($line in ($sshKeys -split "`n" | Where-Object {{ $_.Trim() }})) {{
    $u, $keyType = ($line -split ':', 2)
    $u = $u.Trim()
    If (-not (Test-Path $marker)) {{
      If (-not (Get-LocalUser -Name $u -ErrorAction SilentlyContinue)) {{
        net user $u {pw_single} /add /y | Out-Null
      }} Else {{
        net user $u {pw_single} /y | Out-Null
      }}
      if ($LASTEXITCODE -ne 0) {{ throw "net user failed rc=$LASTEXITCODE" }}
      net localgroup Administrators $u /add | Out-Null
    }}
    $have = @(Get-Content $authorized -ErrorAction SilentlyContinue)
    $key = ($line -split ':', 2)[1].Trim()
    If (($have | Where-Object {{ $_  -eq $key }}).Count -eq 0) {{ Add-Content -Path $authorized -Value $key }}
  }}
  icacls $authorized /inheritance:r /grant 'SYSTEM:F' /grant 'BUILTIN\\Administrators:F' | Out-Null
  Get-Service sshd -ErrorAction SilentlyContinue | Restart-Service -Force
}} catch {{
  Write-Output "ssh-key sync failed: $($_.Exception.Message)"
  throw
}}
if (Test-Path $marker) {{ exit 0 }}
net user {WINDOWS_ADMIN_USER} {pw_double} /y /active:yes
if ($LASTEXITCODE -ne 0) {{ throw "net user failed rc=$LASTEXITCODE" }}
try {{ Uninstall-WindowsFeature -Name Windows-Defender -ErrorAction SilentlyContinue | Out-Null }} catch {{}}
if (Get-Command Set-MpPreference -ErrorAction SilentlyContinue) {{
    Set-MpPreference -DisableRealtimeMonitoring $true -ErrorAction SilentlyContinue
    Set-MpPreference -DisableIOAVProtection $true -ErrorAction SilentlyContinue
    Set-MpPreference -DisableScriptScanning $true -ErrorAction SilentlyContinue
}}
sc.exe config WinDefend start= disabled | Out-Null
sc.exe stop WinDefend | Out-Null
New-Item -Path 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Windows Defender' -Force -ErrorAction SilentlyContinue | Out-Null
Set-ItemProperty -Path 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Windows Defender' -Name DisableAntiSpyware -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
Set-ItemProperty -Path 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Windows Defender' -Name DisableAntiVirus -Value 1 -Type DWord -Force -ErrorAction SilentlyContinue
{feature_block}
$cap = Get-WindowsCapability -Online | Where-Object {{ $_.Name -like 'OpenSSH.Server*' }}
if ($cap -and $cap.State -ne 'Installed') {{
    Add-WindowsCapability -Online -Name $cap.Name | Out-Null
}}
Set-Service -Name sshd -StartupType Automatic
Start-Service -Name sshd
try {{ Set-NetFirewallProfile -All -Enabled True -ErrorAction SilentlyContinue | Out-Null }} catch {{}}
if (-not (Get-NetFirewallRule -Name sshd -ErrorAction SilentlyContinue)) {{
    New-NetFirewallRule -Name sshd -DisplayName 'OpenSSH Server (sshd)' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null
}}
Set-ItemProperty 'HKLM:\\System\\CurrentControlSet\\Control\\Terminal Server' -Name fDenyTSConnections -Value 0 -ErrorAction SilentlyContinue
Set-Service -Name TermService -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service -Name TermService -ErrorAction SilentlyContinue
Enable-NetFirewallRule -Name RemoteDesktop-UserMode-In-TCP,RemoteDesktop-UserMode-In-UDP,RemoteDesktop-Shadow-In-TCP -ErrorAction SilentlyContinue
{reboot_line}New-Item $marker -Force | Out-Null
"""


def windows_bootstrap(ctx, target, features=(), timeout=1800):
    """Windows boxes self-bootstrap at first boot from windows-startup-script-ps1,
    baked into the instance metadata at box create (the plan features ride the same
    metadata). This wait verifies the channel came up: sshd answering through the
    engine gateway and the bootstrap marker written. The marker only proves the
    script finished with nothing pending a restart, but its first sighting can race
    the pending-features reboot's shutdown — so it must survive one poll cycle."""
    import time
    from common.ssh_ops import ssh_via_gateway
    deadline = time.time() + timeout
    ip = target["ip"]
    marker_cmd = ('powershell -NoProfile -Command "exit [int](-not (Test-Path '
                  "'C:\\ProgramData\\tezcatlipoca\\bootstrap.done'))\"")
    stable_since = None
    while True:
        try:
            ok = ssh_via_gateway(ctx.tf_ctx, ip, marker_cmd, timeout=30,
                                 user=ctx.tf_ctx.get("box_username", "ubuntu")).returncode == 0
        except subprocess.TimeoutExpired:
            # A box still in sysprep accepts the TCP hop and then says nothing; that is the
            # wait's own subject, not a failure — a fresh clone of a Windows golden hit it
            # (live 2026-11-29, scrim-one-gcp team1-win02).
            ok = False
        if ok:
            now = time.time()
            if stable_since and now - stable_since >= BOOTSTRAP_STABLE_S:
                return {"ok": True, "vmid": target.get("vmid"), "ip": ip,
                        "channel": "windows startup script + sshd"}
            stable_since = stable_since or now
        else:
            stable_since = None
        if time.time() >= deadline:
            raise RuntimeError(f"vmid {target.get('vmid')}: the windows bootstrap never "
                               f"settled on {ip} within {timeout}s (sshd + bootstrap.done marker)")
        time.sleep(10)
