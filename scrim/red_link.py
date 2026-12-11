import subprocess
import time
from pathlib import Path

from artifacts_lib import artifacts_ops
from artifacts_lib.constants import SIDES
from common.comp_paths import resolve_comp_dir
from scrim import core
from common import procs
from scrim.core import log


# A canonical document smaller than this is a stub (the collector writes one when it finds
# nothing), never a narrative.
STUB_MAX_BYTES = 1024
# Minimum grace window for red's final report (actual wait scales with cycle_timeout).
RED_REPORT_GRACE_SEC = 90
RED_REPORT_POLL_SEC = 10


def _red_ssh_spec(args):
    """red01's one address resolution. Never a sibling checkout's config: a wrong target fails silently as `unreachable`."""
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
    """Best-effort scp of red01 files — a flaky scp must not take down a fine run."""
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
    """Remove the collector-readable staging dir once its files are collected (F-058)."""
    try:
        target, common, jump = _red_ssh_ctx(args)
    except Exception as e:  # best effort: a dead red01 holds nothing worth another failure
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
    for name in _red_report_names(args)[-1:]:      # newest only: the final narrative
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
    """How long to wait for the report: one cycle past the window, never under 90 s."""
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
    """Fallback filing when the collector's own scp-jump route missed the report; replaces stubs, never a substantive narrative."""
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


def pull_red_state(args, only_missing=False, grace=None):
    """Stage collector-readable copies under /tmp/ba first: the collector treats red01 as ONE target and one scp failure marks every later file "skipped"."""
    target, common, jump = _red_ssh_ctx(args)
    await_red_report(args, grace)
    # 0600 files in a 0700 dir owned by the collector's ssh user: red's organizer report and
    # world state must not be readable from every other non-root context on red01 (F-058).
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
    """Stop the platform's clock at the event's end, then take its AAR truth: the DB
    snapshot (folded via .backup), logs, rendered inventory — and the verdict beside
    tlaloc's restore table, in evidence/red/."""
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


def start_red_director(args):
    """Ordering hazard: booted before the day-0 seed lands, it loads an empty world.json and saves over the seed's artifact record."""
    target, common, jump = _red_ssh_ctx(args)
    unit = red_unit(args)
    # Clear persisted event_start on fresh runs so a reused range doesn't exit immediately.
    reset = ""
    if not getattr(args, "resume_event", False):
        reset = ("sudo -n python3 -c 'import json; p=\"/var/lib/tlaloc/world.json\"; "
                 "d=json.load(open(p)); d.get(\"meta\", {}).pop(\"event_start\", None); "
                 "open(p, \"w\").write(json.dumps(d))' 2>/dev/null || true; ")
    # RESTART, not start: a re-stage pushes new code onto red01, and `systemctl
    # start` on a running unit is a no-op that keeps the old loop alive. Enabling with it:
    # a staged range carries the unit disabled (a held range must survive a reboot asleep),
    # and from T0 on red belongs in the boot sequence.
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
    """Gracefully stop tlaloc at event end so it flushes report.md before collection/tar."""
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


def stop_red_director(args):
    """Quiet the range before the pre-T0 fire test, which a live loop races (its restore and
    red's next takedown flap the service the test needs to see down)."""
    try:
        target, common, jump = _red_ssh_ctx(args)
    except RuntimeError as e:
        # Nothing staged yet (a fresh deploy that never reached phase 7, or a --skip-deploy
        # run before any red): there is no loop to stop.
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
    # tolerant by design: this runs on the PRE-T0 fire-test stop, where a range whose
    # platform never came up (a --skip-deploy onto a half-built red01) must still stop
    # quietly — stage_red's own gate right after is where a missing platform fails loud.
    comp = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None))
    from red import c3rberus_ops
    if c3rberus_ops.selected(comp):
        try:
            c3rberus_ops.end(comp, ssh_key=core.ssh_key_path(),
                             red_ip=getattr(args, "red_ip", None))
        except Exception as e:                                    # noqa: BLE001
            log(f"c3rberus: pre-T0 stop_comp skipped ({e})")


def red_box_power_state(args):
    """Liveness from the hypervisor: every other red01 signal rides the route that may itself be down."""
    vmid = getattr(args, "red_vmid", None)
    if not vmid:
        return None
    # A gcp range has no PVE cluster to ask: the instance's own status is the signal.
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
    """From-red01 LLM reachability gate: operator-side validate-llm proves nothing about it."""
    target, common, jump = _red_ssh_ctx(args)
    probe = f"curl -sm 10 -o /dev/null -w '%{{http_code}}' {base_url.rstrip('/')}/models"
    for path, extra in (("direct", []), ("engine jump", ["-o", jump] if jump else None)):
        if extra is None:
            continue
        try:
            r = procs.run_tree(["ssh"] + common + extra + [target, probe],
                               timeout=45, check=False)
            code = (r.stdout or "").strip()
            # 401/403 mean the endpoint ANSWERED: the probe carries no key on purpose, since
            # requiring 200 made a keyed public API look unreachable and aborted the run pre-T0.
            if code in ("200", "401", "403"):
                log(f"red01 reached the LLM endpoint ({path}, HTTP {code} — unauthenticated probe)")
                return True
            # Always name the out-of-band state: an ssh that never connected produces no code.
            log(f"red01 LLM probe ({path}) -> {code or (r.stderr or '').strip()[:80] or 'no answer'}"
                f" [{red_liveness(args)}]")
        except subprocess.TimeoutExpired:
            log(f"red01 LLM probe ({path}) timed out [{red_liveness(args)}]")
    return False


def red_llm_url(args):
    """args.red_tunnel holds the CLI string until stage_red overwrites it with the live tunnel object — a truthy string is not a tunnel."""
    tunnel = getattr(args, "red_tunnel", None)
    return tunnel.red_base_url() if hasattr(tunnel, "red_base_url") else args.llm_base_url
