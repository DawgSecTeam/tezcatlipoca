"""Per-box apt quiesce/index refresh and DNS fix, run before a nakon plant."""

import shlex

from infra.guest_exec import (diagnose_unreachable_box, guest_agent_exec_root, wait_for_guest_agent,)
from common.ssh_ops import box_ssh_retry
from common.utils import (PRINT_LOCK, ctx_platform, dns_fix_cmd, dns_fix_cmd_root, engine_team_gateway,
                          record_degradation, run_concurrent)
from guests.box_settle_ops import wait_boxes_settled, _box_settled_via_ssh
from estate import config


_APT_PREP_BODY = r"""
set +e
# Non-Debian boxes (fedora/dnf, alpine/apk) have no apt at all — exit before the
# mask/kill/purge noise so the prep is an honest rc=0 no-op instead of 5 retries of
# command-not-found (caught live, distro-matrix run).
command -v apt-get >/dev/null 2>&1 || exit 0
# Fresh Ubuntu/Debian boots start apt-daily + unattended-upgrades, which (a) hold the
# dpkg lock (nakon's install-package times out) and (b) leave the apt index pointing at a
# package version the mirror has already rotated out (nakon's `apt-get install <svc>` then
# 404s — e.g. nginx 1.24.0-2ubuntu7.17). Kill them FAST (mask --now stops immediately;
# force-kill any stragglers) rather than waiting on the lock — a long-blocking script here
# outlives the ssh -W / guest-agent channel and the whole prep is scored as a failure.
systemctl mask --now apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service apt-daily.service apt-daily-upgrade.service 2>/dev/null
# Match by exact process name (-x), NOT -f: a `-f unattended-upgr` pattern also matches THIS
# script's own `bash -c` process (its command line contains the pattern), so the prep would
# kill itself mid-run (ssh dies rc=255). systemctl mask --now already stopped the services.
pkill -9 -x unattended-upgrade 2>/dev/null
pkill -9 -x unattended-upgr 2>/dev/null
sleep 2
rm -f /var/lib/apt/lists/lock /var/cache/apt/archives/lock /var/lib/dpkg/lock /var/lib/dpkg/lock-frontend 2>/dev/null
dpkg --configure -a >/dev/null 2>&1
apt-get -o DPkg::Lock::Timeout=120 update
"""


def _apt_prep_script(gateway=None):
# gateway=None removes the proxy file, so toggling Compfile apt_cache cannot leave stale proxying.
# The proxy is an IP (the engine's team NIC), so apt works after a planted null-DNS breaks the box's DNS.
    if gateway:
        proxy_lines = (
            "mkdir -p /etc/apt/apt.conf.d\n"
            f"echo 'Acquire::http::Proxy \"http://{gateway}:3142\";' > /etc/apt/apt.conf.d/95tz-proxy\n"
            f"echo 'Acquire::https::Proxy \"http://{gateway}:3142\";' >> /etc/apt/apt.conf.d/95tz-proxy\n"
        )
    else:
        proxy_lines = "rm -f /etc/apt/apt.conf.d/95tz-proxy\n"
    return proxy_lines + _APT_PREP_BODY


def prep_apt_on_boxes(targets, ctx, use_proxy=True):
# SSH+sudo is primary: the guest agent is unreliable in the minute after a tz-base rollback/reboot. Non-fatal per box.
    box_username = ctx.get("box_username", "ubuntu")
    default_node = config.active().proxmox.node
    print("  Prepping apt on Linux boxes (disable apt-daily/unattended-upgrades, refresh index)...")
    # On agentless-data nodes (realm) the settle check falls back to SSH.
    unsettled = wait_boxes_settled(targets, default_node, timeout=240,
                                   ssh_fallback=lambda t: _box_settled_via_ssh(ctx, t),
                                   cloud_init_ctx=ctx)
    if unsettled:
        print(f"    WARNING: {len(unsettled)} box(es) never settled after boot — proceeding")
        # wait_boxes_settled returns vmids, not targets — the settle loop has no
        # target left to name (a box unwound from the SSH probe is what the log carries).
        record_degradation("boxes never settled after boot",
                           ", ".join(str(v) for v in sorted(unsettled))[:200])

    def _prep(t):
        ip = t["ip"]
        gateway = (engine_team_gateway(t["identifier"],
                                       (ctx or {}).get("platform") or "proxmox")
                   if use_proxy else None)
        script = _apt_prep_script(gateway)
        remote_cmd = f"sudo bash -c {shlex.quote(script)}"
        box_node = t.get("node") or default_node
        # No guest-agent channel on gcp: the wait is a dead 120s stall there, and the
        # SSH retry below is the whole channel.
        if (ctx or {}).get("platform") != "gcp":
            wait_for_guest_agent(box_node, t["vmid"], timeout=120)
        ok, _ = box_ssh_retry(ctx, ip, box_username, remote_cmd,
                              timeout=240, attempts=5, what="apt prep")
        if ok:
            with PRINT_LOCK:
                print(f"    apt prepped on {ip}")
            return True
        try:
            rc, _out, err = guest_agent_exec_root(box_node, t["vmid"], script, timeout=240)
            if rc == 0:
                with PRINT_LOCK:
                    print(f"    apt prepped on {ip} (via guest agent)")
            else:
                with PRINT_LOCK:
                    print(f"    WARNING: apt prep rc={rc} on {ip}: {(err or '').strip()[:160]} — proceeding")
                    record_degradation("apt prep failed", f"{ip}: rc={rc} {(err or '').strip()[:160]}")
        except Exception as exc:
            with PRINT_LOCK:
                print(f"    WARNING: apt prep failed on {ip} ({exc}) — proceeding")
                record_degradation("apt prep failed", f"{ip}: {exc}")
        return False

    run_concurrent(targets, _prep)


def fix_dns_on_boxes(targets, ctx):
    box_username = ctx.get("box_username", "ubuntu")
    default_node = config.active().proxmox.node
    print("  Fixing DNS on all team boxes...")

    def _fix(t):
        ip = t["ip"]
        ok, ssh_err = box_ssh_retry(ctx, ip, box_username, dns_fix_cmd(ctx_platform(ctx)),
                                    timeout=40, attempts=8, what="DNS fix")
        if ok:
            with PRINT_LOCK:
                print(f"    DNS fixed on {ip}")
            return True
        if ctx_platform(ctx) == "gcp":
            # No guest-agent channel on gcp: the fallback below would query the PROXMOX API for
            # this box's vmid and record its 500 as the reason, burying the ssh error that is
            # the actual failure (live: run-abba4696/run-31b7d1da reported "VM 1150 is not
            # running" for a box on no hypervisor at all).
            with PRINT_LOCK:
                print(f"  WARNING: DNS fix failed for {ip} after 8 attempts "
                      f"({(ssh_err or '').strip()[:200]}) — no guest agent on gcp, proceeding anyway")
                record_degradation("DNS fix failed", f"{ip}: {(ssh_err or '').strip()[:200]}")
            return False
        try:
            rc, _out, err = guest_agent_exec_root(
                t.get("node") or default_node, t["vmid"], dns_fix_cmd_root(ctx_platform(ctx)), timeout=40)
            if rc == 0:
                with PRINT_LOCK:
                    print(f"    DNS fixed on {ip} (via guest agent)")
                return True
            raise RuntimeError(f"rc={rc}: {(err or '').strip()[:120]}")
        except Exception as agent_exc:
            with PRINT_LOCK:
                print(f"  WARNING: DNS fix failed for {ip} after 8 attempts "
                      f"and guest-agent fallback ({agent_exc}) — proceeding anyway")
                record_degradation("DNS fix failed", f"{ip}: {agent_exc}")
                print(diagnose_unreachable_box(t.get("node") or default_node, t["vmid"]))
            return False

    results = run_concurrent(targets, _fix)
    failed = sum(1 for r in results if r is not True)

    if targets and failed == len(targets):
        raise RuntimeError(
            f"DNS fix failed on all {len(targets)} team box(es) after 8 attempts each — this looks "
            f"systemic (see the guest-agent diagnosis above for each box), not a one-off timing "
            f"fluke. Aborting rather than proceeding into Nakon against boxes that are already "
            f"known unreachable."
        )
