import subprocess
import time
from pathlib import Path

from artifacts_lib import artifacts_ops
from artifacts_lib.constants import SIDES
from common.comp_paths import resolve_comp_dir
from scrim import core
from scrim import procs
from scrim.core import log


# A canonical document below this is a collector stub (written when it finds
# nothing), never a narrative: observed stub size 524 B.
STUB_MAX_BYTES = 1024
# red writes its report when IT sees the event end, seconds after the harness
# stops its clock — the pre-teardown pull raced that gap and lost red's account.
RED_REPORT_GRACE_SEC = 90
RED_REPORT_POLL_SEC = 10


def _red_ssh_spec(args):
    """The one place red01's address is resolved (harness and teardown collector dial it): this run's comp config wins over the CLI arg — never the sibling checkout's shared config.yaml, which names whichever red01 staged last."""
    from red import badauto_config_ops
    red_ip = getattr(args, "red_ip", None) or badauto_config_ops.DEFAULT_RED01_IP
    comp = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None))
    configured = ((badauto_config_ops.load_config(comp).get("deploy") or {})
                  .get("red_ip"))
    if configured:
        red_ip = configured
    key = str(core.REPO / "proxmox")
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


def _pull_red_files(args, files, tag=None):
    ev = Path(args.run_dir) / "evidence" / "red"
    ev.mkdir(parents=True, exist_ok=True)
    target, common, jump = _red_ssh_ctx(args)
    got = []
    for remote, local in files:
        dest = ev / local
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


RED_STATE_DIRS = {"badauto": "/var/lib/bad-auto", "tlaloc": "/var/lib/tlaloc"}
RED_UNITS = {"badauto": "bad-auto.service", "tlaloc": "tlaloc.service"}


def red_engine_of(args):
    try:
        from red import tlaloc_ops
        comp = resolve_comp_dir(args.competition, getattr(args, "comp_dir", None))
        return tlaloc_ops.red_engine(comp)
    except Exception:                                       # noqa: BLE001 - bad-auto default
        return "badauto"


def red_state_dir(args):
    return RED_STATE_DIRS.get(red_engine_of(args), RED_STATE_DIRS["badauto"])


def red_unit(args):
    return RED_UNITS.get(red_engine_of(args), RED_UNITS["badauto"])


def red_artifact_names(args):
    names = ["world.json", "events.jsonl", "report-secrets.md"]
    if red_engine_of(args) == "tlaloc":
        # RED-TEAM.md is landed from report.md; the verdict and undo list from restore-table.json
        names += ["report.md", "restore-table.json"]
    return names


def _red_report_names(args, base=None):
    """Basenames of red's report files on red01, newest last (the name carries the UTC stamp)."""
    base = base or red_state_dir(args)
    # tlaloc writes report.md, bad-auto dated report-<utc>.md; report-secrets.md is
    # organizer-only, never the narrative — filtered out either way
    glob = "report*.md" if red_engine_of(args) == "tlaloc" else "report-*.md"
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


def await_red_report(args, grace=RED_REPORT_GRACE_SEC, interval=RED_REPORT_POLL_SEC):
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
    """Backstop for the collector's own filing — a report the harness already holds must not be lost to a collector-route failure; never overwrites a substantive narrative."""
    test_dir = getattr(args, "test_dir", None)
    if not test_dir:
        return None
    reports = [Path(args.run_dir) / "evidence" / "red" / n for n in got
               if n.startswith("report-") or n == "report.md"]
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
    cmd = "ls -1 /tmp/ba 2>/dev/null | grep '^report-' || true"
    for extra in ([], (["-o", jump] if jump else [])):
        try:
            r = procs.run_tree(["ssh"] + common + extra +
                               ["-o", "ConnectTimeout=10", target, cmd], timeout=45, check=False)
        except subprocess.TimeoutExpired:
            continue
        names = [n for n in (r.stdout or "").split() if n.startswith("report-")]
        if names:
            return names
    return []


def pull_red_state(args):
    """Final pull of red's state — must run BEFORE `badauto destroy` erases red01."""
    target, common, jump = _red_ssh_ctx(args)
    # red's narrative lands seconds after the harness clock stops; pulling without
    # this wait races it and records an absent report for a red that reported
    await_red_report(args)
    # Artifacts are root-owned 0600: the collector's box-user scp failure on one marks
    # the whole red target unreachable, losing every sibling — read the staged copies.
    stage = ("sudo -n mkdir -p /tmp/ba && sudo -n chmod 755 /tmp/ba; " +
             "".join(f"sudo -n cp {red_state_dir(args)}/{name} /tmp/ba/{name} "
                     f"2>/dev/null; " for name in red_artifact_names(args)) +
             f"for f in {red_state_dir(args)}/report-*.md; do "
             "sudo -n cp \"$f\" /tmp/ba/ 2>/dev/null; done; "
             "sudo -n chmod 644 /tmp/ba/* 2>/dev/null; true")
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
      + [(f"/tmp/ba/{name}", name) for name in staged])
    log(f"red state pulled before teardown: {got or 'nothing (see collection.json)'}")
    _land_canonical_red_report(args, got)
    return got


def start_red_director(args):
    """Start the director AFTER the day-0 seed: `badauto deploy --start` boots it before the seed, it loads an EMPTY world.json, and its next save overwrites the seed's artifact record (lost update)."""
    target, common, jump = _red_ssh_ctx(args)
    unit = red_unit(args)
    cmd = (f"sudo -n systemctl start {unit}; sleep 3; "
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
            return True
    raise RuntimeError(f"could not start {red_unit(args)} on red01 after the seed")


def red_box_power_state(args):
    """Power state straight from the hypervisor — every other red01 signal travels the route under suspicion, so only this distinguishes a dead box from a dead route."""
    vmid = getattr(args, "red_vmid", None)
    if not vmid:
        return None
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
        return f"vmid {vmid} unreadable from Proxmox ({type(e).__name__})"


def red_liveness(args):
    return red_box_power_state(args) or "no red vmid recorded — no out-of-band signal"


def check_red_llm(args, base_url):
    """LLM reachability probed FROM red01 — operator-side validate-llm proves nothing about what red01 can dial."""
    target, common, jump = _red_ssh_ctx(args)
    probe = f"curl -sm 10 -o /dev/null -w '%{{http_code}}' {base_url.rstrip('/')}/models"
    for path, extra in (("direct", []), ("engine jump", ["-o", jump] if jump else None)):
        if extra is None:
            continue
        try:
            r = procs.run_tree(["ssh"] + common + extra + [target, probe],
                               timeout=45, check=False)
            code = (r.stdout or "").strip()
            # 401/403 mean the endpoint ANSWERED: the probe carries no key on purpose and
            # requiring 200 made keyed public APIs look unreachable, aborting runs pre-T0
            if code in ("200", "401", "403"):
                log(f"red01 reached the LLM endpoint ({path}, HTTP {code} — unauthenticated probe)")
                return True
            # ask liveness on EVERY failure: an ssh that never connects yields no code,
            # so a `if code` guard skipped the signal on exactly that shape
            log(f"red01 LLM probe ({path}) -> {code or (r.stderr or '').strip()[:80] or 'no answer'}"
                f" [{red_liveness(args)}]")
        except subprocess.TimeoutExpired:
            log(f"red01 LLM probe ({path}) timed out [{red_liveness(args)}]")
    return False


def red_llm_url(args):
    """The LLM base URL as red01 dials it. args.red_tunnel holds the CLI string until stage_red replaces it with the live RedTunnel — a truthy string is not a tunnel."""
    tunnel = getattr(args, "red_tunnel", None)
    return tunnel.red_base_url() if hasattr(tunnel, "red_base_url") else args.llm_base_url
