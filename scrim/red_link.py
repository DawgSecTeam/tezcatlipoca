import subprocess
import time
from pathlib import Path

from artifacts_lib import artifacts_ops
from artifacts_lib.constants import SIDES
from common.comp_paths import resolve_comp_dir
from scrim import core
from common import procs
from scrim.core import log


# Under this size a canonical doc is a collector stub, never a narrative.
STUB_MAX_BYTES = 1024
RED_REPORT_GRACE_SEC = 90
RED_REPORT_POLL_SEC = 10


def _red_ssh_spec(args):
    from red import red01_ops
    comp = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None))
    red_ip = (getattr(args, "red_ip", None)
              or red01_ops.recorded_identity(comp).get("ip") or "")
    if not red_ip:
        raise RuntimeError("red01's address is not recorded for this competition — "
                           "stage red first, or pass --red-ip")
    key = core.ssh_key_path()
    user = core.vm_username()
    engine = None
    try:
        engine = core.engine_ip_from(comp)
    except Exception:
        pass
    common = [*core.SSH_NOCHECK, "-o", "ConnectTimeout=15", "-i", key]
    jump = f"ProxyCommand={core.engine_proxy(key, user, engine)}" if engine else None
    return {"user": user, "host": red_ip, "key": key, "jump": jump}, common


def _red_ssh_ctx(args):
    spec, common = _red_ssh_spec(args)
    return f"{spec['user']}@{spec['host']}", common, spec["jump"]


def _pull_red_files(args, files, tag=None, only_missing=False):
    ev = Path(args.run_dir) / "evidence" / "red"
    ev.mkdir(parents=True, exist_ok=True)
    target, common, jump = _red_ssh_ctx(args)
    got = []
    for remote, local in files:
        dest = ev / local
        if only_missing and dest.exists():
            # Do not overwrite already-hashed evidence during teardown fallback pulls.
            continue
        for extra in ([], (["-o", jump] if jump else [])):
            try:
                r = procs.run_tree(["scp"] + common + extra + [f"{target}:{remote}", str(dest)],
                                   timeout=75, check=False)
            except subprocess.TimeoutExpired:
                continue
            if r.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
                core.secure_evidence(dest)
                got.append(local)
                break
            dest.unlink(missing_ok=True)
    return got


RED_STATE_DIR = "/var/lib/tlaloc"
RED_UNIT = "tlaloc.service"


def clear_red_staging(args):
    try:
        target, common, jump = _red_ssh_ctx(args)
    except Exception as e:
        log(f"red staging: not cleared ({type(e).__name__}: {e})")
        return
    for extra in ([], (["-o", jump] if jump else [])):
        procs.run_tree(["ssh"] + common + extra + ["-o", "ConnectTimeout=10", target,
                                                  "sudo -n rm -rf /tmp/ba"], timeout=60,
                       check=False)


def red_state_dir(args):
    return RED_STATE_DIR


def red_unit(args):
    return RED_UNIT


def red_artifact_names(args):
    return ["world.json", "events.jsonl", "report-secrets.md", "report.md",
            "restore-table.json"]


def _red_report_names(args, base=None):
    base = base or red_state_dir(args)
    glob = "report*.md"
    target, common, jump = _red_ssh_ctx(args)
    cmd = f"ls -1 {base}/{glob} 2>/dev/null || true"
    for extra in ([], (["-o", jump] if jump else [])):
        try:
            r = procs.run_tree(["ssh"] + common + extra +
                               ["-o", "ConnectTimeout=10", target, cmd], timeout=45, check=False)
        except subprocess.TimeoutExpired:
            continue
        names = [n.rsplit("/", 1)[-1] for n in (r.stdout or "").split() if n.endswith(".md")]
        names = [n for n in names if n != "report-secrets.md"]
        if names:
            return sorted(names)
    return []


def pull_red_snapshot(args, tag=None):
    files = [(f"{red_state_dir(args)}/events.jsonl", "events.jsonl")]
    for name in _red_report_names(args)[-1:]:
        files.append((f"{red_state_dir(args)}/{name}", name))
    for name in red_artifact_names(args):
        if name.endswith(".md") or name == "restore-table.json":
            files.append((f"{red_state_dir(args)}/{name}", name))
    got = _pull_red_files(args, files)
    if got and tag:
        ev = Path(args.run_dir) / "evidence" / "red"
        for name in got:
            core.secure_evidence(core.shutil_copy(ev / name, ev / f"{Path(name).stem}-{tag}{Path(name).suffix}"))
    return bool(got)


def report_grace(args, cap=None):
    cap = cap or getattr(args, "cycle_timeout", None) or core.CYCLE_TIMEOUT
    return max(RED_REPORT_GRACE_SEC, int(cap) + 120)


def await_red_report(args, grace=None, interval=RED_REPORT_POLL_SEC):
    if grace is None:
        grace = report_grace(args)
    deadline = time.time() + max(0, grace)
    while True:
        if _red_report_names(args):
            return True
        if time.time() >= deadline:
            log(f"red report: none appeared within {grace}s of the event ending — "
                f"RED-TEAM.md will be recorded as absent (not silently stubbed)")
            return False
        time.sleep(interval)


def _land_canonical_red_report(args, got):
    test_dir = getattr(args, "test_dir", None)
    if not test_dir:
        return None
    reports = [Path(args.run_dir) / "evidence" / "red" / n for n in got
               if n == "report.md" or n.startswith("report-")]
    reports = [p for p in reports if p.is_file() and p.stat().st_size > 0]
    if not reports:
        return None
    dest = Path(test_dir) / SIDES["red"]
    if dest.exists() and dest.stat().st_size > STUB_MAX_BYTES:
        return None
    newest = max(reports, key=lambda p: (p.stat().st_mtime, p.name))
    try:
        facts = artifacts_ops.seal_local_file(newest, dest)
    except OSError as e:
        log(f"WARNING: could not file {SIDES['red']} into the test folder: {e}")
        return None
    log(f"{SIDES['red']} filed from {newest.name} ({facts.get('bytes')} bytes, "
        f"sha256 {str(facts.get('sha256'))[:12]})")
    return dest


def _staged_report_names(args):
    target, common, jump = _red_ssh_ctx(args)
    cmd = "ls -1 /tmp/ba 2>/dev/null | grep '^report' || true"
    for extra in ([], (["-o", jump] if jump else [])):
        try:
            r = procs.run_tree(["ssh"] + common + extra +
                               ["-o", "ConnectTimeout=10", target, cmd], timeout=45, check=False)
        except subprocess.TimeoutExpired:
            continue
        names = [n for n in (r.stdout or "").split()
                 if n.startswith("report") and "secrets" not in n]
        if names:
            return names
    return []


# Stage under /tmp/ba first: the collector treats red01 as one target; one scp failure marks every later file skipped.
def pull_red_state(args, only_missing=False, grace=None):
    target, common, jump = _red_ssh_ctx(args)
    await_red_report(args, grace)
    # 0600 in a 0700 dir: red's report and world state must not be readable by other non-root contexts.
    stage = ("sudo -n mkdir -p /tmp/ba && sudo -n chmod 700 /tmp/ba; " +
             "".join(f"sudo -n cp {red_state_dir(args)}/{name} /tmp/ba/{name} "
                     f"2>/dev/null; " for name in red_artifact_names(args)) +
             f"for f in {red_state_dir(args)}/report*.md; do "
             "sudo -n cp \"$f\" /tmp/ba/ 2>/dev/null; done; "
             "sudo -n chmod 600 /tmp/ba/* 2>/dev/null; "
             "sudo -n chown -R $(id -u):$(id -g) /tmp/ba; true")
    for extra in ([], (["-o", jump] if jump else [])):
        procs.run_tree(["ssh"] + common + extra + ["-o", "ConnectTimeout=10", target, stage],
                       timeout=75, check=False)
    staged = _staged_report_names(args)
    if not staged:
        log("red report: nothing staged under /tmp/ba — the `sudo -n cp` staging chain "
            "produced no report-*.md (check NOPASSWD on red01 for cp/chmod)")
    got = _pull_red_files(args, [
        ("/tmp/ba/world.json", "world.json"),
        ("/tmp/ba/events.jsonl", "events.jsonl"),
        ("/tmp/ba/report-secrets.md", "report-secrets.md"),
    ] + [(f"/tmp/ba/{name}", name) for name in red_artifact_names(args)
         if name not in ("world.json", "events.jsonl", "report-secrets.md")]
      + [(f"/tmp/ba/{name}", name) for name in staged], only_missing=only_missing)
    log(f"red state pulled before teardown: {got or 'nothing (see collection.json)'}")
    _land_canonical_red_report(args, got)
    _c3rberus_harvest(args)
    return got


def _c3rberus_harvest(args):
    comp = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None))
    from red import c3rberus_ops
    if not c3rberus_ops.selected(comp):
        return None
    ssh_key, red_ip = core.ssh_key_path(), getattr(args, "red_ip", None)
    c3rberus_ops.end(comp, ssh_key=ssh_key, red_ip=red_ip, runner=procs.run_tree)
    ev = Path(args.run_dir) / "evidence" / "red"
    got = c3rberus_ops.harvest(comp, ev, ssh_key=ssh_key, red_ip=red_ip,
                               runner=procs.run_tree)
    if got and got.get("db"):
        c3rberus_ops.verdict(comp, ev)
    log(f"c3rberus evidence: {got}")
    return got


# Ordering hazard: booted before the day-0 seed lands, it loads an empty world.json and saves over the seed's record.
def start_red_director(args):
    target, common, jump = _red_ssh_ctx(args)
    unit = red_unit(args)
    reset = ""
    if not getattr(args, "resume_event", False):
        reset = ("sudo -n python3 -c 'import json; p=\"/var/lib/tlaloc/world.json\"; "
                 "d=json.load(open(p)); d.get(\"meta\", {}).pop(\"event_start\", None); "
                 "open(p, \"w\").write(json.dumps(d))' 2>/dev/null || true; ")
    # restart, not start (a no-op on a running unit keeps the old loop); enable: red belongs in boot from T0.
    cmd = (f"{reset}sudo -n systemctl enable {unit} >/dev/null 2>&1; "
           f"sudo -n systemctl restart {unit}; sleep 3; "
           f"systemctl is-active {unit}")
    for extra in ([], (["-o", jump] if jump else [])):
        try:
            r = procs.run_tree(["ssh"] + common + extra + ["-o", "ConnectTimeout=10", target, cmd],
                               timeout=180, check=False)
        except subprocess.TimeoutExpired:
            continue
        if r.returncode == 0:
            log(f"red director started after the seed — {target} "
                f"{' '.join((r.stdout or '').split())[-24:]}")
            _c3rberus_t0(args)
            return True
    raise RuntimeError(
        f"could not start {red_unit(args)} on red01 after the seed. An event whose "
        f"red.duration_min has elapsed exits immediately after printing its summary — "
        f"for a range kept up past its scheduled length, set TEZ_TLALOC_DURATION_MIN "
        f"(minutes) or check `journalctl -u {red_unit(args)}` for the real failure.")


def end_red_event(args):
    try:
        target, common, jump = _red_ssh_ctx(args)
    except RuntimeError as e:
        log(f"red event-end stop skipped — {e}")
        return False
    cmd = f"sudo -n systemctl stop {red_unit(args)}"
    for extra in ([], (["-o", jump] if jump else [])):
        try:
            r = procs.run_tree(["ssh"] + common + extra +
                               ["-o", "ConnectTimeout=10", target, cmd],
                               timeout=120, check=False)
        except subprocess.TimeoutExpired:
            continue
        if r.returncode == 0:
            log("red director stopped at event end (report flushed cleanly)")
            return True
    log("WARNING: could not stop red director at event end — falling back to report wait")
    return False


# Quiet the range before the pre-T0 fire test; a live loop races it (restore/takedown flap the service).
def stop_red_director(args):
    try:
        target, common, jump = _red_ssh_ctx(args)
    except RuntimeError as e:
        log(f"red director stop skipped — {e}")
        return False
    cmd = f"sudo -n systemctl stop {red_unit(args)}"
    for extra in ([], (["-o", jump] if jump else [])):
        try:
            r = procs.run_tree(["ssh"] + common + extra +
                               ["-o", "ConnectTimeout=10", target, cmd],
                               timeout=60, check=False)
        except subprocess.TimeoutExpired:
            continue
        if r.returncode == 0:
            log("red director stopped for the pre-T0 fire test (restarted after the seed)")
            _c3rberus_stop(args)
            return True
    log("WARNING: could not stop the red director for the pre-T0 fire test")
    return False


def _c3rberus_t0(args):
    comp = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None))
    from red import c3rberus_ops
    if c3rberus_ops.selected(comp):
        c3rberus_ops.begin(comp, ssh_key=core.ssh_key_path(),
                           red_ip=getattr(args, "red_ip", None))


def _c3rberus_stop(args):
    # Tolerant by design: the pre-T0 stop must stay quiet; stage_red's gate right after fails loud.
    comp = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None))
    from red import c3rberus_ops
    if c3rberus_ops.selected(comp):
        try:
            c3rberus_ops.end(comp, ssh_key=core.ssh_key_path(),
                             red_ip=getattr(args, "red_ip", None))
        except Exception as e:                                    # noqa: BLE001
            log(f"c3rberus: pre-T0 stop_comp skipped ({e})")


def red_box_power_state(args):
    vmid = getattr(args, "red_vmid", None)
    if not vmid:
        return None
    try:
        comp = resolve_comp_dir(getattr(args, "competition", None),
                                getattr(args, "comp_dir", None))
        state = core.read_state(comp) or {}
    except Exception:                                        # noqa: BLE001 - best effort
        state = {}
    if state.get("platform") == "gcp":
        try:
            from providers.gcp import compute, naming
            name = naming.instance_name(
                naming.prefix(state.get("comp_name"), state.get("run_id")), "tlaloc-red01")
            info = compute.instance(compute.session(), name)
            return f"instance {name} is {(info or {}).get('status') or 'absent'} (gcp)"
        except Exception as e:                               # noqa: BLE001
            return f"red01 unreadable from the gcp API ({type(e).__name__})"
    try:
        from infra.client import proxmox_api
        from estate import config
        node = config.active().proxmox.node if config.active().is_set("proxmox.node") else ""
        if node:
            data = (proxmox_api("GET", f"/nodes/{node}/qemu/{vmid}/status/current") or {}).get("data") or {}
            return f"vmid {vmid} is {data.get('status') or 'unknown'} (Proxmox)"
        resources = (proxmox_api("GET", "/cluster/resources", params={"type": "vm"}) or {}).get("data") or []
        for res in resources:
            if str(res.get("vmid")) == str(vmid):
                return (f"vmid {vmid} is {res.get('status') or 'unknown'} "
                        f"on node {res.get('node')} (Proxmox)")
        return f"vmid {vmid} is not in the cluster (Proxmox)"
    except Exception as e:                                   # noqa: BLE001
        return f"vmid {vmid} unreadable from the hypervisor API ({type(e).__name__})"


def red_liveness(args):
    return red_box_power_state(args) or "no red vmid recorded — no out-of-band signal"


def check_red_llm(args, base_url):
    target, common, jump = _red_ssh_ctx(args)
    probe = f"curl -sm 10 -o /dev/null -w '%{{http_code}}' {base_url.rstrip('/')}/models"
    for path, extra in (("direct", []), ("engine jump", ["-o", jump] if jump else None)):
        if extra is None:
            continue
        try:
            r = procs.run_tree(["ssh"] + common + extra + [target, probe],
                               timeout=45, check=False)
            code = (r.stdout or "").strip()
            # 401/403 mean the endpoint answered; the probe carries no key on purpose.
            if code in ("200", "401", "403"):
                log(f"red01 reached the LLM endpoint ({path}, HTTP {code} — unauthenticated probe)")
                return True
            log(f"red01 LLM probe ({path}) -> {code or (r.stderr or '').strip()[:80] or 'no answer'}"
                f" [{red_liveness(args)}]")
        except subprocess.TimeoutExpired:
            log(f"red01 LLM probe ({path}) timed out [{red_liveness(args)}]")
    return False


def red_llm_url(args):
    tunnel = getattr(args, "red_tunnel", None)
    return tunnel.red_base_url() if hasattr(tunnel, "red_base_url") else args.llm_base_url
