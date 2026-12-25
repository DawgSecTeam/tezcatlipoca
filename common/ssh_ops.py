import os
import subprocess
import time
from pathlib import Path

import requests

from infra.guest_exec import diagnose_unreachable_box, wait_for_guest_agent
from common.utils import PRINT_LOCK, record_degradation, run_concurrent
from common.windows_ops import is_windows_template
from estate import config

DEFAULT_KNOWN_HOSTS = str(Path.home() / ".tezcatlipoca" / "known_hosts")


def _control_template(kh):
    control = Path(kh).parent / "cm-%C"
    if len(str(control)) > 85:
        control = Path("/tmp") / f"tz-cm-{os.getuid()}-%C"
    return control


def _engine_opts(known_hosts=None, host=None):
    kh = known_hosts or DEFAULT_KNOWN_HOSTS
    Path(kh).parent.mkdir(parents=True, exist_ok=True)
    opts = ["-F", "/dev/null", "-o", f"UserKnownHostsFile={kh}", "-o",
            "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
    if host:
        control = _control_template(kh)
        opts += ["-o", "ControlMaster=auto",
                 "-o", f"ControlPath={control}",
                 "-o", "ControlPersist=900"]
    return opts


def engine_ssh_opts(ctx):
    return _engine_opts(ctx.get("known_hosts"), host=ctx.get("scoring_engine_ip"))


def gateway_proxy(ctx):
    import shlex
    # The outer ssh percent-expands ProxyCommand before the shell sees it and OpenSSH 10 makes an unknown escape fatal, so %C is doubled to hand the inner ssh a literal %C.
    opts = " ".join(shlex.quote(part) for part in engine_ssh_opts(ctx)).replace("%", "%%")
    return (f"ssh -i {shlex.quote(str(ctx['ssh_key_path']))} {opts} -W %h:%p "
            f"{shlex.quote(str(ctx['vm_username']))}@{shlex.quote(str(ctx['scoring_engine_ip']))}")


def box_ssh_opts(proxy, *, extra_opts=()):
# The box key rotates on clone/rebuild/rollback, so the box hop is unverified; it is tunnelled inside the host-key-pinned engine channel.
    return ["-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=10",
            "-o", f"ProxyCommand={proxy}", *extra_opts]


def box_ssh_argv(ctx, target_ip, user, remote=None, *, extra_opts=()):
    argv = ["ssh", "-i", ctx["ssh_key_path"],
            *box_ssh_opts(gateway_proxy(ctx), extra_opts=extra_opts),
            f"{user}@{target_ip}"]
    if remote is not None:
        argv.append(remote)
    return argv


def box_ssh_retry(ctx, ip, user, remote_cmd, *, timeout, attempts, what):
    last_err = ""
    for attempt in range(1, attempts + 1):
        try:
            r = ssh_via_gateway(ctx, ip, remote_cmd, timeout=timeout, user=user)
            if r.returncode == 0:
                return True, ""
            last_err = r.stderr or r.stdout or ""
            if any(s in last_err for s in ("Permission denied", "Host key verification failed")):
                return False, last_err
        except subprocess.TimeoutExpired:
            last_err = f"timeout after {timeout}s"
        if attempt < attempts:
            with PRINT_LOCK:
                print(f"    {what} attempt {attempt}/{attempts} failed for {ip}, retrying in 15s...")
            time.sleep(15)
    return False, last_err


def forget_engine_host_key(ip, known_hosts=None):
# Retire the engine's pinned key and ControlMaster socket — a surviving master keeps speaking with the old host key.
    kh = known_hosts or DEFAULT_KNOWN_HOSTS
    if Path(kh).exists():
        subprocess.run(["ssh-keygen", "-R", ip, "-f", kh], capture_output=True, text=True)
    for sock in _master_sockets(kh, ip):
        try:
            subprocess.run(["ssh", "-o", f"ControlPath={sock}", "-O", "exit", f"x@{ip}"],
                           capture_output=True, timeout=5)
        except subprocess.SubprocessError:
            pass
        try:
            sock.unlink()
        except OSError:
            pass


def pin_host_key(host, public_key, known_hosts=None):
    parts = (public_key or "").split()
    if len(parts) < 2 or not parts[0].startswith(("ssh-", "ecdsa-")):
        raise ValueError(f"not an OpenSSH public key: {public_key!r}")
    kh = Path(known_hosts or DEFAULT_KNOWN_HOSTS)
    kh.parent.mkdir(parents=True, exist_ok=True)
    entry = (f"{host} {parts[0]} {parts[1]}" if ":" not in host
             else f"[{host}]:22 {parts[0]} {parts[1]}")
    prefixes = (f"{host} ", f"[{host}]:22 ")
    lines = [line for line in (kh.read_text().splitlines() if kh.exists() else [])
             if not line.startswith(prefixes)]
    lines.append(entry)
    tmp = kh.with_name(kh.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, kh)


def _master_sockets(kh, ip):
    candidates = {Path(kh).parent / "cm-%C", Path("/tmp") / f"tz-cm-{os.getuid()}-%C"}
    found = []
    for tpl in sorted(candidates, key=str):
        r = subprocess.run(["ssh", "-G", "-o", f"ControlPath={tpl}",
                            f"{config.active().engine.username}@{ip}"],
                           capture_output=True, text=True, timeout=10)
        for line in (r.stdout or "").splitlines():
            if line.startswith("controlpath "):
                p = Path(line.split(" ", 1)[1])
                if p.exists() and p not in found:
                    found.append(p)
    return found


def ssh_via_gateway(ctx, target_ip, cmd, timeout=60, user="ubuntu"):
    # A changed engine host key is a hard failure: re-pinning in place would let an on-path peer become the new trust anchor.
    return subprocess.run(box_ssh_argv(ctx, target_ip, user, cmd),
                          capture_output=True, text=True, timeout=timeout)


PAM_PREAUTH_SIGNATURE = "by PAM account configuration"


def classify_ssh_failure(ctx, target_ip, user=None, timeout=25):
# "pam-trap" is the planted-box restart wound: sshd kills the session preauth with the PAM account-stage fatal (distinct from a box still booting).
    args = box_ssh_argv(ctx, target_ip, user or "ubuntu", "true",
                        extra_opts=["-o", "BatchMode=yes"])
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "unreachable"
    except Exception:
        return "unreachable"
    if r.returncode == 0:
        return "ok"
    if PAM_PREAUTH_SIGNATURE in (r.stderr or ""):
        return "pam-trap"
    return "unreachable"


def ssh_on_gateway(ctx, cmd, timeout=30):
    return subprocess.run(
        ["ssh", "-i", ctx["ssh_key_path"], *engine_ssh_opts(ctx),
         f"{ctx['vm_username']}@{ctx['scoring_engine_ip']}", cmd],
        capture_output=True, text=True, timeout=timeout,
    )


def wait_for_ssh(key, user, host, timeout=300):
    print(f"  Waiting for {host} to accept SSH (timeout {timeout}s)...")
    deadline = time.time() + timeout
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        try:
            r = subprocess.run(
                ["ssh", "-i", key, *_engine_opts(host=host),
                 "-o", "BatchMode=yes",
                 f"{user}@{host}", "true"],
                capture_output=True, text=True, timeout=20,
            )
            if r.returncode == 0:
                print(f"    {host} reachable via SSH (after {attempt} attempt(s))")
                return True
        except subprocess.TimeoutExpired:
            pass
        time.sleep(5)
    print(f"  WARNING: {host} not reachable via SSH within {timeout}s — continuing anyway")
    record_degradation("box not reachable via SSH", f"{host}: no answer in {timeout}s")
    return False


def wait_for_boxes_ssh(ctx, targets, timeout=300):
    default_node = config.active().proxmox.node
    print("  Waiting for team boxes to accept SSH via gateway...")
    deadline = time.time() + timeout

    def _probe(t):
        ip = t["ip"]
        if (t.get("box") or {}).get("unmanaged"):
            with PRINT_LOCK:
                print(f"    {ip} unmanaged (in-path firewall) — no box account to probe")
            return True
        node = t.get("node") or default_node
        win_box = is_windows_template(t["box"]["template"])
        windows = win_box and (ctx or {}).get("platform") != "gcp"
        probe = "cmd /c echo ok" if win_box else "true"
        last_failure = ""
        while time.time() < deadline:
            try:
                if windows:
                    ok = wait_for_guest_agent(node, t["vmid"], timeout=20)
                else:
                    result = ssh_via_gateway(ctx, ip, probe, timeout=20,
                                             user=ctx.get("box_username", "ubuntu"))
                    ok = result.returncode == 0
                    if not ok:
                        output = (result.stderr or result.stdout or "").strip()
                        last_failure = f"SSH exit {result.returncode}: {output[-200:]}"
                if ok:
                    with PRINT_LOCK:
                        print(f"    {ip} reachable")
                    return True
            except subprocess.TimeoutExpired:
                last_failure = "SSH probe timed out"
            except Exception as exc:
                last_failure = type(exc).__name__
            time.sleep(10)
        if (ctx or {}).get("platform") == "gcp":
            diagnosis = ("      gcp: no guest-agent channel — the serial console carries "
                         "the box's own boot/DHCP story (compute API serialPort)")
        else:
            diagnosis = diagnose_unreachable_box(node, t["vmid"])
        with PRINT_LOCK:
            print(f"    WARNING: {ip} not reachable within timeout — continuing")
            if last_failure:
                print(f"      last probe: {last_failure}")
            print(diagnosis)
            detail = f"{ip} (vmid {t['vmid']})"
            if last_failure:
                detail += f": {last_failure}"
            record_degradation("box not reachable within timeout", detail)
        return False

    results = run_concurrent(targets, _probe)
    if targets and all(r is not True for r in results):
        raise RuntimeError(
            f"All {len(targets)} team box(es) failed to become SSH-reachable — this looks systemic "
            f"(see the probe diagnostics above for each box), not a one-off timing fluke. "
            f"Aborting rather than burning through the DNS/auth/nakon retry loops for boxes "
            f"that are already known unreachable."
        )


REBOOT_SSH_SIGNATURES = ("Connection refused", "No route to host", "Connection timed out",
                         "Connection reset", "kex_exchange_identification", "Connection closed")


def wait_for_cloud_init(ctx, targets, timeout=240):
    print("  Waiting for cloud-init to finish on all team boxes...")
    deadline = time.time() + timeout

    def _wait(t):
        nonlocal deadline
        if is_windows_template(t["box"]["template"]):
            return "skipped"
        ip = t["ip"]
        user = ctx.get("box_username", "ubuntu")
        honored = 0
        while True:
            remaining = max(int(deadline - time.time()), 15)
            try:
                # rc 3: reboot-required was created during this boot — genuinely pending,
                # and cloud-init being done means no reboot is coming. rc 4: the file
                # predates this boot, so the reboot it asked for already happened — a
                # stale leftover, not a failure.
                r = ssh_via_gateway(ctx, ip, "cloud-init status --wait >/dev/null 2>&1; rc=$?; "
                                            "if test -f /var/run/reboot-required; then "
                                            "test \"$(stat -c %Y /var/run/reboot-required)\" -lt "
                                            "\"$(awk '/btime/{print $2}' /proc/stat)\" && exit 4; "
                                            "exit 3; fi; exit $rc",
                                    timeout=remaining, user=user)
            except subprocess.TimeoutExpired:
                r = None
            except Exception as e:
                with PRINT_LOCK:
                    print(f"  WARNING: cloud-init wait failed for {ip}: {e}")
                return "error"
            if r is not None and r.returncode in (0, 2, 4):
                with PRINT_LOCK:
                    if r.returncode == 4:
                        print(f"    {ip}: reboot-required predates boot — stale leftover, ignoring")
                    else:
                        print(f"    {ip}: cloud-init done (rc={r.returncode})")
                return "ok"
            if r is not None and r.returncode == 3:
                if honored >= 2:
                    with PRINT_LOCK:
                        print(f"  WARNING: {ip} reboot-required still pending after {honored} "
                              f"honored reboot(s) — continuing anyway")
                    record_degradation("reboot-required persists", ip)
                    return "timeout"
                honored += 1
                deadline += 120        # an honored reboot legitimately extends the wait
                with PRINT_LOCK:
                    print(f"    {ip}: reboot-required pending (created this boot) — "
                          f"rebooting to honor it")
                try:
                    ssh_via_gateway(ctx, ip, "sudo -n reboot", timeout=15, user=user)
                except Exception:
                    pass               # the channel drops with the box; the loop re-probes
            elif r is None or (r.returncode == 255
                               and any(s in (r.stderr or "") for s in REBOOT_SSH_SIGNATURES)):
                pass                   # box dropped: a reboot is in progress — keep waiting
            else:
                with PRINT_LOCK:
                    print(f"  WARNING: {ip} cloud-init status --wait exited {r.returncode}: "
                          f"{(r.stdout or '').strip()[:150]}")
                return f"rc={r.returncode}"
            if time.time() >= deadline:
                with PRINT_LOCK:
                    print(f"  WARNING: {ip} cloud-init still running after {timeout}s — continuing anyway")
                    record_degradation("cloud-init still running", f"{ip}: {timeout}s")
                return "timeout"
            time.sleep(10)

    run_concurrent(targets, _wait)


def wait_for_http(url, timeout=120):
    print(f"  Waiting for {url} to respond (timeout {timeout}s)...")
    deadline = time.time() + timeout
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        try:
            r = requests.get(url, timeout=5)
            if r.status_code < 500:
                print(f"    {url} responded (after {attempt} attempt(s))")
                return True
        except requests.exceptions.RequestException:
            pass
        time.sleep(3)
    print(f"  WARNING: {url} did not respond within {timeout}s — continuing anyway")
    record_degradation("endpoint did not respond", f"{url}: {timeout}s")
    return False


def quote_sshkeys(public_key):
    from urllib.parse import quote
    return quote(public_key.strip(), safe="")
