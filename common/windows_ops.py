"""Windows provisioning via QEMU guest agent."""

import base64
import time

from common.constants import WINDOWS_ADMIN_USER
from common.utils import ps_quote
from infra.client import proxmox_api
from infra.guest_exec import guest_agent_exec_windows, wait_for_guest_agent


def ssh_windows(engine_ctx, ip, script, *, user, timeout):
    """The gcp channel for a Windows box: no PVE guest agent exists there, and the deploy key
    reaches `user` over sshd through the engine. The script rides -EncodedCommand so quoting
    survives (the guest-agent API takes PowerShell source directly)."""
    from common.ssh_ops import ssh_via_gateway  # ssh_ops imports this module's template rule
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    return ssh_via_gateway(engine_ctx, ip, f"powershell -NoProfile -EncodedCommand {encoded}",
                           timeout=timeout, user=user)


def is_windows_template(template_name):
# Routing/auth/target-split call sites must agree on the "win" rule.
    return "win" in template_name.lower()


_IMAGE_STATE_PS = (
    "$s = Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Setup\\State' "
    "-ErrorAction SilentlyContinue; if ($s) { $s.ImageState } else { 'IMAGE_STATE_COMPLETE' }"
)

# Uncapped nested waits ate whole 900 s windows uninterruptibly; cap so the outer loop re-checks.
AGENT_POLL_CAP = 120

AGENT_PROBE_CAP = 60

# A first boot that keeps writing is making progress: on this shared rust datastore a nightly
# backup stretches a 2-minute specialize past 40 minutes, and a fixed wall clock then kills a
# box that was only queueing behind someone else's IO.
SETUP_STALL_S = 1800

# Total setup wall clock, hard cycle included, so a boot loop cannot hold the deploy forever.
SETUP_CEILING_S = 5400

# UNDEPLOYABLE is also what Setup reports while it *works* through specialize and OOBE on a good
# image (a verified clone read it at t+45 s and COMPLETE at t+135 s), so only a sustained one means
# the base cannot deploy — the failing base sat in it for the whole hour we used to wait.
UNDEPLOYABLE_GRACE_S = 900

# A wedged box still paged a few KB a second (run-73c36045's team1-web01 wrote 16-920 KB per
# 20 s with no guest agent and sshd refused), so any change of the counter read as progress and
# held the phase to the ceiling. Progress is an answered agent or MB-scale writes, not a tick —
# and the bar has to sit above what a trickle accumulates inside one stall window: at ~10 KB/s a
# wedged clone banks ~18 MiB per 1800 s, so 8 MiB let run-e1d455bf-run14's wks02 pair read as
# progressing for 66 minutes. A real setup writes hundreds of MiB.
SETUP_PROGRESS_BYTES = 64 * 1024 * 1024


def _bounded(timeout, remaining):
    return max(1, min(timeout, AGENT_POLL_CAP, int(remaining)))


def _disk_written(node, vmid):
    """Cumulative bytes this guest has written; None when the sample fails (never a verdict)."""
    try:
        return proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/status/current")["data"].get("diskwrite")
    except Exception:
        return None


def _wait_for_windows_setup_complete(node, vmid, deadline, stall=SETUP_STALL_S):
# The agent answers during specialize, but the box then reboots and renames itself
# minutes later — anything applied before COMPLETE races the reboot.
    written = _disk_written(node, vmid)
    last_progress = time.time()
    undeployable_since = None
    while time.time() < deadline:
        remaining = deadline - time.time()
        answered = wait_for_guest_agent(node, vmid, timeout=_bounded(AGENT_POLL_CAP, remaining))
        if answered:
            last_progress = time.time()
            state = None
            try:
                rc, out, _ = guest_agent_exec_windows(
                    node, vmid, _IMAGE_STATE_PS,
                    timeout=_bounded(60, deadline - time.time()))
                state = out if rc == 0 else None
            except Exception:
                pass  # agent busy/restarting mid-setup — keep waiting
            if state and "IMAGE_STATE_COMPLETE" in state:
                return True
            if state and "IMAGE_STATE_UNDEPLOYABLE" in state:
                if undeployable_since is None:
                    undeployable_since = time.time()
                elif time.time() - undeployable_since > UNDEPLOYABLE_GRACE_S:
                    # A sustained undeployable image stops at an interactive OOBE screen, so no
                    # wait, cycle or retry clears it — only a rebuilt base does.
                    raise RuntimeError(
                        f"vmid {vmid}: Windows Setup has held the image UNDEPLOYABLE for "
                        f"{UNDEPLOYABLE_GRACE_S}s — the base template it was cloned from cannot "
                        f"deploy. Rebuild that base (remove the Edge appx, sysprep with a clean "
                        f"/unattend — docs/usage-people.md § Windows step 3) and boot one test "
                        f"clone to IMAGE_STATE_COMPLETE before a deploy reuses it")
            else:
                undeployable_since = None
        now = _disk_written(node, vmid)
        if now is not None and (written is None or now - written >= SETUP_PROGRESS_BYTES):
            written, last_progress = now, time.time()
        elif time.time() - last_progress > stall:
            print(f"    vmid {vmid}: no setup milestone for {stall}s (agent silent, "
                  f"writes trickling) — treating it as wedged")
            return False
        time.sleep(15)
    return False




def _feature_block(features):
    if not features:
        return ""
    feature_list = ", ".join(f"'{f}'" for f in features)
    # Retry transient ERROR_SHARING_VIOLATION (0x80070020) while Windows Update/setup holds files.
    return (
        f"$featureOk = $false\n"
        f"for ($attempt = 0; $attempt -lt 3 -and -not $featureOk; $attempt++) {{\n"
        f"  try {{ Install-WindowsFeature -Name @({feature_list}) "
        f"-IncludeManagementTools -ErrorAction Stop | Out-Null; $featureOk = $true }}\n"
        f"  catch {{\n"
        f"    if ($_.Exception.Message -notmatch '0x80070020|being used by another process') "
        f"{{ throw }}\n"
        f"    Start-Sleep -Seconds 20\n"
        f"  }}\n"
        f"}}\n"
        f"if (-not $featureOk) {{ throw 'Install-WindowsFeature failed after 3 attempts' }}\n")

def _cycle_vm(node, vmid):
    from infra.lifecycle import start_vm, stop_vm
    stop_vm(node, vmid)
    time.sleep(3)
    start_vm(node, vmid)


def bootstrap_windows_box(node, vmid, ip, gateway, dns_server, admin_password, timeout=SETUP_STALL_S,
                          features=()):
# `timeout` bounds STALLED time, not total wall clock — a box writing its way through sysprep
# behind a backup stays alive until the ceiling, and only a silent one is hard-cycled.
    deadline = time.time() + SETUP_CEILING_S
    if not _wait_for_windows_setup_complete(node, vmid, deadline, stall=timeout):
        # First boot can deadlock pre-specialize (idle CPU, no agent); a stop/start clears it.
        print(f"    vmid {vmid}: setup wait expired without progress — hard-cycling once")
        _cycle_vm(node, vmid)
        # The cycle needs a window of its own: run-e1d455bf-run14 cycled three boxes exactly at
        # the ceiling and two of them were then measured against a deadline already spent, so a
        # reset that had just unblocked the boot was reported as a second failure.
        retry_until = time.time() + timeout + AGENT_POLL_CAP
        if not _wait_for_windows_setup_complete(node, vmid, retry_until, stall=timeout):
            raise RuntimeError(f"vmid {vmid}: Windows setup (sysprep first boot) made no progress "
                               f"for {timeout}s twice (after one hard-cycle), and the "
                               f"{SETUP_CEILING_S + timeout}s budget was not enough")

    # Install requested features + management tools before plan steps run (templates omit management tools).
    feature_block = _feature_block(features)
    ps_script = f"""
$ErrorActionPreference = 'Stop'
$adapter = Get-NetAdapter | Where-Object {{ $_.Status -eq 'Up' }} | Select-Object -First 1
if (-not $adapter) {{ throw "no up NetAdapter found" }}
# Use netsh to avoid MSFT_NetIPAddress ghost-instance collisions on sysprepped clones; verify via read-back.
$onTarget = @(Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {{ $_.IPAddress -eq '{ip}' }})
if ($onTarget.Count -eq 0) {{
    $netshOut = & netsh interface ipv4 set address name="$($adapter.Name)" static {ip} 255.255.255.0 {gateway} 2>&1
    if ($LASTEXITCODE -ne 0) {{
        Write-Output "netsh static address failed (rc=$LASTEXITCODE): $netshOut"
        # No -DefaultGateway: a stale MSFT_NetIPAddress instance still carrying one makes the
        # cmdlet fail with "Instance DefaultGateway already exists" (run-e1d455bf, golden-wks02).
        # The route block below owns the gateway.
        Remove-NetIPAddress -InterfaceIndex $adapter.ifIndex -Confirm:$false -ErrorAction SilentlyContinue
        New-NetIPAddress -InterfaceIndex $adapter.ifIndex -IPAddress '{ip}' -PrefixLength 24
    }}
}}
$assigned = @(Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {{ $_.IPAddress -eq '{ip}' }})
if ($assigned.Count -eq 0) {{
    throw "static address {ip} is not on adapter '$($adapter.Name)' after netsh and New-NetIPAddress"
}}
Remove-NetRoute -InterfaceIndex $adapter.ifIndex -DestinationPrefix '0.0.0.0/0' -Confirm:$false -ErrorAction SilentlyContinue
try {{
    New-NetRoute -InterfaceIndex $adapter.ifIndex -DestinationPrefix '0.0.0.0/0' -NextHop '{gateway}' -ErrorAction Stop | Out-Null
}} catch {{
    # A ghost MSFT_NetRoute instance survives Remove-NetRoute on a sysprepped clone, and
    # New-NetRoute then dies with 'Instance already exists' (Error 87) — fatal under
    # ErrorActionPreference=Stop, which killed run-e1d455bf-run17's 133-ad01 bootstrap.
    # netsh edits the live table instead.
    & netsh interface ipv4 delete route prefix=0.0.0.0/0 interface="$($adapter.Name)" 2>&1 | Out-Null
    & netsh interface ipv4 add route prefix=0.0.0.0/0 interface="$($adapter.Name)" nexthop={gateway} 2>&1 | Out-Null
}}
if (-not (Get-NetRoute -InterfaceIndex $adapter.ifIndex -DestinationPrefix '0.0.0.0/0' -NextHop '{gateway}' -ErrorAction SilentlyContinue)) {{
    throw "default route via {gateway} is not on adapter '$($adapter.Name)' after New-NetRoute and netsh"
}}
Set-DnsClientServerAddress -InterfaceIndex $adapter.ifIndex -ServerAddresses '{dns_server}'

net user {WINDOWS_ADMIN_USER} {ps_quote(admin_password)}
# ErrorActionPreference doesn't abort on native exit codes — check it ourselves:
# a policy-rejected password here failed silently and
# every downstream WinRM/paramiko login died with 'Authentication failed'.
if ($LASTEXITCODE -ne 0) {{ throw "net user (admin password) failed, rc=$LASTEXITCODE" }}

Set-Service -Name sshd -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service -Name sshd -ErrorAction SilentlyContinue
# Remove/disable Defender so red team payloads are not quarantined on sight.
try {{ Uninstall-WindowsFeature -Name Windows-Defender -ErrorAction SilentlyContinue | Out-Null }} catch {{}}
# Check Get-Command first: CommandNotFoundException terminates under $ErrorActionPreference='Stop' on re-bootstrap.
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
Set-Service -Name QEMU-GA -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service -Name QEMU-GA -ErrorAction SilentlyContinue
# The template ships all three firewall profiles disabled, so every rule below
# (and any later firewall-rule effect or blue hardening) is dead paper until the
# profiles are on. Idempotent.
Set-NetFirewallProfile -All -Enabled True -ErrorAction SilentlyContinue | Out-Null
# The packet's FTP pin dials plaintext port 21, and a freshly created FTP site requires
# SSL on the control channel: every scored login died on 534 (run-e1d455bf-run19) and the
# silent variant of the same misconfiguration cost that run its gate. Only boxes carrying
# the role do anything, and the site is planted after this pass, so a first boot no-ops
# while every clone re-asserts the policy and proves it answers.
if (Get-Service ftpsvc -ErrorAction SilentlyContinue) {{
    Import-Module WebAdministration -ErrorAction SilentlyContinue
    $ftpSites = @(Get-WebSite -ErrorAction SilentlyContinue | Where-Object {{
            @($_.bindings.Collection | Where-Object {{ $_.protocol -eq 'ftp' }}).Count -gt 0 }})
    if ($ftpSites) {{
        # The FTP policy is a per-site section stored INLINE in applicationHost.config, and on this
        # image every config API refuses it: `-Location <site>` dies reading an FTP root's absent
        # web.config, `IIS:\\Sites\\<site>` writes nothing, and appcmd calls the section unknown. The
        # site block is rewritten through the XML DOM instead, with the service stopped so the
        # write is not discarded on commit — a verified clone then answers a plaintext login.
        Stop-Service ftpsvc -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
        $cfg = "$env:windir\\system32\\inetsrv\\config\\applicationHost.config"
        Copy-Item $cfg "$cfg.tzbak" -Force
        $dom = [xml](Get-Content $cfg -Raw)
        foreach ($site in $ftpSites) {{
            $node = $dom.SelectSingleNode("/configuration/system.applicationHost/sites/site[@name='$($site.Name)']")
            if (-not $node) {{ continue }}
            $ftp = $node.SelectSingleNode('ftpServer')
            if (-not $ftp) {{ $ftp = $dom.CreateElement('ftpServer'); [void]$node.AppendChild($ftp) }}
            $sec = $ftp.SelectSingleNode('security')
            if (-not $sec) {{ $sec = $dom.CreateElement('security'); [void]$ftp.AppendChild($sec) }}
            $auth = $sec.SelectSingleNode('authentication')
            if (-not $auth) {{ $auth = $dom.CreateElement('authentication'); [void]$sec.InsertBefore($auth, $sec.FirstChild) }}
            foreach ($kind in 'anonymousAuthentication', 'basicAuthentication') {{
                $el = $auth.SelectSingleNode($kind)
                if (-not $el) {{ $el = $dom.CreateElement($kind); [void]$auth.AppendChild($el) }}
                $el.SetAttribute('enabled', 'true')
            }}
            $ssl = $sec.SelectSingleNode('ssl')
            if (-not $ssl) {{ $ssl = $dom.CreateElement('ssl'); [void]$sec.InsertBefore($ssl, $sec.FirstChild) }}
            $ssl.SetAttribute('controlChannelPolicy', 'SslAllow')
            $ssl.SetAttribute('dataChannelPolicy', 'SslAllow')
        }}
        $dom.Save($cfg)
        Start-Service ftpsvc -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 4
        foreach ($site in $ftpSites) {{
            # The FTP plant writes the root double-escaped ("C:\\inetpub\\ftproot\\MyFtpSite"),
            # which Windows rejects as an invalid name: every login — anonymous, basic,
            # Administrator — answers 530 with win32 status 123, 'home directory inaccessible'.
            # Collapsing doubled separators and writing the repaired path back fixes the pin.
            $root = $site.physicalPath.Replace('\\\\', '\\').TrimEnd('\\')
            foreach ($dir in @($root, (Split-Path $root -Parent))) {{
                & icacls $dir /grant 'IUSR:(OI)(CI)(RX)' 2>&1 | Out-Null
                & icacls $dir /grant '*S-1-5-7:(OI)(CI)(RX)' 2>&1 | Out-Null
            }}
            New-Item -ItemType Directory -Path $root -Force | Out-Null
            if (-not (Test-Path (Join-Path $root 'welcome.txt'))) {{
                Set-Content -Path (Join-Path $root 'welcome.txt') -Value 'tezcatlipoca range ftp'
            }}
            Set-ItemProperty "IIS:\\Sites\\$($site.Name)" -Name physicalPath -Value $root
        }}
    }}
    Restart-Service ftpsvc -ErrorAction SilentlyContinue
    if ($ftpSites) {{
        $probe = "C:\\Windows\\Temp\\tz-ftpcheck.txt"
        Set-Content -Path $probe -Value "open 127.0.0.1 21`r`nuser anonymous ftp@example.com`r`nls`r`nquit`r`n" -Encoding ASCII
        $ftpOut = (& ftp.exe -v -n -s:$probe 2>&1 | Out-String)
        Remove-Item $probe -ErrorAction SilentlyContinue
        if (-not $ftpOut.Contains('welcome.txt')) {{
            throw "FTP site '$($ftpSites[0].Name)' does not answer a plaintext anonymous login: $ftpOut"
        }}
    }}
}}
if (-not (Get-NetFirewallRule -Name sshd -ErrorAction SilentlyContinue)) {{
    New-NetFirewallRule -Name sshd -DisplayName 'OpenSSH Server (sshd)' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null
}}
# Enable RDP and its firewall rules so blue teams and scoring checks can reach 3389.
Set-ItemProperty 'HKLM:\\System\\CurrentControlSet\\Control\\Terminal Server' -Name fDenyTSConnections -Value 0 -ErrorAction SilentlyContinue
Set-Service -Name TermService -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service -Name TermService -ErrorAction SilentlyContinue
Enable-NetFirewallRule -Name RemoteDesktop-UserMode-In-TCP,RemoteDesktop-UserMode-In-UDP,RemoteDesktop-Shadow-In-TCP -ErrorAction SilentlyContinue
{feature_block}"""
    def _run_ps():
        # The caller's budget is the only limit: a featureless box still uninstalls Defender and
        # reconfigures the firewall, which outlasts a flat 120s. A timeout retries inside the
        # budget — the script is idempotent, and a timed-out call usually completed in the guest.
        deadline = time.time() + timeout
        while True:
            exec_timeout = min(900, max(120, int(deadline - time.time())))
            try:
                return guest_agent_exec_windows(node, vmid, ps_script, timeout=exec_timeout)
            except Exception as e:
                if time.time() >= deadline:
                    raise RuntimeError(f"vmid {vmid}: bootstrap exec never completed: {e}") from e
                time.sleep(15)
                wait_for_guest_agent(node, vmid, timeout=max(1, int(deadline - time.time())))

    try:
        rc, out, err = _run_ps()
    except RuntimeError:
        # Setup reported complete and the agent then never came back (run-e1d455bf-run15's
        # team1-ad01 sat agentless for the whole budget): the same stop/start that clears a
        # pre-specialize deadlock clears this, and only a second exhaustion is a real failure.
        print(f"    vmid {vmid}: agent vanished after setup — hard-cycling once")
        _cycle_vm(node, vmid)
        rc, out, err = _run_ps()
    if rc != 0:
        raise RuntimeError(f"vmid {vmid}: bootstrap script failed (rc={rc}): {err or out}")
    if features:
        # Feature installs stay InstallPending until reboot; wait for boot time to change since the agent answers during shutdown.
        before = _windows_boot_time(node, vmid)
        try:
            guest_agent_exec_windows(node, vmid, "Restart-Computer -Force", timeout=60)
        except Exception:  # the agent drops the channel as the box goes down
            pass
        deadline = time.time() + 300
        while time.time() < deadline:
            time.sleep(10)
            now = _windows_boot_time(node, vmid)
            if now and now != before:
                break
        else:
            # An ACPI reboot needs the guest and on timeout leaves the VM down, which then reads
            # as an unrelated box-unreachable later (run-e1d455bf-run4, team1-web01). Reset needs
            # no guest; a box the failed reboot already powered off just needs starting.
            from infra.lifecycle import reset_vm, start_vm, vm_status
            if vm_status(node, vmid) == "running":
                reset_vm(node, vmid)
            else:
                start_vm(node, vmid)
        if not wait_for_guest_agent(node, vmid, timeout=600):
            raise RuntimeError(f"vmid {vmid}: guest agent did not come back after the feature reboot")


def _windows_boot_time(node, vmid):
    try:
        rc, out, _ = guest_agent_exec_windows(
            node, vmid,
            "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToFileTimeUtc()",
            timeout=60)
    except Exception:
        return None
    return (out or "").strip() or None


def dns_repoint_windows_box(node, vmid, dns_server, timeout=60, *, engine_ctx=None, box_ip=None,
                            box_user=WINDOWS_ADMIN_USER):
    ps_script = f"""
$ErrorActionPreference = 'Stop'
$adapter = Get-NetAdapter | Where-Object {{ $_.Status -eq 'Up' }} | Select-Object -First 1
if (-not $adapter) {{ throw "no up NetAdapter found" }}
Set-DnsClientServerAddress -InterfaceIndex $adapter.ifIndex -ServerAddresses '{dns_server}'
"""
    if engine_ctx is not None:
        r = ssh_windows(engine_ctx, box_ip, ps_script, user=box_user, timeout=timeout)
        rc, out, err = r.returncode, r.stdout, r.stderr
    else:
        rc, out, err = guest_agent_exec_windows(node, vmid, ps_script, timeout=timeout)
    if rc != 0:
        raise RuntimeError(f"vmid {vmid}: DNS repoint failed (rc={rc}): {err or out}")


def wait_for_adws(node, vmid, timeout=900, *, engine_ctx=None, box_ip=None,
                  box_user=WINDOWS_ADMIN_USER):
# ADWS lags sshd after the promotion reboot — AD plants in that window die ADServerDownException.
    deadline = time.time() + timeout
    errors = 0
    script = "(Get-ADDomain -ErrorAction Stop).DomainSID.Value"
    while time.time() < deadline:
        try:
            # gcp has no guest agent: the box is asked over the same ssh channel it bootstrapped on.
            if engine_ctx is not None:
                r = ssh_windows(engine_ctx, box_ip, script, user=box_user,
                                timeout=_bounded(AGENT_PROBE_CAP, deadline - time.time()))
                rc, out = r.returncode, r.stdout
            else:
                rc, out, _ = guest_agent_exec_windows(
                    node, vmid, script,
                    timeout=_bounded(AGENT_PROBE_CAP, deadline - time.time()))
            sid = (out or "").strip()
            if rc == 0 and sid.startswith("S-1-5-21-"):
                return sid
        except Exception:
            errors += 1
        time.sleep(15)
    if errors:
        print(f"    WARNING: ADWS never came up in {timeout}s and {errors} probe(s) "
              f"failed — the DC may be unreachable rather than slow")
    return None


def wait_for_windows_sshd(node, vmid, timeout=180, *, engine_ctx=None, box_ip=None,
                          box_user=WINDOWS_ADMIN_USER):
# Agent up does not guarantee sshd up after an ADDS reboot.
    deadline = time.time() + timeout
    errors = 0
    script = "(Get-Service sshd -ErrorAction SilentlyContinue).Status"
    while time.time() < deadline:
        try:
            if engine_ctx is not None:
                r = ssh_windows(engine_ctx, box_ip, script, user=box_user,
                                timeout=_bounded(20, deadline - time.time()))
                rc, out = r.returncode, (r.stdout or "")
            else:
                rc, out, _ = guest_agent_exec_windows(
                    node, vmid, script, timeout=_bounded(20, deadline - time.time()))
            if rc == 0 and out.strip() == "Running":
                return True
        except Exception:
            errors += 1
        time.sleep(10)
    if errors:
        print(f"    WARNING: sshd was not confirmed Running within {timeout}s and {errors} "
              f"probe(s) failed — the box may be unreachable")
    return False


def wait_for_dc_dns(node, dc_vmid, domain, dc_ip, timeout=300, *, engine_ctx=None,
                    box_ip=None, box_user=WINDOWS_ADMIN_USER):
    record = f"_ldap._tcp.dc._msdcs.{domain}"
    deadline = time.time() + timeout
    probes = 0
    agent_errors = 0
    script = (f"@(Resolve-DnsName -Name {ps_quote(record)} -Server {dc_ip} -Type SRV -ErrorAction "
              f"SilentlyContinue).Count -gt 0")
    while time.time() < deadline:
        try:
            if engine_ctx is not None:
                r = ssh_windows(engine_ctx, box_ip, script, user=box_user,
                                timeout=_bounded(20, deadline - time.time()))
                rc, out = r.returncode, (r.stdout or "")
            else:
                rc, out, _ = guest_agent_exec_windows(
                    node, dc_vmid, script,
                    timeout=_bounded(20, deadline - time.time()),
                )
            probes += 1
            if rc == 0 and out.strip().lower() == "true":
                if agent_errors:
                    print(f"    (DC DNS probe succeeded after {agent_errors} probe error(s))")
                return True
        except Exception:
            agent_errors += 1
        time.sleep(10)
    if probes == 0:
        print(f"    WARNING: the DC never answered a single DNS probe in "
              f"{timeout}s — the DC is unreachable, not merely DNS-slow")
    return False
